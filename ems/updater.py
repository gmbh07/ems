"""Update aus der Weboberfläche.

Das EMS läuft ohne Root-Rechte. Für ein Update legt es nur die Datei /var/lib/ems/update-request an;
die systemd-Einheit ems-update.path bemerkt das und startet ems-update.service (root), das
deploy/update.sh ausführt: neuesten (oder einen früheren) Stand holen, Installer starten, Dienst neu starten.
Vor jeder Änderung hält das Skript den bisherigen Stand fest (update-history.json) und sichert die Datenbank
(backups/), damit man zu einer früheren Version zurückkehren kann.
Fortschritt: /var/lib/ems/update.log und update.status.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

import httpx

from . import __version__

log = logging.getLogger(__name__)

APP_DIR = Path(os.environ.get("EMS_APP_DIR", "/opt/ems"))
STATE_DIR = Path(os.environ.get("EMS_STATE_DIR", "/var/lib/ems"))
PATH_UNIT = Path(os.environ.get("EMS_UPDATE_UNIT", "/etc/systemd/system/ems-update.path"))
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Updater:
    def __init__(self) -> None:
        self._remote: dict | None = None
        self._checked = 0.0
        self._commits: list[dict] = []
        self._commits_at = 0.0

    # ------------------------------------------------------------------ installierter Stand
    def installed(self) -> dict:
        info = {}
        try:
            info = json.loads((APP_DIR / "install-info.json").read_text())
        except (OSError, ValueError):
            pass
        return {"version": __version__, **info}

    def supported(self) -> tuple[bool, str]:
        if not PATH_UNIT.exists():
            return False, ("Die Update-Funktion wird mit dem nächsten Update eingerichtet. Einmalig in der VM "
                           "ausführen: sudo ems-setup --update --unattended")
        if not STATE_DIR.is_dir() or not os.access(STATE_DIR, os.W_OK):
            return False, f"Verzeichnis {STATE_DIR} ist nicht beschreibbar"
        return True, ""

    def status(self) -> dict:
        ok, reason = self.supported()
        st: dict = {"state": "idle"}
        try:
            st = json.loads((STATE_DIR / "update.status").read_text())
        except (OSError, ValueError):
            pass
        if (STATE_DIR / "update-request").exists() and st.get("state") != "running":
            st = {"state": "requested", "time": time.time(), "message": "Update angefordert"}
        log_tail = ""
        try:
            log_tail = _ANSI.sub("", (STATE_DIR / "update.log").read_text(errors="replace"))[-8000:]
        except OSError:
            pass
        return {"supported": ok, "reason": reason, "installed": self.installed(), "remote": self._remote,
                "checked": self._checked, "update": st, "log": log_tail}

    # ------------------------------------------------------------------ neuester Stand auf GitHub
    async def check(self, force: bool = False) -> dict | None:
        if not force and self._remote and time.time() - self._checked < 600:
            return self._remote
        inst = self.installed()
        repo = inst.get("repo") or "https://github.com/gmbh07/ems.git"
        branch = inst.get("branch") or "main"
        m = re.search(r"github\.com[/:]([^/]+)/([^/.]+?)(?:\.git)?/?$", repo)
        if not m:
            raise ValueError(f"Update-Prüfung nur für GitHub-Repositories möglich ({repo})")
        owner, name = m.groups()
        async with httpx.AsyncClient(timeout=10, headers={"Accept": "application/vnd.github+json",
                                                          "User-Agent": "ems-update-check"}) as http:
            r = await http.get(f"https://api.github.com/repos/{owner}/{name}/commits/{branch}")
            r.raise_for_status()
            c = r.json()
            ver = None
            rv = await http.get(f"https://raw.githubusercontent.com/{owner}/{name}/{c['sha']}/ems/__init__.py")
            if rv.status_code == 200:
                mv = re.search(r'__version__\s*=\s*"([^"]+)"', rv.text)
                ver = mv.group(1) if mv else None
        commit = c.get("commit") or {}
        self._remote = {"commit": c["sha"], "subject": (commit.get("message") or "").split("\n")[0],
                        "date": (commit.get("committer") or {}).get("date"), "version": ver}
        if inst.get("commit"):
            self._remote["available"] = inst["commit"] != c["sha"]
        else:                                    # ältere Installation ohne Commit-Angabe
            self._remote["available"] = ver is not None and ver != __version__
        self._checked = time.time()
        return self._remote

    # ------------------------------------------------------------------ frühere Versionen
    def history(self) -> list[dict]:
        """Zuvor installierte Stände (neueste zuerst), vom Update-Skript vor jeder Änderung festgehalten."""
        try:
            hist = json.loads((STATE_DIR / "update-history.json").read_text())
        except (OSError, ValueError):
            return []
        backups = {b["name"] for b in self.backups()}
        out = []
        for h in hist if isinstance(hist, list) else []:
            if isinstance(h, dict) and re.fullmatch(r"[0-9a-f]{7,40}", str(h.get("commit") or "")):
                out.append({k: h.get(k) for k in ("commit", "subject", "date", "version", "installed_at", "left_at")}
                           | {"backup": h.get("backup") if h.get("backup") in backups else None})
        return out

    def backups(self) -> list[dict]:
        d = STATE_DIR / "backups"
        try:
            files = sorted(d.glob("ems-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return []
        return [{"name": f.name, "size": f.stat().st_size, "time": f.stat().st_mtime} for f in files]

    async def commits(self, limit: int = 30) -> list[dict]:
        """Letzte Stände des Zweigs auf GitHub (für die Auswahl einer älteren Version)."""
        if self._commits and time.time() - self._commits_at < 600:
            return self._commits
        inst = self.installed()
        m = re.search(r"github\.com[/:]([^/]+)/([^/.]+?)(?:\.git)?/?$", inst.get("repo") or "https://github.com/gmbh07/ems.git")
        if not m:
            return []
        owner, name = m.groups()
        async with httpx.AsyncClient(timeout=10, headers={"Accept": "application/vnd.github+json",
                                                          "User-Agent": "ems-update-check"}) as http:
            r = await http.get(f"https://api.github.com/repos/{owner}/{name}/commits",
                               params={"sha": inst.get("branch") or "main", "per_page": limit})
            r.raise_for_status()
        self._commits = [{"commit": c["sha"], "subject": ((c.get("commit") or {}).get("message") or "").split("\n")[0],
                          "date": ((c.get("commit") or {}).get("committer") or {}).get("date")}
                         for c in r.json() if isinstance(c, dict) and c.get("sha")]
        self._commits_at = time.time()
        return self._commits

    async def changes(self, base: str, head: str) -> dict:
        """Änderungen zwischen zwei Ständen (Commit-Nachrichten) über die GitHub-Vergleichsfunktion.

        direction: "ahead" (head ist neuer: neue Änderungen), "behind" (Rückkehr: diese Änderungen entfallen),
        "identical" oder "diverged"."""
        for c in (base, head):
            if not re.fullmatch(r"[0-9a-f]{7,40}", c or ""):
                raise ValueError("Ungültiger Stand")
        key = f"{base}...{head}"
        cache = getattr(self, "_changes", {})
        if key in cache:
            return cache[key]
        inst = self.installed()
        m = re.search(r"github\.com[/:]([^/]+)/([^/.]+?)(?:\.git)?/?$", inst.get("repo") or "https://github.com/gmbh07/ems.git")
        if not m:
            raise ValueError("Änderungsliste nur für GitHub-Repositories")
        owner, name = m.groups()
        async with httpx.AsyncClient(timeout=15, headers={"Accept": "application/vnd.github+json",
                                                          "User-Agent": "ems-update-check"}) as http:
            r = await http.get(f"https://api.github.com/repos/{owner}/{name}/compare/{base}...{head}")
            r.raise_for_status()
            data = r.json()
            direction = data.get("status") or "identical"
            if direction == "behind":            # Rückkehr: Änderungen von head bis base entfallen
                r = await http.get(f"https://api.github.com/repos/{owner}/{name}/compare/{head}...{base}")
                r.raise_for_status()
                data = r.json()
        commits = []
        for c in reversed(data.get("commits") or []):          # neueste zuerst
            msg = ((c.get("commit") or {}).get("message") or "").strip()
            lines = msg.split("\n")
            body = [ln.rstrip() for ln in lines[1:]
                    if ln.strip() and not re.match(r"(?i)^(co-authored-by|claude-session|signed-off-by):", ln.strip())]
            commits.append({"commit": c.get("sha"), "subject": lines[0][:200], "body": body[:40],
                            "date": ((c.get("commit") or {}).get("committer") or {}).get("date")})
        out = {"base": base, "head": head, "direction": direction, "commits": commits,
               "total": data.get("total_commits", len(commits))}
        cache[key] = out
        self._changes = cache
        return out

    async def known_commit(self, commit) -> str:
        """Vollständige Kennung einer Version, die wirklich zum EMS gehört: schon einmal installiert oder auf dem Zweig bei
        GitHub. GitHub liefert über die Adresse eines Projekts nämlich auch Stände aus fremden Kopien (Forks)."""
        c = str(commit or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{7,40}", c):
            raise ValueError("Ungültige Version")
        have = [h["commit"] for h in self.history()]
        hit = {x for x in have if x.startswith(c)}
        if not hit:
            try:
                hit = {x["commit"] for x in await self.commits() if x["commit"].startswith(c)}
            except Exception as exc:                          # noqa: BLE001 – GitHub nicht erreichbar
                raise ValueError(f"Version lässt sich gerade nicht prüfen: {str(exc)[:120]}") from None
        if len(hit) != 1:
            raise ValueError("Diese Version gehört nicht zum EMS")
        return hit.pop()

    # ------------------------------------------------------------------ Update / Rückkehr anfordern
    def request(self, action: str = "update", commit: str | None = None, restore_db: str | None = None) -> None:
        ok, reason = self.supported()
        if not ok:
            raise RuntimeError(reason)
        st = self.status()["update"]
        if st.get("state") in ("running", "requested") and time.time() - float(st.get("time") or 0) < 1800:
            raise RuntimeError("Ein Update läuft bereits")
        job: dict = {"action": "update"}
        if action == "rollback":
            commit = str(commit or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
                raise ValueError("Ungültige Version")
            if commit == str(self.installed().get("commit") or ""):
                raise ValueError("Diese Version ist bereits installiert")
            job = {"action": "rollback", "commit": commit}
            if restore_db:
                if restore_db not in {b["name"] for b in self.backups()}:
                    raise ValueError("Datenbank-Sicherung nicht gefunden")
                job["restore_db"] = restore_db
        elif action != "update":
            raise ValueError("Unbekannte Aktion")
        (STATE_DIR / "update-action.json").write_text(json.dumps(job))
        (STATE_DIR / "update-request").write_text(str(time.time()))
        log.info("Aus der Weboberfläche angefordert: %s", job)
