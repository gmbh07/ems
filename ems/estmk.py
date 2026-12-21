"""Stromrechnungen der Energie Steiermark (PDF) auswerten.

Aus der Detailaufstellung (Position, Zeitraum, Menge, Preis je kWh, Betrag) entsteht je Tag:
- der Gesamtpreis für Netzbezug in ct/kWh brutto = (Energiepreis + Netznutzung Arbeit + Netzverlust
  + arbeitsabhängige Abgaben) × (1 + USt.). Gestufte Energiepreise (z. B. „> 3.800 kWh/Jahr“) werden nach Menge
  gemittelt. Nicht enthalten: Grundgebühr, Leistungs- und Messpauschalen (verbrauchsunabhängig), Rabatte, Boni und
  Stromkostenzuschuss (gedeckelt, gilt nicht für die durch PV vermiedenen kWh);
- die Einspeisevergütung (steirerSONNE/AgrarStrom Sonne) als Betrag ÷ Menge der Gutschriftzeilen;
- zur Information die Aufschlüsselung des Rechnungsbetrags (brutto) und die Fixgebühren je Position – sie hängen nicht
  vom Verbrauch ab, ändern sich durch PV und Speicher also nicht und zählen deshalb nicht zum Vorteil der Anlage.
Netznutzung wird aus den Zeilen „… Einfach“ (bzw. „Netznutzung …“) genommen – Zeilen für Bezug aus einer
Energiegemeinschaft („pauschale Leistung“ mit ermäßigtem Satz) und Sommer-Niedrigpreis („SNAP“) zählen nicht.

Übernommen werden nur Rechnungsnummer, Datum, Zeitraum, Betrag und Preise – keine Namen, Anschriften, Zählpunkte.
"""
from __future__ import annotations

import io
import re
from datetime import date, timedelta

NUM = r"-?\d{1,3}(?:\.\d{3})*,\d+|-?\d+,\d+"
ROW = re.compile(r"^(?P<name>.*?)\s*(?P<a>\d{2}\.\d{2}\.\d{2})-(?P<b>\d{2}\.\d{2}\.\d{2})\s+(?P<kwh>" + NUM +
                 r")\s*kWh\s+(?P<ct>" + NUM + r")\s*ct/kWh\s+(?P<eur>" + NUM + r")\s*$")
# Position mit Menge in Monaten/Tagen/Stück (Grundgebühr, Leistungs- und Messpauschale, Förderpauschale …)
FIX = re.compile(r"^(?P<name>.*?)\s*(?P<a>\d{2}\.\d{2}\.\d{2})-(?P<b>\d{2}\.\d{2}\.\d{2})\s+(?P<qty>" + NUM +
                 r")\s*(?P<unit>[A-Za-zÄÖÜäöüß.]+)\s+(?P<price>" + NUM + r")\s*(?:EUR|€)?\s*/\s*[A-Za-zÄÖÜäöüß.]+\s+(?P<eur>" +
                 NUM + r")\s*$")
SECTIONS = {"Energieentgelte": "energy", "Netzentgelte": "grid", "Steuern und Abgaben": "levy",
            "Stromkostenzuschuss": "subsidy", "Boni/Gutschriften": "bonus", "Einspeisung": "feedin"}


def _f(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def _d(s: str) -> date:
    d, m, y = s.split(".")
    return date(2000 + int(y) if len(y) == 2 else int(y), int(m), int(d))


def pdf_text(data: bytes) -> str:
    """Text mit erhaltener Spaltenanordnung (eine Rechnungszeile = eine Textzeile)."""
    import logging
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)             # „Rotated text …“-Warnungen
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text(extraction_mode="layout") or "") for p in reader.pages)


def is_estmk(text: str) -> bool:
    return "Energie Steiermark Kunden" in text and "Rechnungsnummer" in text and "Abrechnungszeitraum" in text


def rows(text: str) -> list[dict]:
    """Alle Positionszeilen mit Zeitraum und ct/kWh; Folgezeilen ohne Namen erben den Namen der Zeile davor."""
    out, section, name = [], None, ""
    for raw in text.splitlines():
        line = re.sub(r"\s{2,}", "  ", raw.strip())
        head = line.split("  ")[0]
        for k, v in SECTIONS.items():
            if head == k or (head.startswith(k) and not head.startswith("Summe")):
                if not re.search(r"\d", line):                      # Abschnittsüberschrift ohne Betrag
                    section, name = v, ""
        if line.startswith("Summe "):
            name = ""
            continue
        m = ROW.match(line)
        fx = None if m else FIX.match(line)
        if not (m or fx) or section is None:
            continue
        nm = (m or fx)["name"].strip()
        if nm:
            name = nm
        if m:
            out.append({"section": section, "name": name, "from": _d(m["a"]), "to": _d(m["b"]),
                        "kwh": _f(m["kwh"]), "ct": _f(m["ct"]), "eur": _f(m["eur"])})
        else:
            out.append({"section": section, "name": name, "from": _d(fx["a"]), "to": _d(fx["b"]), "kwh": None,
                        "ct": None, "qty": _f(fx["qty"]), "unit": fx["unit"], "price": _f(fx["price"]),
                        "eur": _f(fx["eur"])})
    return out


def _kind(r: dict) -> str | None:
    n = r["name"].lower()
    if r["kwh"] is None:                                   # verbrauchsunabhängige Position
        return "fixed" if r["section"] in ("energy", "grid", "levy") else None
    if r["section"] in ("energy", "feedin"):
        if "sonne" in n:
            return "feedin"
        if "energiepreis" in n and r["ct"] > 0:
            return "energy"
        return None
    if r["section"] == "grid":
        if "netzverlust" in n:
            return "loss"
        if "einfach" in n or n.startswith("netznutzung"):
            return "use"
        return None
    if r["section"] == "levy" and r["ct"] >= 0:
        return "levy"
    return None


def parse(text: str) -> dict:
    """Rechnung → {number, issued, period_from, period_to, total_eur, title, import: [...], export: [...]}.
    import/export: Zeiträume mit gleichem Preis {from_date, to_date, ct}."""
    if not is_estmk(text):
        raise ValueError("Das ist keine Stromrechnung der Energie Steiermark")
    num = re.search(r"Rechnungsnummer:?\s+(\d+/\d+/\d{4})", text)
    per = re.search(r"Abrechnungszeitraum:?\s+(\d{2}\.\d{2}\.\d{4})\s*-\s*(\d{2}\.\d{2}\.\d{4})", text)
    if not num or not per:
        raise ValueError("Rechnungsnummer oder Abrechnungszeitraum nicht gefunden")
    issued = re.search(r"Rechnungsdatum:?\s+(\d{2}\.\d{2}\.\d{4})", text)
    total = re.search(r"Rechnungsbetrag inkl\. USt\.\s+(" + NUM + r")\s*EUR", text)
    title = re.search(r"^\s*(Strom\s*-\s*[^\n]*?)\s*$", text, re.MULTILINE)
    vat = re.search(r"Umsatzsteuer \((\d+(?:,\d+)?) ?%\)", text)
    vat_f = 1 + (_f(vat.group(1)) if vat and "," in vat.group(1) else float(vat.group(1)) if vat else 20.0) / 100
    a, b = _d(per.group(1)), _d(per.group(2))
    rs = [dict(r, kind=_kind(r)) for r in rows(text)]
    days: dict[date, dict] = {}

    def add(d: date, k: str, v: float, w: float = 1.0):
        e = days.setdefault(d, {})
        s, sw = e.get(k, (0.0, 0.0))
        e[k] = (s + v * w, sw + w)

    for r in rs:
        if not r["kind"] or r["kind"] == "fixed":
            continue
        n = (r["to"] - r["from"]).days + 1
        if n <= 0:
            continue
        d = r["from"]
        while d <= r["to"]:
            k = r["kind"]
            if k == "energy":
                add(d, "energy", r["ct"], r["kwh"] / n or 1e-9)      # nach Menge gemittelt (Stufen)
            elif k == "feedin":
                e = days.setdefault(d, {})
                e["feedin_eur"] = e.get("feedin_eur", 0.0) - r["eur"] / n
                e["feedin_kwh"] = e.get("feedin_kwh", 0.0) + r["kwh"] / n
            elif k == "levy":
                add(d, f"levy:{r['name']}:{r['ct']}", r["ct"])         # gleiche Zeile nicht doppelt zählen
            else:
                add(d, k, r["ct"])
            d += timedelta(days=1)

    def price(e: dict) -> float | None:
        if "energy" not in e or "use" not in e:
            return None
        avg = lambda k: e[k][0] / e[k][1] if k in e and e[k][1] else 0.0
        levies = sum(v[0] / v[1] for k, v in e.items() if k.startswith("levy:") and v[1])
        return round((avg("energy") + avg("use") + avg("loss") + levies) * vat_f, 2)

    imp, exp = {}, {}
    for d, e in days.items():
        p = price(e)
        if p is not None:
            imp[d] = p
        kwh = e.get("feedin_kwh", 0.0)
        if kwh > 0:
            exp[d] = round(100 * e["feedin_eur"] / kwh, 2)
    # Aufschlüsselung (brutto): verbrauchsabhängig je Abschnitt, Fixgebühren je Position
    costs = {k: 0.0 for k in ("energy", "grid", "levy", "fixed", "subsidy", "bonus", "feedin")}
    fixed: dict[str, dict] = {}
    for r in rs:
        k = "fixed" if r["kind"] == "fixed" else "feedin" if r["kind"] == "feedin" else r["section"]
        if k not in costs:
            continue
        costs[k] += r["eur"] * (1 if k == "feedin" else vat_f)       # Einspeisegutschrift ohne USt.
        if k == "fixed":
            f = fixed.setdefault(r["name"], {"name": r["name"], "section": r["section"], "from": r["from"].isoformat(),
                                             "to": r["to"].isoformat(), "qty": 0.0, "unit": r["unit"], "eur": 0.0})
            f["qty"] += r["qty"]
            f["eur"] += r["eur"] * vat_f
            f["from"], f["to"] = min(f["from"], r["from"].isoformat()), max(f["to"], r["to"].isoformat())
    for f in fixed.values():
        f["qty"], f["eur"] = round(f["qty"], 2), round(f["eur"], 2)
    return {"number": num.group(1), "issued": _d(issued.group(1)).isoformat() if issued else None,
            "costs": {k: round(v, 2) for k, v in costs.items()}, "fixed": list(fixed.values()),
            "period_from": a.isoformat(), "period_to": b.isoformat(),
            "total_eur": _f(total.group(1)) if total else None,
            "title": re.sub(r"\s+", " ", title.group(1)).strip() if title else "Stromrechnung",
            "import": periods(imp), "export": periods(exp)}


def periods(by_day: dict[date, float]) -> list[dict]:
    """Tageswerte → zusammenhängende Zeiträume mit gleichem Preis."""
    out: list[dict] = []
    for d in sorted(by_day):
        v = by_day[d]
        last = out[-1] if out else None
        if last and last["ct"] == v and date.fromisoformat(last["to_date"]) + timedelta(days=1) == d:
            last["to_date"] = d.isoformat()
        else:
            out.append({"from_date": d.isoformat(), "to_date": d.isoformat(), "ct": v})
    return out


def cut(plans: list[dict], a: str, b: str, pred) -> list[dict]:
    """Den Zeitraum a..b aus allen Tarifen entfernen, auf die pred zutrifft (Tarife werden ggf. geteilt)."""
    out = []
    for p in plans:
        lo, hi = p.get("from_date") or "0000-01-01", p.get("to_date") or "9999-12-31"
        if not pred(p) or hi < a or lo > b:
            out.append(p)
            continue
        if lo < a:
            out.append({**p, "to_date": (date.fromisoformat(a) - timedelta(days=1)).isoformat()})
        if hi > b:
            out.append({**p, "from_date": (date.fromisoformat(b) + timedelta(days=1)).isoformat()})
    return out


LABEL = "Rechnung Energie Steiermark"


def merge(plans: list[dict], periods_: list[dict], grid_included: bool) -> list[dict]:
    """Preise einer Rechnung als Tarife eintragen: im Rechnungszeitraum ersetzen sie Tarife früherer Rechnungen und
    importierter Tarifdateien; von Hand eingetragene Tarife bleiben (die Rechnung beginnt später und gilt daher)."""
    if not periods_:
        return plans
    a, b = periods_[0]["from_date"], periods_[-1]["to_date"]
    auto = lambda p: str(p.get("label") or "").startswith(("Import:", LABEL))
    kept = cut(plans, a, b, auto)
    new = [{"from_date": p["from_date"], "to_date": p["to_date"], "kind": "fixed", "ct": p["ct"], "label": LABEL,
            **({"grid_included": True} if grid_included else {})} for p in periods_]
    return sorted(kept + new, key=lambda p: p.get("from_date") or "")
