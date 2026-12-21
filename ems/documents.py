"""Belegarchiv: Rechnungen und Gutschriften als PDF in der Datenbank, je Jahr nach Abrechnungszeitraum.

Ein Beleg wird über seinen Inhalt (SHA-256) und über Art + Belegnummer erkannt: dieselbe Datei wird nicht doppelt
abgelegt, ein erneut zugestellter Beleg mit gleicher Nummer ersetzt den bisherigen.
Die PDF-Dateien enthalten persönliche Daten – sie gehören nicht in den Analyse-Export (siehe dbexport).
"""
from __future__ import annotations

import hashlib
import json
import time

SCHEMA = """CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, sha256 TEXT UNIQUE, kind TEXT NOT NULL,
    number TEXT, title TEXT, period_from TEXT, period_to TEXT, issued TEXT, total_eur REAL, filename TEXT,
    size INTEGER, added REAL, info TEXT, data BLOB)"""
KINDS = {"estmk": "Stromrechnung Energie Steiermark", "oemag": "Gutschrift OeMAG"}
COLS = "id, kind, number, title, period_from, period_to, issued, total_eur, filename, size, added, info"


def ensure_schema(db) -> None:
    db.execute(SCHEMA)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def by_sha(db, digest: str) -> dict | None:
    ensure_schema(db)
    return db.one(f"SELECT {COLS} FROM documents WHERE sha256=?", (digest,))


def add(db, data: bytes, kind: str, meta: dict, filename: str) -> tuple[int, bool]:
    """Beleg ablegen → (id, ersetzt). Gleiche Art + Nummer ersetzt den bisherigen Beleg."""
    ensure_schema(db)
    old = db.one("SELECT id FROM documents WHERE kind=? AND number=?", (kind, meta.get("number"))) \
        if meta.get("number") else None
    vals = (sha(data), kind, meta.get("number"), meta.get("title"), meta.get("period_from"), meta.get("period_to"),
            meta.get("issued"), meta.get("total_eur"), filename[:200], len(data), time.time(),
            json.dumps(meta.get("info") or {}), data)
    if old:
        db.execute("UPDATE documents SET sha256=?, kind=?, number=?, title=?, period_from=?, period_to=?, issued=?, "
                   "total_eur=?, filename=?, size=?, added=?, info=?, data=? WHERE id=?", (*vals, old["id"]))
        return old["id"], True
    cur = db.execute("INSERT INTO documents(sha256, kind, number, title, period_from, period_to, issued, total_eur, "
                     "filename, size, added, info, data) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", vals)
    return cur.lastrowid, False


def _row(r: dict) -> dict:
    r = dict(r)
    r["info"] = json.loads(r.get("info") or "{}")
    r["kind_name"] = KINDS.get(r["kind"], r["kind"])
    r["year"] = int((r.get("period_from") or r.get("issued") or "0000")[:4]) or None
    return r


def listing(db) -> list[dict]:
    """Alle Belege ohne Datei, neuestes Jahr zuerst, im Jahr nach Abrechnungszeitraum."""
    ensure_schema(db)
    rows = [_row(r) for r in db.query(f"SELECT {COLS} FROM documents")]
    rows.sort(key=lambda r: (r["period_from"] or "", r["period_to"] or "", r["issued"] or ""))
    rows.sort(key=lambda r: -(r["year"] or 0))
    return rows


def get(db, did: int) -> dict | None:
    ensure_schema(db)
    r = db.one(f"SELECT {COLS} FROM documents WHERE id=?", (did,))
    return _row(r) if r else None


def file(db, did: int) -> tuple[bytes, str] | None:
    ensure_schema(db)
    r = db.one("SELECT data, filename FROM documents WHERE id=?", (did,))
    return (r["data"], r["filename"] or f"beleg-{did}.pdf") if r else None


def delete(db, did: int) -> bool:
    ensure_schema(db)
    return db.execute("DELETE FROM documents WHERE id=?", (did,)).rowcount > 0
