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
KINDS = {"estmk": "Stromrechnung Energie Steiermark", "oemag": "Gutschrift OeMAG", "eeg": "Abrechnung Energiegemeinschaft",
         "nak": "Netzanschlusskonzept", "plant": "Anlagenunterlage"}
PLANT_GROUP = "Anlage & Netzanschluss"
GROUPS = {"estmk": "Stromrechnungen", "oemag": "OeMAG-Gutschriften", "nak": PLANT_GROUP, "plant": PLANT_GROUP}
# Arten von Anlagenunterlagen; die ersten passen zu den Unterlagen der NAK-Checkliste (gleiche Schlüssel)
DOC_TYPES = {
    "nak": "Netzanschlusskonzept",
    "nak_signed": "Netzanschlusskonzept (unterschrieben)",
    "schema": "Anlagenschema",
    "completion": "Fertigstellungsmeldung",
    "install_doc": "Installationsdokument Erzeugungsanlage Typ A",
    "inverter_params": "Parameterauszug / Fotos der Wechselrichter-Einstellungen",
    "ev_techdata": "Technische Daten der Ladeeinrichtung",
    "test_report": "Prüfprotokoll des Errichters (Erstprüfung, Anlagenbuch)",
    "test_protection": "Prüfbericht Netzentkupplungsschutz / Freischaltstelle",
    "na_protection": "Unterlagen externer Netzentkuppelschutz",
    "operator_rules": "Anschlussregeln des Netzbetreibers",
    "envelope_concept": "Hüllkurvenkonzept des Netzbetreibers",
    "form": "Formular des Netzbetreibers (Vorlage)",
    "form_filled": "Formular (ausgefüllt)",
    "conformity": "Konformitätserklärung / Zertifikat",
    "datasheet": "Datenblatt",
    "contract": "Netzzugangsvertrag / Betriebserlaubnis",
    "other": "Sonstige Anlagenunterlage",
}
MIME = ((b"%PDF", "application/pdf", ".pdf"), (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
        (b"\x89PNG\r\n\x1a\n", "image/png", ".png"))


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def is_xlsx(data: bytes) -> bool:
    if not data.startswith(b"PK\x03\x04"):
        return False
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return "xl/workbook.xml" in z.namelist()
    except zipfile.BadZipFile:
        return False


def mime_of(data: bytes) -> tuple[str, str] | None:
    """Dateiart am Inhalt erkennen → (MIME-Typ, Endung) oder None."""
    for magic, mime, ext in MIME:
        if data.startswith(magic):
            return mime, ext
    if is_xlsx(data):
        return XLSX, ".xlsx"
    return None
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


def eeg_meta(items: list[dict], community: str = "", number: str = "") -> dict:
    """Kopfdaten einer Gemeinschafts-Abrechnung aus den ausgewerteten Zeilen (eginvoice.parse_invoices); community
    (z. B. der Name im Portal, wie er unter Energiegemeinschaften steht) hat Vorrang vor dem Namen auf dem Beleg."""
    import calendar
    if not items:                                               # nicht auswertbar: trotzdem ablegen
        return {"number": number or None, "title": "Abrechnung Energiegemeinschaft", "period_from": None,
                "period_to": None, "issued": None, "total_eur": None, "info": {"community": community, "items": []}}
    months = sorted(i["month"] for i in items)
    y, m = map(int, months[-1].split("-"))
    dirs = {i["direction"] for i in items}
    title = "Gutschrift Einspeisung" if dirs == {"export"} else "Rechnung Bezug" if dirs == {"import"} \
        else "Abrechnung Einspeisung und Bezug"
    tot = [i["total_eur"] for i in items if i.get("total_eur") is not None]
    return {"number": next((i["number"] for i in items if i.get("number")), None) or number or None, "title": title,
            "period_from": months[0] + "-01", "period_to": f"{months[-1]}-{calendar.monthrange(y, m)[1]:02d}",
            "issued": None, "total_eur": round(sum(tot), 2) if tot else None,
            "info": {"community": community or next((i["community"] for i in items if i.get("community")), ""),
                     "items": [{k: i.get(k) for k in ("month", "direction", "kwh", "free_kwh", "price_ct",
                                                      "total_eur", "number")} for i in items]}}


def archive_eeg(db, data: bytes, items: list[dict], filename: str, community: str = "", number: str = "",
                source: str = "") -> int | None:
    """Abrechnungs-PDF einer Gemeinschaft (z. B. aus dem Portal-Abgleich) ins Archiv; None, wenn keine PDF."""
    if not data or not data.startswith(b"%PDF"):
        return None
    meta = eeg_meta(items, community, number)
    if source:
        meta["info"]["source"] = source
    return add(db, data, "eeg", meta, filename or "abrechnung.pdf")[0]


def _row(r: dict) -> dict:
    r = dict(r)
    r["info"] = json.loads(r.get("info") or "{}")
    r["kind_name"] = KINDS.get(r["kind"], r["kind"])
    r["year"] = int((r.get("period_from") or r.get("issued") or "0000")[:4]) or None
    if r["year"] is None and r["kind"] in ("nak", "plant") and r.get("added"):
        r["year"] = time.localtime(r["added"]).tm_year
    r["group"] = GROUPS.get(r["kind"]) or r["info"].get("community") or "Energiegemeinschaft"
    return r


def group_rank(r: dict) -> tuple:
    """Untergruppen im Jahr: Stromrechnungen, OeMAG-Gutschriften, dann die Gemeinschaften nach Namen."""
    return ({"nak": -1, "plant": -1, "estmk": 0, "oemag": 1}.get(r["kind"], 2), r["group"].lower())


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


def update_meta(db, did: int, title: str | None = None, issued: str | None = None, doc_type: str | None = None) -> None:
    """Titel, Datum und Art einer Anlagenunterlage ändern."""
    r = get(db, did)
    if not r:
        return
    info = r["info"]
    if doc_type is not None:
        info["doc_type"] = doc_type
    db.execute("UPDATE documents SET title=?, issued=?, info=? WHERE id=?",
               (title if title is not None else r["title"], issued if issued is not None else r["issued"],
                json.dumps(info), did))


def plant_docs(db) -> list[dict]:
    """NAK und Anlagenunterlagen, neueste zuerst."""
    rows = [r for r in listing(db) if r["kind"] in ("nak", "plant")]
    rows.sort(key=lambda r: (r["issued"] or "", r["added"] or 0), reverse=True)
    for r in rows:
        r["doc_type"] = r["info"].get("doc_type") or ("nak" if r["kind"] == "nak" else "other")
        r["type_name"] = DOC_TYPES.get(r["doc_type"], r["doc_type"])
    return rows


def reinterpret(db, did: int, kind: str, meta: dict) -> None:
    """Schon abgelegtes Dokument nach erneutem Lesen neu einordnen (Datei bleibt unverändert)."""
    ensure_schema(db)
    db.execute("UPDATE documents SET kind=?, number=?, title=?, issued=?, info=? WHERE id=?",
               (kind, meta.get("number"), meta.get("title"), meta.get("issued"), json.dumps(meta.get("info") or {}), did))


def set_info(db, did: int, info: dict) -> None:
    ensure_schema(db)
    db.execute("UPDATE documents SET info=? WHERE id=?", (json.dumps(info), did))


def fixed_costs(db) -> list[dict]:
    """Fixgebühren laut Stromrechnungen je Jahr und Position (anteilig nach Tagen auf die Kalenderjahre)."""
    from datetime import date
    out: dict[tuple, dict] = {}
    for r in listing(db):
        for f in (r["info"].get("fixed") or []) if r["kind"] == "estmk" else []:
            a, b = date.fromisoformat(f["from"]), date.fromisoformat(f["to"])
            n = (b - a).days + 1
            for y in range(a.year, b.year + 1):
                lo, hi = max(a, date(y, 1, 1)), min(b, date(y, 12, 31))
                share = ((hi - lo).days + 1) / n if n > 0 else 1.0
                e = out.setdefault((y, f["name"]), {"year": y, "name": f["name"], "section": f["section"],
                                                     "eur": 0.0, "qty": 0.0, "unit": f.get("unit")})
                e["eur"] += f["eur"] * share
                e["qty"] += f["qty"] * share
    rows = sorted(out.values(), key=lambda e: (-e["year"], e["section"], e["name"]))
    for e in rows:
        e["eur"], e["qty"] = round(e["eur"], 2), round(e["qty"], 2)
    return rows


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
            ext = (mime_of(f[0]) or ("", ".pdf"))[1]
            name, n = f"{base}{ext}", 1
            while name in used:
                n += 1
                name = f"{base}_{n}{ext}"
            used.add(name)
            z.writestr(name, f[0])
    return buf.getvalue(), len(used)
