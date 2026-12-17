"""Update aus der Weboberfläche.

Das EMS läuft ohne Root-Rechte. Für ein Update legt es nur die Datei /var/lib/ems/update-request an;
die systemd-Einheit ems-update.path bemerkt das und startet ems-update.service (root), das
deploy/update.sh ausführt: neuesten Stand holen, Installer starten, Dienst neu starten.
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

    # ------------------------------------------------------------------ Update anfordern
    def request(self) -> None:
        ok, reason = self.supported()
        if not ok:
            raise RuntimeError(reason)
        st = self.status()["update"]
        if st.get("state") in ("running", "requested") and time.time() - float(st.get("time") or 0) < 1800:
            raise RuntimeError("Ein Update läuft bereits")
        (STATE_DIR / "update-request").write_text(str(time.time()))
        log.info("Update aus der Weboberfläche angefordert")
