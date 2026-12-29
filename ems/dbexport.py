"""Datenbank-Export zur Analyse (System → „Datenbank für Analyse exportieren“).

Kopie der Datenbank ohne Zugangsdaten: Sitzungen gelöscht, Passwort-Hashes geleert und Benutzernamen ersetzt,
Passwörter, Tokens, API-Schlüssel, Cookies und Zugangs-E-Mails in Einstellungen, Geräten und Metadaten entfernt.
Energie, Verläufe, Preise, Importe, Gemeinschaften und Gutschriften bleiben vollständig. Die wirksame Konfiguration
(ohne Geheimnisse) liegt zusätzlich in der Tabelle export_info. Das Ergebnis ist gzip-komprimiert.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import time

# Schlüsselnamen mit Geheimnissen (in JSON-Werten, Einstellungen, Gerätekonfiguration und Metadaten)
SECRET = re.compile(r"(pass(word|wd)?$|password|token|secret|api_?key|apikey|cookie|unlock|credential|"
                    r"^auth|_auth$|private_key|^pin$|id_tag|rfid|e?mail$|^email_(from|to)$|^user(name)?$|_user(name)?$|^login$)", re.I)
REMOVED = "<entfernt>"
# Metadaten, die ganz wegfallen (Zugangsdaten von Portalen, Instanz-Kennung)
META_DROP = re.compile(r"(^|\.)(token|password|apikey|api_key|email|cookie|session|exp)$|^instance_id$", re.I)


def clean(v, key: str = ""):
    """Geheimnisse in verschachtelten Werten durch einen Platzhalter ersetzen."""
    if isinstance(v, dict):
        return {k: (REMOVED if SECRET.search(str(k)) and v[k] not in (None, "", [], {}) and not isinstance(v[k], (dict, list))
                    else clean(x, str(k))) for k, x in v.items()}
    if isinstance(v, list):
        return [clean(x, key) for x in v]
    return v


def _clean_json_text(text):
    if not isinstance(text, str) or not text[:1] in "{[":
        return text, False
    try:
        data = json.loads(text)
    except ValueError:
        return text, False
    out = clean(data)
    return json.dumps(out, ensure_ascii=False), out != data


def sanitize(path: str, config: dict | None = None, series: bool = True) -> dict:
    """Die Datenbank unter path bereinigen (in place). Liefert eine Zusammenfassung."""
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    info = {"sessions": 0, "users": 0, "meta_dropped": [], "meta_cleaned": [], "settings_cleaned": [],
            "devices_cleaned": 0, "series": series}
    if "sessions" in tables:
        info["sessions"] = con.execute("DELETE FROM sessions").rowcount
    if "api_keys" in tables:
        con.execute("DELETE FROM api_keys")
    if "pw_resets" in tables:
        con.execute("DELETE FROM pw_resets")
    if "perm_models" in tables:                    # frei gewählte Namen
        con.execute("UPDATE perm_models SET name='Modell ' || id")
    if "notices" in tables:
        con.execute("UPDATE notices SET username=''")
    if "documents" in tables:                      # Belegarchiv: PDFs mit Namen, Anschrift, Zählpunkten
        info["documents"] = con.execute("DELETE FROM documents").rowcount
    if "users" in tables:
        rows = con.execute("SELECT id, role FROM users ORDER BY id").fetchall()
        for i, r in enumerate(rows, 1):
            con.execute("UPDATE users SET username=?, pw_hash='' WHERE id=?", (f"{r['role']}{i}", r["id"]))
        for col in {r[1] for r in con.execute("PRAGMA table_info(users)")} & {"email", "recovery_hash"}:
            con.execute(f"UPDATE users SET {col}=NULL")
        info["users"] = len(rows)
    if "meta" in tables:
        for r in con.execute("SELECT key, value FROM meta").fetchall():
            k = r["key"]
            if META_DROP.search(k) or SECRET.search(k.rsplit(".", 1)[-1]):
                con.execute("DELETE FROM meta WHERE key=?", (k,))
                info["meta_dropped"].append(k)
                continue
            new, changed = _clean_json_text(r["value"])
            if changed:
                con.execute("UPDATE meta SET value=? WHERE key=?", (new, k))
                info["meta_cleaned"].append(k)
    if "settings" in tables:
        for r in con.execute("SELECT section, data FROM settings").fetchall():
            new, changed = _clean_json_text(r["data"])
            if changed:
                con.execute("UPDATE settings SET data=? WHERE section=?", (new, r["section"]))
                info["settings_cleaned"].append(r["section"])
    if "devices" in tables:
        for r in con.execute("SELECT id, config FROM devices").fetchall():
            new, changed = _clean_json_text(r["config"])
            if changed:
                con.execute("UPDATE devices SET config=? WHERE id=?", (new, r["id"]))
                info["devices_cleaned"] += 1
    if not series and "series" in tables:
        con.execute("DELETE FROM series")
    con.execute("CREATE TABLE IF NOT EXISTS export_info(key TEXT PRIMARY KEY, value TEXT)")
    vals = {"created": time.strftime("%Y-%m-%dT%H:%M:%S"), "summary": json.dumps(info, ensure_ascii=False)}
    if config is not None:
        vals["config"] = json.dumps(clean(config), ensure_ascii=False, default=str)
    con.executemany("INSERT OR REPLACE INTO export_info(key, value) VALUES(?,?)", vals.items())
    con.commit()
    con.execute("VACUUM")
    con.close()
    return info


def export(db, out_gz: str, config: dict | None = None, series: bool = True) -> dict:
    """Bereinigte, komprimierte Kopie der Datenbank nach out_gz schreiben."""
    tmp = out_gz + ".tmp.db"
    try:
        db.backup(tmp)
        info = sanitize(tmp, config, series)
        with open(tmp, "rb") as src, gzip.open(out_gz, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return info
