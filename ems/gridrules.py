"""Unterlagen des Netzbetreibers einlesen: Anschlussregeln (technische Ausführungsrichtlinien) und Hüllkurvenkonzept.

Alles wird generisch aus dem Text gelesen; Name des Netzbetreibers, Umspannwerke und Tabellen bleiben lokal in der
Datenbank. Fehlende Werte fallen auf die österreichweit harmonisierten Vorgaben (TOR Erzeuger Typ A) zurück.
"""
from __future__ import annotations

import re
from collections import Counter

from .gridcode import TOR_TYPE_A

# Österreichweit übliche Grenzwerte (TOR / harmonisierte Anschlussregeln) – Grundlage, solange nichts eingelesen ist
DEFAULT_LIMITS = {
    "na_protection_kva": 30.0,    # bis einschließlich dieser Maximalkapazität kein zentraler NA-Schutz
    "three_phase_kva": 3.68,      # ab dieser Nennscheinleistung dreiphasiger Anschluss
    "unbalance_kva": 3.68,        # höchste unsymmetrische Einspeisung (auch mit Speicher)
    "ev_register_kva": 3.6,       # Ladeeinrichtungen ab dieser Leistung anmelden (dreiphasig)
    "ev_approval_kva": 11.0,      # ab dieser Leistung vorherige Zustimmung des Netzbetreibers
    "ev_interface_kva": 22.0,     # darüber Schnittstelle für eine Leistungsvorgabe des Netzbetreibers
    "ev_unbalance_a": 16.0,       # Unsymmetrie der Leiterströme je Leiter
    "wlv_relay": 1,               # Relais des Smart Meters für die Wirkleistungsvorgabe
    "wlv_relay_v": 24.0,
    "wlv_relay_a": 2.0,
}
LIMIT_LABELS = {
    "na_protection_kva": ("Ohne zentralen NA-Schutz bis", "kVA"),
    "three_phase_kva": ("Dreiphasiger Anschluss ab", "kVA"),
    "unbalance_kva": ("Unsymmetrische Einspeisung höchstens", "kVA"),
    "ev_register_kva": ("Ladeeinrichtung anmelden ab", "kVA"),
    "ev_approval_kva": ("Ladeeinrichtung: Zustimmung nötig ab", "kVA"),
    "ev_interface_kva": ("Ladeeinrichtung: Schnittstelle für Leistungsvorgabe über", "kVA"),
    "ev_unbalance_a": ("Unsymmetrie Ladeströme je Leiter höchstens", "A"),
    "wlv_relay": ("Wirkleistungsvorgabe über Smart-Meter-Relais Nr.", ""),
    "wlv_relay_v": ("Relais höchstens", "V"),
    "wlv_relay_a": ("Relais höchstens", "A"),
}
# Unterlagen für die Betriebserlaubnis (Schlüssel wie NAK_DOCS bzw. Archiv-Arten)
REQUIRED_DOCS = {
    "nak_signed": r"Netzanschlusskonzept\s*\(vom Errichter",
    "completion": r"Fertigstellungsmeldung",
    "install_doc": r"Installationsdokument",
    "inverter_params": r"Wechselrichter\s*-?\s*einstellungen|Einstellungen\s+der\s+Wechselrichter",
    "na_protection": r"Externen\s+Netzentkuppelschutz",
}
SEASON_KEYS = ("summer", "trans1", "trans2", "winter")
_MONTHS = {"jan": 1, "feb": 2, "mär": 3, "mar": 3, "märz": 3, "apr": 4, "april": 4, "mai": 5, "jun": 6, "juni": 6,
           "jul": 7, "juli": 7, "aug": 8, "sep": 9, "sept": 9, "okt": 10, "nov": 11, "dez": 12}


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text or "")


# ---------------------------------------------------------------------------- Erkennung
def operator_name(text: str) -> str | None:
    """Name des Netzbetreibers, wie er im Dokument am häufigsten genannt wird („… im Netz(gebiet) der X“)."""
    t = _flat(text)
    cands = re.findall(r"(?:Verteilernetz|Netzgebiet|Netz)\s+der\s+([A-ZÄÖÜ][\wÄÖÜäöüß\-]+(?:\s+(?:Netz|Netze|GmbH|AG))?)", t)
    cands = [c for c in cands if c.lower() not in ("netzbetreiber", "netzbenutzer", "anlage", "kundenanlage", "e")]
    return Counter(cands).most_common(1)[0][0] if cands else None


def is_rules(text: str) -> bool:
    t = _flat(text)
    return bool(re.search(r"Erzeugungsanlagen", t) and re.search(r"Netzentkupp|Freischaltstelle", t)
                and re.search(r"Wirkleistungsvorgabe|Q\s*\(\s*U\s*\)", t))


def is_envelope(text: str) -> bool:
    t = _flat(text)
    return "Hüllkurve" in t and bool(re.search(r"Nahbereich", t)) and bool(re.search(r"Pmax\s*,?\s*Tag", t))


def doc_date(text: str, name: str = "") -> str | None:
    """Stand des Dokuments: TT.MM.JJJJ im Text (erste Seite) oder JJJJMMTT im Dateinamen."""
    m = re.search(r"\b(\d{2})\.(\d{2})\.(20\d{2})\b", (text or "")[:3000])
    if m:
        return f"{m[3]}-{m[2]}-{m[1]}"
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", name or "")
    if m and 1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31:
        return f"{m[1]}-{m[2]}-{m[3]}"
    return None


# ---------------------------------------------------------------------------- Anschlussregeln
def _first(pattern: str, t: str, flags=re.I):
    m = re.search(pattern, t, flags)
    return m


def parse_rules(text: str, name: str = "") -> dict:
    """Grenzwerte, Kennlinien (Netzebene 7), Schutzwerte und geforderte Unterlagen aus den Anschlussregeln."""
    t = _flat(text)
    limits: dict[str, float] = {}

    def put(key, pattern, conv=_num):
        m = _first(pattern, t)
        if m:
            try:
                limits[key] = conv(m.group(1))
            except ValueError:
                pass

    put("na_protection_kva", r"bis\s+(\d+(?:,\d+)?)\s*kVA\s+Nennscheinleistung\s+kann\s+die\s+Schaltstelle")
    if "na_protection_kva" not in limits:
        put("na_protection_kva", r"über\s+(\d+(?:,\d+)?)\s*kVA\s+mit\s+mehreren\s+Wechselrichtern")
    put("three_phase_kva", r"Ab\s+einer\s+Nennscheinleistung\s+der\s+Stromerzeugungsanlage\s+von\s+(\d+(?:,\d+)?)\s*kVA")
    put("unbalance_kva", r"unsymmetrische\s+Einspeisung.{0,160}?(\d+,\d+)\s*kVA\s+überschreiten")
    put("ev_register_kva", r"Bemessungsleistungen\s*≥?\s*(\d+(?:,\d+)?)\s*kVA\s+beim\s+Netzbetreiber\s+anzumelden")
    put("ev_approval_kva", r"Leistungen\s+ab\s+(\d+(?:,\d+)?)\s*kVA\s+bedarf\s+es")
    put("ev_interface_kva", r"Bemessungsscheinleistung\s+von\s*(\d+(?:,\d+)?)\s*kVA\s+überschreiten")
    put("ev_unbalance_a", r"Unsymmetrie\s+der\s+Leiterströme\s+muss\s+auf\s+maximal\s+(\d+(?:,\d+)?)\s*A")
    put("wlv_relay", r"Relais\s+Nr\.\s*(\d)", int)
    put("wlv_relay_v", r"Relais\s+darf\s+mit\s+einer\s+maximalen\s+Spannung\s+von\s*(\d+(?:,\d+)?)\s*V")
    put("wlv_relay_a", r"maximalen\s+Stromstärke\s+von\s*(\d+(?:,\d+)?)\s*A")

    curves: dict[str, float] = {}
    # Q(U) für das Ortsnetz (Netzebene 7): Stützpunkte a–d und Q/S
    seg = _first(r"Netzebene\s*7.{0,400}?(Stützpunkt.{0,400})", t)
    if seg:
        m = re.search(r"\ba\s+(\d{2,3})\s+\d{3}\s+\d{3}\s+(\d+(?:,\d+)?)\b.*?\bb\s+(\d{2,3})\s+\d{3}\s+\d{3}\s+0\b.*?"
                      r"\bc\s+(\d{2,3})\s+\d{3}\s+\d{3}\s+0\b.*?\bd\s+(\d{2,3})\s+\d{3}\s+\d{3}\s+-\s?(\d+(?:,\d+)?)", seg.group(1))
        if m:
            curves.update(qu_ua=_num(m[1]), qu_ub=_num(m[3]), qu_uc=_num(m[4]), qu_ud=_num(m[5]),
                          qu_q=round(_num(m[2]) / 100, 3))
    m = _first(r"P\s*\(\s*U\s*\).{0,600}?\ba\s+(\d{3}(?:,\d)?)\s+\d{3}\s+\d{3}\s+100\b.{0,20}?\bb\s+(\d{3}(?:,\d)?)\s+\d{3}\s+\d{3}\s+0\b", t)
    if m:
        curves.update(pu_ua=_num(m[1]), pu_ub=_num(m[2]))
    # Freischaltstelle (Niederspannung): U in V (LL), V (LN), Faktor, Zeit
    for key, pat in (("trip_ov2", r"Ueff\s*>>"), ("trip_ov1", r"Ueff\s*>(?!>)"), ("trip_uv1", r"Ueff\s*<(?!<)"),
                     ("trip_uv2", r"Ueff\s*<<")):
        m = re.search(pat + r"[^\d]{0,40}?(\d{2,3})\s+(\d{2,3})\s+(\d,\d{1,2})\s+(\d+(?:,\d+)?)", t)
        if m:
            curves[f"{key}_u"] = round(_num(m[3]) * 100, 1)
            curves[f"{key}_t"] = _num(m[4])
    m = _first(r"Überfrequenzschutz\s+f\s*>.{0,40}?\]\s*(\d{2},\d)\s+(\d+(?:,\d+)?)", t)
    if m:
        curves.update(trip_of_f=_num(m[1]), trip_of_t=_num(m[2]))
    m = _first(r"Unterfrequenzschutz\s+f\s*<.{0,40}?\]\s*(\d{2},\d)\s+(\d+(?:,\d+)?)", t)
    if m:
        curves.update(trip_uf_f=_num(m[1]), trip_uf_t=_num(m[2]))
    m = _first(r"Beginn\s+des\s+LFSM-O\s+Modus\s+(\d{2},\d{1,2})\s*Hz", t)
    if m:
        curves["lfsm_f"] = _num(m[1])
    m = _first(r"Einzustellende\s+Statik\s+(\d+(?:,\d+)?)\s*%", t)
    if m:
        curves["lfsm_droop"] = _num(m[1])
    m = _first(r"Zeitverzögerung\s+zur\s+(?:Aktivierung|Archivierung)\s+des\s+LFSM-O\s+Modus\s+(\d+(?:,\d+)?)\s*s", t)
    if m:
        curves["lfsm_t"] = _num(m[1])

    wlv = None
    m = _first(r"Logik\s+für\s+WLV\s+(\d+(?:\s*/\s*\d+)+)", t)
    if m:
        wlv = [int(x) for x in re.findall(r"\d+", m[1])]
    docs = [k for k, p in REQUIRED_DOCS.items() if re.search(p, t, re.I)]
    found = sorted(list(limits) + list(curves))
    return {"operator": operator_name(text), "date": doc_date(text, name), "limits": limits, "curves": curves,
            "wlv_stages": wlv, "docs": docs, "found": found,
            "differs": {k: v for k, v in curves.items() if k in TOR_TYPE_A and abs(TOR_TYPE_A[k] - v) > 1e-6}}


def limits_of(rules: dict | None) -> dict:
    """Gültige Grenzwerte: eingelesene Werte, sonst die Vorgaben."""
    return {**DEFAULT_LIMITS, **((rules or {}).get("limits") or {})}


# ---------------------------------------------------------------------------- Hüllkurvenkonzept
_ROW = re.compile(r"\b([abcd])\s+(\d{1,2}:\d{2}|-)\s+(\d{1,2}:\d{2}|-)\s+(\d{1,2}:\d{2}|-)\s+(\d{1,2}:\d{2}|-)\s*$")
_PCT = re.compile(r"Pmax\s*,?\s*Tag\s+(\d+)\s*%\s+(\d+)\s*%\s+(\d+)\s*%\s+(\d+)\s*%")


def _months(s: str) -> list[int]:
    s = s.lower().replace(".", "")
    rng = re.match(r"\s*([a-zä]+)\s*-\s*([a-zä]+)\s*$", s)
    if rng and rng[1] in _MONTHS and rng[2] in _MONTHS:
        a, b = _MONTHS[rng[1]], _MONTHS[rng[2]]
        return list(range(a, b + 1)) if a <= b else list(range(a, 13)) + list(range(1, b + 1))
    return sorted({_MONTHS[w] for w in re.findall(r"[a-zä]+", s) if w in _MONTHS})


def _hhmm(s: str) -> str | None:
    if s == "-":
        return None
    h, m = s.split(":")
    return f"{int(h):02d}:{m}"


def parse_envelope(pages: list[str], name: str = "") -> dict:
    """Hüllkurven je Nahbereich (Umspannwerk): {"areas": [{id, name, seasons}], "months": {...}}.
    Erwartet je Seite eine Tabelle mit den Zeilen a–d (Uhrzeiten je Jahreszeit), Pmax,Tag und „Nahbereich-ID: n“."""
    areas, months = [], {}
    for page in pages:
        mid = re.search(r"Nahbereich(?:s)?-?\s*ID\s*:\s*(\d+)", page)
        if not mid:
            continue
        lines = [ln for ln in page.splitlines() if ln.strip()]
        title = lines[0].strip() if lines else ""
        title = re.sub(r"\s{2,}.*", "", title)[:80]
        rows = {}
        for ln in lines:
            m = _ROW.search(ln)
            if m:
                rows[m[1]] = [_hhmm(x) for x in m.groups()[1:]]
        pm = _PCT.search(_flat(page))
        if len(rows) < 4 or not pm:
            continue
        if not months:
            ps = re.findall(r"\(([A-Za-zÄäöüÖÜ.,\s-]+)\)", page)
            ms = [_months(p) for p in ps]
            ms = [m for m in ms if m]
            if len(ms) >= 4:
                months = dict(zip(SEASON_KEYS, ms[:4]))
        seasons = {}
        for i, key in enumerate(SEASON_KEYS):
            s = {k: rows[k][i] for k in "abcd"}
            pct = float(pm.group(i + 1))
            if pct >= 100 or not all(s.values()):
                s = {k: None for k in "abcd"}
            seasons[key] = {**s, "day_pct": pct}
        areas.append({"id": int(mid[1]), "name": title, "seasons": seasons})
    months = months or {"summer": [4, 5, 6, 7, 8, 9], "trans1": [3, 10], "trans2": [2, 11], "winter": [1, 12]}
    for a in areas:
        for k, s in a["seasons"].items():
            s["months"] = months.get(k, [])
    return {"operator": operator_name("\n".join(pages)), "date": doc_date("\n".join(pages), name),
            "areas": sorted(areas, key=lambda a: a["id"]), "months": months}


def envelope_for(concept: dict | None, area_id: int | None) -> dict | None:
    """Jahreszeiten für EnvelopeConfig.seasons aus dem Konzept für einen Nahbereich."""
    if not concept or area_id is None:
        return None
    for a in concept.get("areas", []):
        if a["id"] == area_id:
            return {k: dict(v) for k, v in a["seasons"].items()}
    return None


def nahbereich_id(text: str) -> int | None:
    """Nahbereichs-ID aus einem NAK oder einer Abfrage („1.679.1“ → 1, „Nahbereichs-ID: 2“ → 2)."""
    t = _flat(text)
    m = re.search(r"Nahbereich(?:s)?-?\s*ID(?:\s+der\s+Hüllkurve)?\s*[:=]?\s*(\d{1,3})\b", t)
    if m:
        return int(m[1])
    m = re.search(r"Nahbereich\w*\s*(?:abfrage)?\s*(?:liefert)?\s*:?\s*(\d{1,3})\.\d+\.\d+", t)
    return int(m[1]) if m else None
