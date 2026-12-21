"""Lastprofil (Viertelstunden) für den Tarifkalkulator der E-Control als CSV.

Format laut E-Control („Lastprofil-Format-Vorlagen für Smart-Meter Vergleiche“):
- Kopfzeile „Ende Ablesezeitraum;Messintervall;Abrechnungsmaßeinheit;Verbrauch“, ISO-8859-1, Zeilenende CRLF;
- je Viertelstunde eine Zeile mit dem Ende des Intervalls in Ortszeit mit UTC-Versatz (2025-01-01T00:15+01:00), „QH“,
  „KWH“ und dem Verbrauch in kWh mit Dezimalkomma (höchstens 5 Nachkommastellen, nicht negativ);
- Zeitumstellung: im März folgt auf 01:45+01:00 03:00+02:00, im Oktober kommen 02:00–02:45 zweimal vor (+02:00, +01:00);
- 355 bis 375 Tage, lückenlos aufsteigend, Summe über 0 und höchstens 100.000 kWh.

Quelle sind die Viertelstundenwerte des EMS (Netzbezug bzw. Verbrauch); fehlt eine Viertelstunde, wird der Stundenwert
gleichmäßig aufgeteilt, fehlt auch der, steht 0.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .gridfees import Q15_HOME, Q15_IMPORT

KINDS = {"import": ("Netzbezug", Q15_IMPORT), "home": ("Verbrauch (ohne PV und Speicher)", Q15_HOME)}
HEADER = "Ende Ablesezeitraum;Messintervall;Abrechnungsmaßeinheit;Verbrauch"
MIN_DAYS, MAX_DAYS, MAX_KWH = 355, 375, 100_000


def _stamp(ts: float, tz: ZoneInfo) -> str:
    d = datetime.fromtimestamp(ts, tz)
    off = int(d.utcoffset().total_seconds() // 60)
    sign = "+" if off >= 0 else "-"
    return f"{d:%Y-%m-%dT%H:%M}{sign}{abs(off) // 60:02d}:{abs(off) % 60:02d}"


def _num(v: float) -> str:
    s = f"{max(0.0, v):.5f}".rstrip("0").rstrip(".")
    return (s or "0").replace(".", ",")


def build(db, tz_name: str, first: date, last: date, kind: str, hourly) -> tuple[list[tuple[str, float]], dict]:
    """Viertelstunden first 00:00 … last 24:00 (Ortszeit) → [(Ende, kWh)], Kennzahlen.
    hourly(start, end) liefert [(Stundenbeginn, Wh)] als Ersatz für fehlende Viertelstunden."""
    if kind not in KINDS:
        raise ValueError("Unbekannte Art des Lastprofils")
    days = (last - first).days + 1
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ValueError(f"Der Tarifkalkulator braucht 355 bis 375 Tage – gewählt sind {days}")
    tz = ZoneInfo(tz_name)
    a = datetime(first.year, first.month, first.day, tzinfo=tz).timestamp()
    nd = last + timedelta(days=1)
    b = datetime(nd.year, nd.month, nd.day, tzinfo=tz).timestamp()
    q = {r["ts"]: r["avg"] for r in db.query("SELECT ts, avg FROM series WHERE key=? AND ts>=? AND ts<?",
                                              (KINDS[kind][1], int(a), int(b)))}
    hours = dict(hourly(a, b))
    rows, n_q, n_h, n_0, total = [], 0, 0, 0, 0.0
    ts = int(a)
    while ts < b:
        v = q.get(ts)
        if v is not None:
            kwh, n_q = max(0.0, v) / 4, n_q + 1
        else:
            h = hours.get(ts - ts % 3600)
            if h is not None:
                kwh, n_h = max(0.0, h) / 4000, n_h + 1
            else:
                kwh, n_0 = 0.0, n_0 + 1
        kwh = round(kwh, 5)
        total += kwh
        rows.append((_stamp(ts + 900, tz), kwh))
        ts += 900
    stats = {"kind": kind, "name": KINDS[kind][0], "from": first.isoformat(), "to": last.isoformat(), "days": days,
             "quarters": len(rows), "measured": n_q, "from_hours": n_h, "missing": n_0, "kwh": round(total, 1)}
    if total <= 0:
        raise ValueError("Im gewählten Zeitraum gibt es keine Verbrauchswerte")
    if total > MAX_KWH:
        raise ValueError("Der Tarifkalkulator nimmt höchstens 100.000 kWh an")
    return rows, stats


def csv_bytes(rows: list[tuple[str, float]]) -> bytes:
    lines = [HEADER] + [f"{t};QH;KWH;{_num(v)}" for t, v in rows]
    return ("\r\n".join(lines) + "\r\n").encode("iso-8859-1")
