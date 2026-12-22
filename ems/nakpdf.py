"""Netzanschlusskonzept (PDF) lesen: Leistungen, Gültigkeit und Regelkennlinien aus dem Text.

Ausgewertet wird Text – aus dem PDF selbst oder bei eingescannten Dokumenten aus der Texterkennung (ems.ocr).
Tabellen, die in einem Text-PDF als Bild eingebettet sind (bei manchen Netzbetreibern LFSM-O und die
Schutzeinstellungen), bleiben von Hand einzutragen. Persönliche Angaben (Name, Adresse, Zählpunkt …) werden nicht übernommen.
"""
from __future__ import annotations

import calendar
import re

_NUM = r"[-+]?\d+(?:[.,]\d+)?"


def _f(s: str) -> float:
    return float(s.replace(".", "").replace(",", ".")) if re.fullmatch(r"[-+]?\d{1,3}(\.\d{3})+(,\d+)?", s) \
        else float(s.replace(",", "."))


MONTHS = {"jänner": 1, "januar": 1, "februar": 2, "feber": 2, "märz": 3, "april": 4, "mai": 5, "juni": 6, "juli": 7,
          "august": 8, "september": 9, "oktober": 10, "november": 11, "dezember": 12}


def _add_months(iso: str, n: int) -> str:
    y, m, d = map(int, iso.split("-"))
    y, m = y + (m - 1 + n) // 12, (m - 1 + n) % 12 + 1
    return f"{y:04d}-{m:02d}-{min(d, calendar.monthrange(y, m)[1]):02d}"


def _date(d: str, m: str, y: str) -> str:
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def is_nak(text: str) -> bool:
    t = text.lower()
    return "netzanschlusskonzept" in t and any(k in t for k in ("netzwirksame", "maximalkapazit", "regelkennlinie",
                                                                "ladeeinrichtung", "ladestation"))


def _curve_groups(text: str) -> list[dict]:
    """Folgen u_a = …, u_b = … (bis u_d) in Gruppen; jede Gruppe beginnt bei u_a."""
    groups: list[dict] = []
    for m in re.finditer(r"\bu[_ ]?([a-d])\s*=\s*(" + _NUM + r")\s*%", text, re.I):
        k, v = m.group(1).lower(), _f(m.group(2))
        if k == "a" or not groups or k in groups[-1]:
            groups.append({})
        groups[-1][k] = v
    return groups


def parse(text: str) -> dict:
    """→ {values: {Feld: Wert}, curves: {…}, issued, number, found: [...], missing: [...]}"""
    flat = re.sub(r"[ \t]+", " ", text)
    one = re.sub(r"\s+", " ", text)
    vals: dict = {}
    curves: dict = {}

    m = re.search(r"bis\s+(?:zum\s+)?(\d{1,2})\.(\d{1,2})\.(\d{4})\s+gültig", one, re.I) or \
        re.search(r"gültig\s+bis\s+(?:zum\s+)?(\d{1,2})\.(\d{1,2})\.(\d{4})", one, re.I)
    if m:
        vals["valid_until"] = _date(*m.groups())
    m = re.search(r"Maximalkapazität\s+(?:von\s+|:\s*)?(" + _NUM + r")\s*(kVA|kW)", one, re.I)
    if m:
        vals["max_capacity_kva"] = _f(m.group(1))
    m = re.search(r"netzwirksame\s+Leistung[^.]{0,80}?(?:beträgt|:|von)\s*(" + _NUM + r")\s*(kVA|kW)", one, re.I)
    if m:
        vals["contract_kva"] = _f(m.group(1))
        vals["contract_unit"] = "kVA" if m.group(2).lower() == "kva" else "kW"

    for g in _curve_groups(flat):
        if "c" in g and "d" in g and "qu_ua" not in curves:
            curves.update({"qu_ua": g.get("a"), "qu_ub": g.get("b"), "qu_uc": g["c"], "qu_ud": g["d"]})
        elif "c" not in g and "a" in g and "b" in g and "pu_ua" not in curves:
            curves.update({"pu_ua": g["a"], "pu_ub": g["b"]})
    m = re.search(r"[+]?\s*Q\s*/\s*S\w*\s*=\s*\+?(" + _NUM + r")", flat)
    if m:
        q = abs(_f(m.group(1)))
        curves["qu_q"] = q / 100 if q > 1 else q
    # LFSM-O, wenn als Text vorhanden (sonst meist als Bild)
    lf = re.search(r"LFSM[^\n]*", flat)
    if lf:
        seg = flat[lf.start(): lf.start() + 600]
        m = re.search(r"(?:f_?1|f\s*Start|Startfrequenz|Beginn)\D{0,12}(" + _NUM + r")\s*Hz", seg, re.I) or \
            re.search(r"(5[01][.,]\d{1,2})\s*Hz", seg)
        if m:
            curves["lfsm_f"] = _f(m.group(1))
        m = re.search(r"Statik\D{0,12}(" + _NUM + r")\s*%", seg, re.I)
        if m:
            curves["lfsm_droop"] = _f(m.group(1))
    # Ladeeinrichtung (eigenes NAK für eine Wallbox)
    m = re.search(r"(?:Ladeeinrichtung|Ladestation|Ladepunkt)[^.]{0,120}?max(?:imale[nr]?|\.)?\s*(?:Lade)?leistung\s*"
                  r"(?:von|:)?\s*(" + _NUM + r")\s*kW\b", one, re.I) or \
        re.search(r"(?:Ladeeinrichtung|Ladestation|Ladepunkt)[^.]{0,120}?(?:max(?:imal)?\.?\s*)?(" + _NUM + r")\s*kW", one, re.I)
    if m:
        vals["ev_max_kw"] = _f(m.group(1))
    curves = {k: v for k, v in curves.items() if v is not None}

    issued = None
    m = re.search(r"Datum:?\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", one)
    if m:
        issued = _date(*m.groups())
    if not issued:                          # „1. März 2024“ (erstes Datum nach der Überschrift)
        i = max(one.lower().find("netzanschlusskonzept"), 0)
        m = re.search(r"\b(\d{1,2})\.\s*(" + "|".join(MONTHS) + r")\s+(\d{4})\b", one[i:i + 400], re.I)
        if m:
            issued = _date(m.group(1), MONTHS[m.group(2).lower()], m.group(3))
    m = re.search(r"ab\s+Ausstellungsdatum\s+(?:für\s+)?(\d{1,2})\s+Monate", one, re.I)
    if m and issued and "valid_until" not in vals:
        vals["valid_until"] = _add_months(issued, int(m.group(1)))
    m = re.search(r"\bTicket:?\s*([A-Z0-9_\-/]{4,40})", one)
    number = m.group(1) if m else None
    want = ["valid_until", "max_capacity_kva", "contract_kva"]
    missing = [k for k in want if k not in vals]
    want_c = ["qu_ua", "qu_ub", "qu_uc", "qu_ud", "qu_q", "pu_ua", "pu_ub", "lfsm_f", "lfsm_droop"]
    missing += [k for k in want_c if k not in curves]
    if "ev_max_kw" in vals:                 # NAK einer Ladeeinrichtung: keine Erzeugerwerte erwartet
        missing = [k for k in missing if k == "valid_until"]
    return {"values": vals, "curves": curves, "issued": issued, "number": number,
            "found": sorted(list(vals) + list(curves)), "missing": missing}


def apply(nak_cfg: dict, res: dict) -> tuple[dict, list[str]]:
    """Gelesene Werte in die NAK-Einstellungen übernehmen → (neue Einstellungen, geänderte Felder)."""
    new = {**nak_cfg, "curves": dict(nak_cfg.get("curves") or {})}
    changed = []
    for k, v in res["values"].items():
        if new.get(k) != v:
            new[k] = v
            changed.append(k)
    for k, v in res["curves"].items():
        if new["curves"].get(k) != v:
            new["curves"][k] = v
            changed.append(k)
    if res["values"].get("ev_max_kw") is not None and not new.get("ev_contact_required"):
        pass                                  # Ansteuerung hängt von Leistung und Baujahr ab – nicht raten
    if changed:
        new["enabled"] = True
    return new, changed
