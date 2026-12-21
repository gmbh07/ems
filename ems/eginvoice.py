"""Abrechnungen (Rechnung/Gutschrift) von Energiegemeinschaften als PDF einlesen.

Das Layout entspricht den Monatsabrechnungen der über EG-Austria verwalteten Gemeinschaften: Kopf mit
Rechnungsnummer und Abrechnungszeitraum, Summen, Detailaufstellung mit Tarif „Fix“/„Zero“ und Servicegebühr.
Übernommen werden nur Zahlen (Monat, kWh, Preise, Beträge) und der Name der Gemeinschaft – keine
persönlichen Daten wie Name, Anschrift, Mitglieds-ID oder Zählpunkt.
"""
from __future__ import annotations

import io
import re

NUM = r"(-?\d{1,3}(?:\.\d{3})*,\d+|-?\d+,\d+|-?\d+)"


def _f(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def _one(pat: str, text: str, flags=re.IGNORECASE):
    m = re.search(pat, text, flags)
    return m.group(1) if m else None


def pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:                                   # pragma: no cover
        raise RuntimeError("Zum Einlesen von PDF-Abrechnungen wird das Paket „pypdf“ benötigt") from e
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages)


LINE = re.compile(r"\b(an|von)\s+EG\s+(\d{2})\.(\d{2})\.(\d{4})\s*-\s*\d{2}\.\d{2}\.\d{4}\s+" + NUM + r"\s+" + NUM +
                  r"\s+€\s*" + NUM + r"\s+(\d{1,2})\s*%\s+€\s*" + NUM)


def parse_invoices(text: str) -> list[dict]:
    """Alle Monatswerte einer Abrechnung. Zwei Layouts werden erkannt:
    - Monatsabrechnung je Richtung (Gutschrift bzw. Rechnung, z. B. EG-Austria) → ein Eintrag;
    - Sammelabrechnung mit Zeilen „an EG“/„von EG“ je Monat (z. B. Quartalsabrechnung) → je Monat und Richtung."""
    lines = LINE.findall(text)
    if not lines:
        return [parse_invoice(text)]
    name = _one(r"^\s*([^|\n]{3,80}?)\s*\|[^\n]*(?:ZVR|E-Mail)", text, re.MULTILINE) or ""
    number = _one(r"Rechnungsnummer:?\s*([A-Z0-9][A-Z0-9-]{4,40})", text, 0)
    out: dict[tuple[str, str], dict] = {}
    for d, a, mo, y, qty, ct, _net, vat, gross in lines:
        direction = "export" if d == "an" else "import"
        e = out.setdefault((f"{y}-{mo}", direction), {
            "community": name.strip(), "direction": direction, "month": f"{y}-{mo}", "full_month": a == "01",
            "kwh": 0.0, "free_kwh": 0.0, "price_ct": None, "fee_ct": 0.0, "vat_pct": None, "export_vat_pct": None,
            "total_eur": 0.0, "number": number})
        e["kwh"] = round(e["kwh"] + _f(qty), 3)
        e["total_eur"] = round(e["total_eur"] + abs(_f(gross)), 2)
        e["price_ct"] = _f(ct)
        e["vat_pct" if direction == "import" else "export_vat_pct"] = float(vat)
    return sorted(out.values(), key=lambda e: (e["month"], e["direction"]))


def parse_invoice(text: str) -> dict:
    """Wichtige Werte einer EG-Abrechnung aus deren Text. Wirft ValueError, wenn es keine solche Abrechnung ist."""
    period = re.search(r"Abrechnungszeitraum:?\s*(\d{2})\.(\d{2})\.(\d{4})\s*[–-]\s*(\d{2})\.(\d{2})\.(\d{4})", text)
    if not period:
        raise ValueError("Kein Abrechnungszeitraum gefunden – ist das eine Abrechnung einer Energiegemeinschaft?")
    d, mo, y = period.group(1, 2, 3)
    export = bool(re.search(r"Stromeinspeisung:|Einspeisezählpunkt|Energieertrag", text))
    imp = bool(re.search(r"Strombezug:|Bezugszählpunkt|Energiekosten", text))
    if export == imp:
        raise ValueError("Nicht erkennbar, ob es eine Einspeise- oder eine Bezugsabrechnung ist")
    direction = "export" if export else "import"
    kwh = _one(r"(?:Stromeinspeisung|Strombezug):\s*" + NUM + r"\s*kWh", text)
    # Anbieter: Fußzeile „Name | Adresse | E-Mail …“, sonst Kopfzeile vor der ersten Adresse
    name = _one(r"^\s*([^|\n]{3,80}?)\s*\|[^\n]*(?:ZVR|E-Mail)", text, re.MULTILINE)
    rows = {}
    for kind, tarif, qty, unit_price, net in re.findall(
            r"(Stromvergütung|Stromkosten|Servicegebühr)\s+(Fix|Zero|\w+)\s+" + NUM + r"\s*kWh\s+" + NUM + r"\s+" + NUM,
            text):
        rows.setdefault((kind, tarif), (_f(qty), _f(unit_price), _f(net)))
    energy = next((v for (k, t), v in rows.items() if k in ("Stromvergütung", "Stromkosten") and t != "Zero"), None)
    fee = next((v for (k, t), v in rows.items() if k == "Servicegebühr" and t != "Zero"), None)
    free = sum(v[0] for (k, t), v in rows.items() if k in ("Stromvergütung", "Stromkosten") and t == "Zero")
    total = _one(r"Deine\s+Gesamt(?:vergütung|kosten)[^\n\d-]*?" + NUM + r"\s*$", text, re.IGNORECASE | re.MULTILINE)
    vat = _one(r"(\d{1,2})\s*%\s*(?:USt|Umsatzsteuer)", text) or _one(r"Umsatzsteuer\s*(\d{1,2})\s*%", text)
    number = _one(r"Rechnungsnummer:?\s*([A-Z0-9][A-Z0-9-]{4,40})", text, 0)
    if kwh is None and energy is None:
        raise ValueError("Keine Energiemenge in der Abrechnung gefunden")
    return {
        "community": (name or "").strip(),
        "direction": direction,
        "month": f"{y}-{mo}",
        "full_month": d == "01",
        "kwh": round(_f(kwh), 3) if kwh else round((energy[0] if energy else 0) + free, 3),
        "free_kwh": round(free, 3),
        "price_ct": round(abs(energy[1]) * 100, 4) if energy else None,
        "fee_ct": round(abs(fee[1]) * 100, 4) if fee else 0.0,
        "vat_pct": float(vat) if vat else 0.0,                   # USt. auf Bezug bzw. Gebühren
        "export_vat_pct": None,
        "total_eur": round(_f(total), 2) if total else None,
        "number": number,
    }


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9äöüß]+", " ", (s or "").lower()).strip()


def merge_community(communities: list[dict], inv: dict) -> tuple[list[dict], str]:
    """Eine ausgelesene Abrechnung in die Gemeinschaften eintragen (wie beim Einlesen unter Energiegemeinschaften):
    Gemeinschaft nach Namen zuordnen oder anlegen, Monatswerte setzen, Preise nur aus der neuesten Abrechnung."""
    comms = [dict(c) for c in communities]
    n = _norm(inv.get("community"))
    i = next((j for j, c in enumerate(comms) if _norm(c.get("name")) and _norm(c.get("name")) == n), None)
    if i is None and n:
        i = next((j for j, c in enumerate(comms) if _norm(c.get("name")) and (n in _norm(c["name"]) or _norm(c["name"]) in n)), None)
    if i is None:
        comms.append({"name": inv.get("community") or "Energiegemeinschaft",
                      "kind": "beg" if "beg" in n.split() else "eeg_regional", "from_date": inv["month"] + "-01",
                      "months": []})
        i = len(comms) - 1
    c = comms[i]
    months = [dict(m) for m in c.get("months") or []]
    exp = inv["direction"] == "export"
    if not any(m["month"] > inv["month"] for m in months):
        if inv.get("price_ct") is not None:
            c["export_ct" if exp else "import_ct"] = inv["price_ct"]
        c["export_fee_ct" if exp else "import_fee_ct"] = inv.get("fee_ct") or 0.0
        if inv.get("vat_pct"):
            c["vat_pct"] = inv["vat_pct"]
        if inv.get("export_vat_pct") is not None:
            c["export_vat_pct"] = inv["export_vat_pct"]
    if inv["month"] + "-01" < (c.get("from_date") or "9999"):
        c["from_date"] = inv["month"] + "-01"
    cur = next((m for m in months if m["month"] == inv["month"]),
               {"month": inv["month"], "import_kwh": 0.0, "import_eur": None, "export_kwh": 0.0, "export_free_kwh": 0.0,
                "export_eur": None, "refs": []})
    m = {**cur, **({"export_kwh": inv["kwh"], "export_free_kwh": inv.get("free_kwh") or 0.0, "export_eur": inv.get("total_eur")}
                   if exp else {"import_kwh": inv["kwh"], "import_eur": inv.get("total_eur")})}
    m["refs"] = sorted(set(cur.get("refs") or []) | ({inv["number"]} if inv.get("number") else set()))
    m["source"] = "pdf"
    c["months"] = sorted([x for x in months if x["month"] != inv["month"]] + [m], key=lambda x: x["month"])
    comms[i] = c
    return comms, c["name"]
