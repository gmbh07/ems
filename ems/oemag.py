"""Gutschriften der OeMAG (Abwicklungsstelle für Ökostrom) als PDF einlesen.

Die OeMAG schickt je Abrechnung eine Gutschrift („Monatliche Abrechnung“ oder „Jahresabrechnung“) mit einer
Detailaufstellung: Zeitraum von–bis, eingespeiste kWh, Tarifart, Tarif in Cent je kWh und Betrag. Übernommen
werden nur diese Zahlen und die Beleg-Nr. – keine persönlichen Daten wie Name, Anschrift, Zählpunkt oder IBAN.

Je Monat ergibt sich daraus der tatsächlich ausbezahlte Tarif (Betrag ÷ kWh). Zeilen über mehrere Monate
(Jahresabrechnung) werden nach Tagen auf die Monate aufgeteilt; solche Monate sind als „aufgeteilt“ markiert.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date, timedelta

NUM = r"-?\d{1,3}(?:\.\d{3})*,\d+|-?\d+,\d+"
LINE = re.compile(r"^\s*(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2})\.(\d{2})\.(\d{4})\s+(" + NUM + r")\s+(.+?)\s+(" + NUM +
                  r")\s+(" + NUM + r")\s*$", re.MULTILINE)
SCHEMA = """CREATE TABLE IF NOT EXISTS oemag(number TEXT PRIMARY KEY, added REAL, issued TEXT, kind TEXT,
    total_eur REAL, lines TEXT)"""


def _f(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def is_oemag(text: str) -> bool:
    return "OeMAG" in text and ("Einspeiseentgelt" in text or "Abnahme Ökostrom" in text)


def parse(text: str) -> dict:
    """Eine Gutschrift → {number, kind, issued, total_eur, lines: [{from, to, kwh, tariff, ct, eur}]}."""
    if not is_oemag(text):
        raise ValueError("Das ist keine Gutschrift der OeMAG")
    num = re.search(r"(?:ABRECHNUNG|GUTSCHRIFT|RECHNUNG)\s+Nr\.?\s*(\d{6,})", text, re.IGNORECASE)
    if not num:
        raise ValueError("Beleg-Nr. nicht gefunden")
    lines = []
    for d1, m1, y1, d2, m2, y2, kwh, tariff, ct, eur in LINE.findall(text):
        a, b = date(int(y1), int(m1), int(d1)), date(int(y2), int(m2), int(d2))
        if b < a or "Abrechnungszeitraum" in tariff:
            continue
        lines.append({"from": a.isoformat(), "to": b.isoformat(), "kwh": _f(kwh), "tariff": tariff.strip()[:40],
                      "ct": _f(ct), "eur": _f(eur)})
    if not lines:
        raise ValueError("Keine Zeilen mit Zeitraum, kWh und Tarif gefunden")
    kind = "annual" if re.search(r"JAHRESABRECHNUNG", text) else "monthly"
    credit = re.search(r"GUTSCHRIFT\s+(" + NUM + r")\s*$", text, re.MULTILINE)
    total = _f(credit.group(1)) if credit else round(sum(x["eur"] for x in lines), 2)
    issued = re.search(r"Ausstellungsdatum:?[\s\S]{0,120}?(\d{2})\.(\d{2})\.(\d{4})", text)
    return {"number": num.group(1), "kind": kind, "total_eur": total, "lines": lines,
            "issued": f"{issued.group(3)}-{issued.group(2)}-{issued.group(1)}" if issued else None}


def split_months(lines: list[dict]) -> dict[str, dict]:
    """Zeilen → je Monat (Monatsbeginn ISO) kWh, € und Tage; Zeilen über mehrere Monate nach Tagen geteilt."""
    out: dict[str, dict] = {}
    for ln in lines:
        a, b = date.fromisoformat(ln["from"]), date.fromisoformat(ln["to"])
        days = (b - a).days + 1
        m = a.replace(day=1)
        while m <= b:
            nxt = (m.replace(day=28) + timedelta(days=4)).replace(day=1)
            lo, hi = max(a, m), min(b, nxt - timedelta(days=1))
            share = ((hi - lo).days + 1) / days
            e = out.setdefault(m.isoformat(), {"kwh": 0.0, "eur": 0.0, "days": 0, "split": False, "cts": set()})
            e["cts"].add(ln["ct"])
            e["kwh"] += ln["kwh"] * share
            e["eur"] += ln["eur"] * share
            e["days"] += (hi - lo).days + 1
            e["split"] = e["split"] or days > (nxt - m).days
            m = nxt
    return out


# ---------------------------------------------------------------------------------------------- Datenbank
def ensure_schema(db) -> None:
    db.execute(SCHEMA)


def store(db, st: dict) -> bool:
    """Speichern (gleiche Beleg-Nr. ersetzt). True, wenn neu."""
    ensure_schema(db)
    new = db.one("SELECT 1 AS x FROM oemag WHERE number=?", (st["number"],)) is None
    db.execute("INSERT OR REPLACE INTO oemag(number, added, issued, kind, total_eur, lines) VALUES(?,?,?,?,?,?)",
               (st["number"], time.time(), st.get("issued"), st.get("kind"), st.get("total_eur"),
                json.dumps(st["lines"])))
    return new


def statements(db) -> list[dict]:
    ensure_schema(db)
    out = []
    for r in db.query("SELECT number, added, issued, kind, total_eur, lines FROM oemag"):
        lines = json.loads(r["lines"] or "[]")
        out.append({"number": r["number"], "added": r["added"], "issued": r["issued"], "kind": r["kind"],
                    "total_eur": r["total_eur"], "lines": lines,
                    "from": min(x["from"] for x in lines) if lines else None,
                    "to": max(x["to"] for x in lines) if lines else None,
                    "kwh": round(sum(x["kwh"] for x in lines), 2)})
    return sorted(out, key=lambda s: s["from"] or "", reverse=True)


def delete(db, number: str) -> bool:
    ensure_schema(db)
    return db.execute("DELETE FROM oemag WHERE number=?", (number,)).rowcount > 0


def months(db) -> dict[str, dict]:
    """Alle gespeicherten Gutschriften je Monat: {Monatsbeginn: {kwh, eur, ct, refs, split, days}}."""
    out: dict[str, dict] = {}
    for st in statements(db):
        for k, v in split_months(st["lines"]).items():
            e = out.setdefault(k, {"kwh": 0.0, "eur": 0.0, "days": 0, "split": False, "refs": [], "cts": set()})
            e["cts"] |= v["cts"]
            e["kwh"] += v["kwh"]
            e["eur"] += v["eur"]
            e["days"] += v["days"]
            e["split"] = e["split"] or v["split"]
            e["refs"].append(st["number"])
    for k, e in out.items():
        cts = e.pop("cts")
        if len(cts) == 1:                          # ein Tarif im Monat: genau der Wert vom Beleg
            e["ct"] = next(iter(cts))
        else:
            e["ct"] = round(e["eur"] / e["kwh"] * 100, 4) if e["kwh"] > 0 else None
        e["kwh"], e["eur"] = round(e["kwh"], 2), round(e["eur"], 2)
        m = date.fromisoformat(k)
        e["full"] = e["days"] >= ((m.replace(day=28) + timedelta(days=4)).replace(day=1) - m).days
        e["refs"].sort()
    return out
