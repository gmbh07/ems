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
KINDS = {"estmk": "Stromrechnung Energie Steiermark", "oemag": "Gutschrift OeMAG", "eeg": "Abrechnung Energiegemeinschaft"}
GROUPS = {"estmk": "Stromrechnungen", "oemag": "OeMAG-Gutschriften"}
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
    same = db.one("SELECT id FROM documents WHERE sha256=?", (sha(data),))
    if same:                                                    # dieselbe Datei liegt schon im Archiv
        return same["id"], False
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
    r["group"] = GROUPS.get(r["kind"]) or r["info"].get("community") or "Energiegemeinschaft"
    return r


def group_rank(r: dict) -> tuple:
    """Untergruppen im Jahr: Stromrechnungen, OeMAG-Gutschriften, dann die Gemeinschaften nach Namen."""
    return ({"estmk": 0, "oemag": 1}.get(r["kind"], 2), r["group"].lower())


def listing(db) -> list[dict]:
    """Alle Belege ohne Datei, neuestes Jahr zuerst, im Jahr nach Abrechnungszeitraum."""
    ensure_schema(db)
    rows = [_row(r) for r in db.query(f"SELECT {COLS} FROM documents")]
    rows.sort(key=lambda r: (-(r["year"] or 0), group_rank(r), r["period_from"] or "", r["period_to"] or "",
                             r["issued"] or ""))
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


def _safe(name: str) -> str:
    import re
    return re.sub(r"[^\w.\- äöüÄÖÜß]+", "_", name).strip(" ._")[:80] or "Beleg"


def zip_bytes(db, ids: list[int] | None = None) -> tuple[bytes, int]:
    """Belege als ZIP: Jahr/Gruppe/Zeitraum_Nummer.pdf (ohne ids: alle)."""
    import io
    import zipfile
    rows = [r for r in listing(db) if ids is None or r["id"] in ids]
    buf, used = io.BytesIO(), set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for r in rows:
            f = file(db, r["id"])
            if not f:
                continue
            per = f"{r['period_from'] or ''}_bis_{r['period_to'] or ''}".strip("_") or "ohne_Zeitraum"
            base = f"{r['year'] or 'ohne_Jahr'}/{_safe(r['group'])}/{per}_{_safe(r['number'] or r['filename'] or str(r['id']))}"
            name, n = f"{base}.pdf", 1
            while name in used:
                n += 1
                name = f"{base}_{n}.pdf"
            used.add(name)
            z.writestr(name, f[0])
    return buf.getvalue(), len(used)
