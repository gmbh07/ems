"""Schutz der Datenbank: tägliche Sicherung, Rettung nach einem Schaden (z. B. Stromausfall mit defekter SD-Karte),
Warnung bei vollem Datenträger.

Beim Start (repair) werden nur die Tabellen gelesen, ohne die das EMS nicht läuft – das dauert auch bei großen
Datenbanken nur Millisekunden. Ist eine davon unlesbar, wird die Datei zur Seite gelegt (…defekt-<Zeit>) und ersetzt:
zuerst durch die neueste brauchbare Sicherung, sonst durch alles, was sich noch lesen lässt. Schäden in den Messwerten
findet die Prüfung vor der täglichen Sicherung; eine schadhafte Datenbank überschreibt so nie eine gute Sicherung."""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path

log = logging.getLogger(__name__)

CORE = ("meta", "settings", "devices", "users")          # ohne diese Tabellen läuft das EMS nicht
KEEP = 3                                                 # so viele tägliche Sicherungen bleiben
MIN_FREE = 200 * 1024 * 1024                             # darunter warnen
AUTO_DIR = "auto-backups"


def _is_damage(exc: Exception) -> bool:
    """Schaden an der Datei (nicht: gesperrt, voll, keine Rechte)."""
    text = str(exc).lower()
    return isinstance(exc, sqlite3.DatabaseError) and any(
        t in text for t in ("malformed", "not a database", "disk i/o error", "corrupt"))


def damage(path: str | Path, full: bool = False) -> str | None:
    """Fehlertext, wenn die Datenbank beschädigt ist. full: die ganze Datei prüfen (dauert bei großen länger)."""
    path = Path(path)
    if path.stat().st_size == 0 and candidates(path):     # nach einem Stromausfall auf 0 Byte gekürzt
        return "Datei ist leer"
    con = None
    try:
        con = sqlite3.connect(str(path), timeout=10)
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in CORE:
            if t in names:
                for _ in con.execute(f"SELECT * FROM {t}"):
                    pass
        if full:
            res = con.execute("PRAGMA quick_check(1)").fetchone()[0]
            return None if res == "ok" else str(res)
        return None
    except sqlite3.DatabaseError as exc:
        if _is_damage(exc):
            return str(exc)
        raise
    finally:
        if con is not None:
            con.close()


def candidates(path: Path) -> list[Path]:
    """Sicherungen neben der Datenbank (täglich und vor Updates), neueste zuerst."""
    files = [f for d in (AUTO_DIR, "backups") for f in (path.parent / d).glob("*.db") if f.is_file()]
    return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)


def _usable(path: Path) -> bool:
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?immutable=1", uri=True)
        try:
            if con.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
                return False
            return con.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return False


def salvage(broken: Path, target: Path) -> dict[str, int]:
    """Alles Lesbare Tabelle für Tabelle übernehmen → Zeilen je Tabelle."""
    src = sqlite3.connect(str(broken))
    dst = sqlite3.connect(str(target), isolation_level=None)
    out: dict[str, int] = {}
    try:
        ddl = [r for r in src.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL")
               if not r[1].startswith("sqlite_")]
        for typ, name, sql in sorted(ddl, key=lambda r: r[0] != "table"):
            dst.execute(sql)
            if typ != "table":
                continue
            n = 0
            dst.execute("BEGIN")
            for order in ("", " DESC"):                  # von vorn bis zum Schaden, dann von hinten
                key = [r[1] for r in src.execute(f'PRAGMA table_info("{name}")') if r[5]]
                sort = " ORDER BY " + ",".join(f'"{k}"{order}' for k in key) if key else ""
                try:
                    for row in src.execute(f'SELECT * FROM "{name}"{sort}'):
                        n += dst.execute(f'INSERT OR IGNORE INTO "{name}" VALUES({",".join("?" * len(row))})', row).rowcount
                    break
                except sqlite3.DatabaseError:
                    if not sort:
                        break
            dst.execute("COMMIT")
            out[name] = n
    finally:
        src.close()
        dst.close()
    return out


def _move_aside(path: Path) -> Path:
    base = f"{path.name}.defekt-{time.strftime('%Y%m%d-%H%M%S')}"
    for suffix in ("-wal", "-shm", ""):
        f = path.with_name(path.name + suffix)
        if f.exists():
            os.replace(f, path.with_name(base + suffix))
    for old in sorted(path.parent.glob(f"{path.name}.defekt-*"))[:-6]:     # höchstens zwei Schadensfälle aufheben
        old.unlink(missing_ok=True)
    return path.with_name(base)


def repair(path: str | Path) -> str | None:
    """Vor dem Öffnen aufrufen. Beschädigte Datenbank ersetzen → Text für die Meldung, None = alles in Ordnung."""
    path = Path(path)
    if str(path) == ":memory:" or not path.exists():
        return None
    err = damage(path)
    if err is None:
        return None
    log.error("Datenbank beschädigt (%s) – wird ersetzt", err)
    tmp = path.with_name(path.name + ".neu")
    tmp.unlink(missing_ok=True)
    good = next((f for f in candidates(path) if _usable(f)), None)
    if good is not None:
        shutil.copyfile(good, tmp)
        when = time.strftime("%d.%m.%Y %H:%M", time.localtime(good.stat().st_mtime))
        text = (f"Die Datenbank war beschädigt ({err}). Wiederhergestellt aus der Sicherung vom {when}; Messwerte und "
                "Änderungen seither fehlen.")
    else:
        try:
            rows = salvage(path, tmp)
        except sqlite3.DatabaseError:
            rows = {}
        if not rows.get("users") or not rows.get("settings"):
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"Datenbank {path} ist beschädigt ({err}), es gibt keine brauchbare Sicherung und die "
                               "Einstellungen sind nicht lesbar. Bitte eine Sicherung an diese Stelle kopieren oder die "
                               "Datei umbenennen, um neu zu beginnen.")
        text = (f"Die Datenbank war beschädigt ({err}). Lesbare Daten wurden gerettet ({rows.get('devices', 0)} Geräte, "
                f"{rows.get('energy', 0)} Energiewerte, {rows.get('series', 0)} Verlaufswerte); einzelne Messwerte können fehlen.")
    aside = _move_aside(path)
    os.replace(tmp, path)
    log.error("%s Beschädigte Datei: %s", text, aside)
    return f"{text} Die beschädigte Datei liegt unter {aside.name}. Datenträger (SD-Karte, SSD) prüfen."


def daily_backup(path: str | Path, now: float | None = None) -> str:
    """Tägliche Sicherung, falls fällig → "ok" | "fresh" (heute schon) | "space" (zu wenig Platz) | Fehlertext bei Schaden."""
    path = Path(path)
    if str(path) == ":memory:":
        return "fresh"
    now = time.time() if now is None else now
    folder = path.parent / AUTO_DIR
    folder.mkdir(mode=0o750, exist_ok=True)
    old = sorted(folder.glob("ems-*.db"), key=lambda f: f.stat().st_mtime, reverse=True)
    if old and 0 <= now - old[0].stat().st_mtime < 23 * 3600:
        return "fresh"
    if shutil.disk_usage(folder).free < path.stat().st_size * 1.2 + MIN_FREE:
        return "space"
    if (err := damage(path, full=True)) is not None:
        return err
    tmp = folder / "neu.tmp"
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    try:                                                 # Momentaufnahme; das EMS schreibt währenddessen weiter (WAL)
        con.execute("PRAGMA query_only=ON")
        dst = sqlite3.connect(str(tmp))
        try:
            con.execute("BEGIN")
            con.execute("SELECT COUNT(*) FROM meta").fetchone()
            con.backup(dst)
        finally:
            dst.close()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        con.close()
    fd = os.open(tmp, os.O_RDONLY)                       # erst sicher auf dem Datenträger, dann umbenennen
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o640)
    os.replace(tmp, folder / f"ems-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}.db")
    for f in sorted(folder.glob("ems-*.db"), key=lambda f: f.stat().st_mtime, reverse=True)[KEEP:]:
        f.unlink(missing_ok=True)
    return "ok"


def low_space(path: str | Path) -> int | None:
    """Freier Speicherplatz in MB, wenn er knapp ist."""
    if str(path) == ":memory:":
        return None
    free = shutil.disk_usage(Path(path).parent).free
    return round(free / 1024 / 1024) if free < MIN_FREE else None
