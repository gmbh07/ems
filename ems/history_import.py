"""Historische Energiedaten aus Datei-Exporten importieren (z. B. Fronius Solar.web: Analyse → Daten exportieren).

Unterstützt CSV (Trennzeichen ; , oder Tab, Dezimalkomma) und Excel (.xlsx, ohne Zusatzbibliothek gelesen).
Die Spalten werden an der Überschrift erkannt (Bezug, Einspeisung, Erzeugung, Verbrauch, Batterie laden/entladen)
und lassen sich in der Vorschau ändern. Werte in Wh/kWh je Intervall oder als Leistung (W/kW) je Intervall.

Was geschrieben wird:
* Stundenwerte in die Energie-Statistik (energy) – Grundlage für Energie, Kosten und Wirtschaftlichkeit. Tages- oder
  Monatswerte werden auf die Stunden verteilt (PV nach Tageslichtkurve, sonst gleichmäßig).
* bei Intervallen bis 15 Minuten zusätzlich Leistungskurven (Verlauf) und Viertelstunden-Mittelwerte von Bezug und
  Verbrauch (Netzentgelte: höchste Viertelstunde je Monat).

Standard: nur Stunden, für die das EMS selbst noch keine Werte hat. Jeder Import lässt sich rückgängig machen.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import statistics
import time
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

MAX_BYTES = 200 * 1024 * 1024
KEYS = {"grid_import": "Netzbezug", "grid_export": "Einspeisung", "pv": "PV-Erzeugung", "home": "Verbrauch",
        "battery_charge": "Speicher laden", "battery_discharge": "Speicher entladen"}
UNITS = ("Wh", "kWh", "W", "kW")
SCHEMA = """
CREATE TABLE IF NOT EXISTS imports(id INTEGER PRIMARY KEY, ts REAL, name TEXT, info TEXT);
CREATE TABLE IF NOT EXISTS import_rows(import_id INTEGER NOT NULL, tbl TEXT NOT NULL, key TEXT NOT NULL,
    ts INTEGER NOT NULL, old REAL);
CREATE INDEX IF NOT EXISTS import_rows_id ON import_rows(import_id);
"""


# ---------------------------------------------------------------------------------------------- Datei lesen
def _xlsx_rows(data: bytes) -> list[list]:
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            with z.open("xl/sharedStrings.xml") as f:       # schrittweise lesen (große Dateien)
                for _ev, si in ET.iterparse(f):
                    if si.tag == "{%s}si" % ns["m"]:
                        shared.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
                        si.clear()
        sheet = "xl/worksheets/sheet1.xml"
        try:          # erstes Blatt laut Arbeitsmappe
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            first = wb.find("m:sheets/m:sheet", ns)
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            target = next(r.get("Target") for r in rels if r.get("Id") == first.get(rel_ns))
            sheet = "xl/" + target.lstrip("/").removeprefix("xl/")
        except (KeyError, StopIteration, AttributeError, ET.ParseError):
            pass
        if sheet not in names:
            raise ValueError("Excel-Datei ohne Tabellenblatt")
        rows = []
        row_tag = "{%s}row" % ns["m"]
        with z.open(sheet) as f:
            for _ev, r in ET.iterparse(f):
                if r.tag != row_tag:
                    continue
                rows.append(_xlsx_row(r, ns, shared))
                r.clear()               # Speicher sofort freigeben
        return rows


def _xlsx_row(r, ns: dict, shared: list[str]) -> list:
    out: list = []
    for c in r.findall("m:c", ns):
        ref = c.get("r") or ""
        col = 0
        for ch in re.match(r"[A-Z]*", ref).group(0):
            col = col * 26 + ord(ch) - 64
        col = col - 1 if col else len(out)
        while len(out) < col:
            out.append(None)
        t, v = c.get("t"), c.find("m:v", ns)
        if t == "s" and v is not None:
            val = shared[int(v.text)]
        elif t == "inlineStr":
            val = "".join(x.text or "" for x in c.iter("{%s}t" % ns["m"]))
        elif v is None or v.text is None:
            val = None
        elif t in ("str", "e"):
            val = v.text
        elif t == "b":
            val = v.text == "1"
        else:
            try:
                val = float(v.text)
            except ValueError:
                val = v.text
        out.append(val)
    return out


def _csv_rows(data: bytes) -> list[list]:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:20000]
    delim = max(";,\t", key=lambda d: sample.count(d))
    lines = text.splitlines()
    del text
    rows = []
    for r in csv.reader(lines, delimiter=delim):
        for j, c in enumerate(r):           # Zahlen gleich umwandeln: braucht viel weniger Speicher
            if c and _NUM_CELL.fullmatch(c):
                v = parse_num(c)
                if v is not None:
                    r[j] = _Num(v)
        rows.append(r)
    return rows


_NUM_CELL = re.compile(r"[-+]?\d[\d.,]*")


class _Num(float):
    """Zahl aus einer CSV-Zelle: nie ein Excel-Datum (parse_time), Text wie in der Datei."""
    __slots__ = ()

    def __str__(self) -> str:
        return str(int(self)) if self.is_integer() else float.__repr__(self)


def read_rows(data: bytes) -> list[list]:
    if not data:
        raise ValueError("Datei ist leer")
    if len(data) > MAX_BYTES:
        raise ValueError("Datei ist zu groß (höchstens 200 MB)")
    if data[:2] == b"PK":
        try:
            return _xlsx_rows(data)
        except zipfile.BadZipFile as exc:
            raise ValueError("Excel-Datei beschädigt") from exc
    if data[:4] == b"\xd0\xcf\x11\xe0":
        raise ValueError("Altes Excel-Format (.xls) – bitte als .xlsx oder CSV exportieren")
    return _csv_rows(data)


# ---------------------------------------------------------------------------------------------- Werte
_FORMATS = ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%y %H:%M", "%d.%m.%Y", "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y",
            "%m.%Y", "%Y-%m", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M")


def parse_time(v) -> datetime | None:
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, (int, float)) and not isinstance(v, (bool, _Num)):
        if 20000 < v < 80000:                     # Excel-Datum (Tage seit 30.12.1899)
            return datetime(1899, 12, 30) + timedelta(days=float(v))
        return None
    s = str(v or "").strip()
    if not s or len(s) > 40:
        return None
    s = re.sub(r"(\+\d\d:?\d\d|Z)$", "", s).strip()
    for f in _FORMATS:
        try:
            return datetime.strptime(s, f)
        except ValueError:
            continue
    return None


def parse_num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return None if isinstance(v, float) and math.isnan(v) else float(v)
    s = str(v).strip().replace("\u00a0", "").replace(" ", "")
    if not s or s in ("-", "–", "n/a", "N/A"):
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "").lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")).strip()


def guess_key(header: str) -> str | None:
    h = _norm(header)
    flat = h.replace(" ", "").replace("_", "")
    if "batt" in flat and flat.endswith("grid"):           # Anteil aus dem Netz – schon in laden/entladen enthalten
        return None
    # Feldnamen der Solar.web-Daten (z. B. EnergyPurchased, EnergyFeedIn, EnergyProductionTotal)
    for k, names in (("grid_import", ("energypurchased",)), ("grid_export", ("energyfeedin",)),
                     ("battery_discharge", ("energybattdischarge",)), ("battery_charge", ("energybattcharge",)),
                     ("pv", ("energyproductiontotal", "energyoutput")), ("home", ("energyconsumptiontotal",))):
        if any(flat.endswith(x) or flat == x for x in names) and "grid" not in flat[-4:]:
            return k
    if not h or any(x in h for x in ("eigenverbrauch", "autarkie", "self", "soc", "ladezustand", "%", "co2",
                                     "temperatur", "spannung", "voltage", "ertrag in", "einsparung", "verguetung")):
        return None
    if any(x in h for x in ("einspeis", "ins netz", "to grid", "feed", "export", "verkauf", "netzeinspeis")):
        return "grid_export"
    if any(x in h for x in ("bezug", "vom netz", "from grid", "import", "purchase", "zukauf")):
        return "grid_import"
    if "entlad" in h or "discharg" in h:
        return "battery_discharge"
    if ("batt" in h or "speicher" in h) and ("lad" in h or "charg" in h):
        return "battery_charge"
    if any(x in h for x in ("erzeug", "produktion", "production", "generat", "pv", "photovolt", "wechselrichter")):
        return "pv"
    if "verbrauch" in h or "consumption" in h or "load" in h or "last" == h:
        return "home"
    return None


def guess_unit(header: str, values: list[float]) -> str:
    h = str(header or "")
    m = re.search(r"[\[(]\s*(kwh|wh|kw|w)\s*[\])]", h, re.I) or re.search(r"\b(kWh|Wh|kW|W)\b", h)
    if m:
        u = m.group(1).lower()
        return {"kwh": "kWh", "wh": "Wh", "kw": "kW", "w": "W"}[u]
    return "kWh" if values and max(values) < 200 else "Wh"


# ---------------------------------------------------------------------------------------------- Tabelle erkennen
_UNIT_VALUES = {"kwh": "kWh", "wh": "Wh", "kw": "kW", "w": "W"}


def _end_column(names: list[str], raw: list[tuple], tcol: int) -> int | None:
    """Spalte „Bis“/„Ende“: Datum, das in fast jeder Zeile nach der Zeitspalte liegt."""
    sample = raw[:500]
    for i in range(len(names)):
        if i == tcol:
            continue
        ok = 0
        for t, r in sample:
            e = parse_time(r[i]) if len(r) > i else None
            ok += bool(e and e > t and (e - t) <= timedelta(days=31))
        if sample and ok >= 0.9 * len(sample):
            return i
    return None


def _unit_column(names: list[str], raw: list[tuple]) -> int | None:
    for i in range(len(names)):
        vals = {str(r[i]).strip().lower() for _, r in raw[:500] if len(r) > i and r[i] not in (None, "")}
        if vals and vals <= set(_UNIT_VALUES):
            return i
    return None


def _group_column(names: list[str], raw: list[tuple], skip: set[int]) -> int | None:
    """Langformat (z. B. Netzbetreiber: Zählpunkt; Von; Bis; Wert; Einheit): Textspalte mit wenigen Werten."""
    sample = raw[:5000]
    for i in range(len(names)):
        if i in skip:
            continue
        vals = [r[i] for _, r in sample if len(r) > i and r[i] not in (None, "")]
        if len(vals) < 0.9 * len(sample) or any(parse_num(v) is not None or parse_time(v) for v in vals[:50]):
            continue
        distinct = {str(v).strip() for _, r in raw if len(r) > i and (v := r[i]) not in (None, "")}
        if 1 <= len(distinct) <= 8:
            return i
    return None


def analyse(rows: list[list]) -> dict:
    """Kopfzeile, Zeitspalte, Datenzeilen und Spaltenvorschläge finden."""
    rows = [r for r in rows if r and any(c not in (None, "") for c in r)]
    if not rows:
        raise ValueError("Keine Daten in der Datei")
    # Zeitspalte und erste Datenzeile: Spalte, in der die meisten Zeilen ein Datum enthalten
    best = None
    for col in range(min(4, max(len(r) for r in rows))):
        hits = [i for i, r in enumerate(rows[:400]) if len(r) > col and parse_time(r[col])]
        if len(hits) >= 2 and (best is None or len(hits) > len(best[1])):
            best = (col, hits)
    if best is None:
        raise ValueError("Keine Spalte mit Datum/Uhrzeit gefunden")
    tcol, hits = best
    first = hits[0]
    head = rows[first - 1] if first >= 1 else []
    head2 = rows[first - 2] if first >= 2 else []
    # zweizeilige Kopfzeilen (Name / Einheit) zusammenführen
    names = []
    for i in range(max(len(head), len(head2), len(rows[first]))):
        a = head2[i] if i < len(head2) and head2[i] not in (None, "") else ""
        b = head[i] if i < len(head) and head[i] not in (None, "") else ""
        names.append(" ".join(str(x) for x in (a, b) if x).strip() or f"Spalte {i + 1}")
    raw = []
    for r in rows[first:]:
        t = parse_time(r[tcol]) if len(r) > tcol else None
        if t is not None:
            raw.append((t, r))
    if not raw:
        raise ValueError("Keine Datenzeilen gefunden")
    ecol = _end_column(names, raw, tcol)
    ucol = _unit_column(names, raw)
    gcol = _group_column(names, raw, {c for c in (tcol, ecol, ucol) if c is not None})

    # Zeilen mit Ende; doppelte Ortszeit (Umstellung auf Winterzeit) → zweites Auftreten fold=1
    seen: set = set()
    recs = []
    for t, r in raw:
        g = str(r[gcol]).strip() if gcol is not None and len(r) > gcol else ""
        if (g, t) in seen:
            t = t.replace(fold=1)
        seen.add((g, t))
        e = parse_time(r[ecol]) if ecol is not None and len(r) > ecol else None
        if e is not None and t.fold:
            e = e.replace(fold=1) if (e - t) < timedelta(hours=2) else e
        recs.append((t, r, e, g))

    units: dict[int, str] = {}
    if gcol is not None:
        # Langformat → je Gruppe (Zählpunkt) eine Spalte
        valcols = [i for i in range(len(names)) if i not in (tcol, ecol, ucol, gcol)
                   and sum(parse_num(r[i]) is not None for _, r, _, _ in recs[:500] if len(r) > i) >= 0.5 * min(500, len(recs))]
        if len(valcols) != 1:
            gcol = None
        else:
            vc = valcols[0]
            groups = list(dict.fromkeys(g for *_, g in recs))
            gname = names[gcol]
            new_names = [names[tcol], names[ecol] if ecol is not None else "Ende"] + [f"{names[vc]} – {gname} {g}" for g in groups]
            table: dict = {}
            unit_count: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
            for t, r, e, g in recs:
                row = table.setdefault((t, t.fold, e), [t, e] + [None] * len(groups))
                j = groups.index(g)
                row[2 + j] = r[vc] if len(r) > vc else None
                if ucol is not None and len(r) > ucol and r[ucol]:
                    unit_count[2 + j][_UNIT_VALUES.get(str(r[ucol]).strip().lower(), "")] += 1
            for j, cnt in unit_count.items():
                u = max(cnt, key=cnt.get)
                if u:
                    units[j] = u
            names = new_names
            recs = [(row[0], row, row[1], "") for row in table.values()]
            tcol, ecol, ucol = 0, 1, None
    if gcol is None and ucol is not None:
        u = _UNIT_VALUES.get(str(raw[0][1][ucol]).strip().lower())
        if u:
            units = {i: u for i in range(len(names))}

    recs.sort(key=lambda x: (x[0].replace(tzinfo=None), x[0].fold))
    data = [(t, r, e) for t, r, e, _ in recs]
    if ecol is not None:
        durs = [(e - t).total_seconds() for t, _, e in data if e]
        interval = statistics.median(durs) if durs else 3600.0
    else:
        deltas = [(b[0] - a[0]).total_seconds() for a, b in zip(data, data[1:]) if b[0] > a[0]]
        interval = statistics.median(deltas) if deltas else 3600.0
    monthly = interval >= 27 * 86400
    intervals = sorted({int((e - t).total_seconds()) for t, _, e in data if e}) if ecol is not None else [int(interval)]
    cols = []
    long_format = gcol is not None
    for i, name in enumerate(names):
        if i in (tcol, ecol, ucol):
            continue
        vals = [v for v in (parse_num(r[i]) if len(r) > i else None for _, r, _ in data) if v is not None]
        if len(vals) < max(1, len(data) // 20) or (not long_format and len(vals) < len(data[:2000]) // 4):
            continue
        cols.append({"index": i, "name": name, "key": guess_key(name), "unit": units.get(i) or guess_unit(name, vals[:2000]),
                     "sample": vals[:3], "sum": round(sum(vals), 3)})
    if not cols:
        raise ValueError("Keine Spalten mit Zahlen gefunden")
    # Speicher sparen: bis zum Import nur noch die Zahlenspalten als float behalten
    keep = {c["index"] for c in cols}
    for _t, r, _e in data:
        for j in range(len(r)):
            r[j] = parse_num(r[j]) if j in keep else None
    if long_format and not any(c["key"] for c in cols):
        cols[0]["key"] = "grid_import"         # Netzbetreiber-Export: erster Zählpunkt meist der Bezug
    end = data[-1][2] or data[-1][0] + timedelta(seconds=interval)
    return {"time_col": tcol, "time_name": names[tcol] if tcol < len(names) else "Zeit", "rows": len(data),
            "interval_s": int(interval), "intervals": [x for x in intervals if x > 0][:6], "monthly": monthly,
            "has_end": ecol is not None, "long_format": long_format,
            "start": data[0][0].replace(fold=0).isoformat(), "end": data[-1][0].replace(fold=0).isoformat(),
            "end_excl": end.replace(fold=0).isoformat(), "columns": cols, "_data": data}


# ---------------------------------------------------------------------------------------------- Umrechnen
def _span(t: datetime, interval: float, monthly: bool) -> tuple[datetime, datetime]:
    if monthly:
        m = t.replace(day=1, hour=0, minute=0, second=0)
        return m, (m.replace(day=28) + timedelta(days=4)).replace(day=1)
    return t, t + timedelta(seconds=interval)


def _seconds(a: datetime, b: datetime, tz: ZoneInfo | None = None) -> float:
    if tz is None:
        return (b - a).total_seconds()
    return b.replace(tzinfo=tz).timestamp() - a.replace(tzinfo=tz).timestamp()


def _hours(a: datetime, b: datetime) -> list[datetime]:
    h = a.replace(minute=0, second=0, microsecond=0)
    out = []
    while h < b:
        out.append(h)
        h += timedelta(hours=1)
    return out


def _pv_weight(h: datetime) -> float:
    x = (h.hour + 0.5 - 6) / 14                   # Tageslicht 6–20 Uhr
    return math.sin(math.pi * x) if 0 < x < 1 else 0.0


def to_records(info: dict, mapping: dict[int, dict], end_stamp: bool = False) -> list[dict]:
    """Datenzeilen → [{t: datetime (Intervallbeginn), sec: Intervall, key: Wh}]"""
    interval, monthly = info["interval_s"], info["monthly"]
    out = []
    for t, r, e in info["_data"]:
        if e is not None:                          # Zeile mit „Von/Bis“: eigene Dauer
            a, b = t, e
        else:
            if end_stamp and not monthly:
                t = t - timedelta(seconds=interval)
            a, b = _span(t, interval, monthly)
        rec = {"t": a, "end": b}
        for i, m in mapping.items():
            v = parse_num(r[i]) if len(r) > i else None
            if v is None or not m.get("key"):
                continue
            u = m.get("unit", "Wh")
            sec = _seconds(a, b)
            wh = v * (1000 if u in ("kWh", "kW") else 1) * (sec / 3600 if u in ("W", "kW") else 1)
            rec[m["key"]] = rec.get(m["key"], 0.0) + max(0.0, wh)
        if "home" not in rec and "pv" in rec and ("grid_import" in rec or "grid_export" in rec):
            rec["home"] = max(0.0, rec["pv"] + rec.get("grid_import", 0) - rec.get("grid_export", 0)
                              + rec.get("battery_discharge", 0) - rec.get("battery_charge", 0))
            rec["_derived"] = True
        out.append(rec)
    return out


def hourly(records: list[dict], tz: ZoneInfo) -> dict[str, dict[int, float]]:
    """Wh je Schlüssel und Stunde (UTC-Zeitstempel des Stundenbeginns); längere Intervalle werden verteilt."""
    out: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for rec in records:
        a, b = rec["t"], rec["end"]
        hrs = _hours(a, b)
        for k, wh in rec.items():
            if k in ("t", "end", "_derived"):
                continue
            if len(hrs) <= 1:
                weights = [1.0]
            elif k in ("pv", "grid_export"):                 # Einspeisung nur, wenn die Sonne scheint
                weights = [_pv_weight(h) for h in hrs]
                if not sum(weights):
                    weights = [1.0] * len(hrs)
            else:
                weights = [1.0] * len(hrs)
            tot = sum(weights)
            for h, w in zip(hrs, weights):
                ts = int(h.replace(tzinfo=tz).timestamp()) // 3600 * 3600
                out[k][ts] += wh * w / tot
    # Verbrauch aus der Bilanz, wenn die Datei keinen enthält
    if "home" not in out and "pv" in out and ("grid_import" in out or "grid_export" in out):
        for ts in set(out["pv"]) | set(out.get("grid_import", {})):
            v = (out["pv"].get(ts, 0) + out.get("grid_import", {}).get(ts, 0) - out.get("grid_export", {}).get(ts, 0)
                 + out.get("battery_discharge", {}).get(ts, 0) - out.get("battery_charge", {}).get(ts, 0))
            out["home"][ts] = max(0.0, v)
    return out


def fine_series(records: list[dict], tz: ZoneInfo) -> dict[str, dict[int, float]]:
    """Bei Intervallen bis 15 min: Leistung (W) je 5-Minuten-Slot und Viertelstunden-Bezug/-Verbrauch (kW)."""
    from .gridfees import Q15_HOME, Q15_IMPORT
    series: dict[str, dict[int, float]] = defaultdict(dict)
    q: dict[str, dict[int, list]] = {"imp": defaultdict(lambda: [0.0, 0.0]), "home": defaultdict(lambda: [0.0, 0.0])}
    for rec in records:
        sec = (rec["end"] - rec["t"]).total_seconds()
        if sec > 900 or sec <= 0:
            continue
        ts0 = int(rec["t"].replace(tzinfo=tz).timestamp())
        p = {k: v * 3600 / sec for k, v in rec.items() if k not in ("t", "end", "_derived")}
        home = p.get("home")
        if home is None and "pv" in p and ("grid_import" in p or "grid_export" in p):
            home = max(0.0, p["pv"] + p.get("grid_import", 0) - p.get("grid_export", 0)
                       + p.get("battery_discharge", 0) - p.get("battery_charge", 0))
        vals = {"site:pv": p.get("pv"), "site:home": home}
        if "grid_import" in p and "grid_export" in p:      # nur Bezug ohne Einspeisung ergibt keine Netzleistung
            vals["site:grid"] = p["grid_import"] - p["grid_export"]
        if "battery_charge" in p or "battery_discharge" in p:
            vals["site:battery"] = p.get("battery_charge", 0) - p.get("battery_discharge", 0)
        for slot in range(ts0 // 300 * 300, ts0 + int(sec), 300):
            for k, v in vals.items():
                if v is not None:
                    series[k][slot] = round(v, 1)
        qs = ts0 // 900 * 900
        if "grid_import" in p:
            q["imp"][qs][0] += rec["grid_import"]
            q["imp"][qs][1] += sec
        if home is not None:
            q["home"][qs][0] += home * sec / 3600
            q["home"][qs][1] += sec
    for name, key in (("imp", Q15_IMPORT), ("home", Q15_HOME)):
        for qs, (wh, sec) in q[name].items():
            if sec >= 450:                            # ausreichend abgedeckte Viertelstunde
                series[key][qs] = round(wh / (sec / 3600) / 1000, 4)
    return series


# ---------------------------------------------------------------------------------------------- Datenbank
def ensure_schema(db) -> None:
    for stmt in SCHEMA.strip().split(";"):
        if stmt.strip():
            db.execute(stmt)


def apply(db, info: dict, mapping: dict[int, dict], tz_name: str, name: str, replace: bool = False,
          end_stamp: bool = False, now: float | None = None) -> dict:
    """Import schreiben; Stunden mit eigenen EMS-Werten bleiben unverändert (außer replace)."""
    ensure_schema(db)
    tz = ZoneInfo(tz_name)
    now = time.time() if now is None else now
    limit = int(now // 3600 * 3600) - 3600                 # laufende Stunde gehört dem EMS
    records = to_records(info, mapping, end_stamp)
    hours = hourly(records, tz)
    fine = fine_series(records, tz)
    if not hours:
        raise ValueError("Keine Spalte zugeordnet")
    cur = db.execute("INSERT INTO imports(ts, name, info) VALUES(?,?,?)", (now, name, "{}"))
    iid = cur.lastrowid
    stats = {"energy": 0, "skipped": 0, "series": 0, "keys": {}}
    log = []
    for k, vals in hours.items():
        key = f"site:{k}"
        lo, hi = min(vals), max(vals)
        have = {r["bucket"]: r["wh"] for r in db.query(
            "SELECT bucket, wh FROM energy WHERE key=? AND bucket>=? AND bucket<=?", (key, lo, hi))}
        rows, kwh = [], 0.0
        for ts, wh in vals.items():
            if ts > limit:
                continue
            if ts in have and not replace:
                stats["skipped"] += 1
                continue
            rows.append((key, ts, round(wh, 3)))
            log.append((iid, "energy", key, ts, have.get(ts)))
            kwh += wh / 1000
        if rows:
            db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?) "
                           "ON CONFLICT(key,bucket) DO UPDATE SET wh=excluded.wh", rows)
        stats["energy"] += len(rows)
        stats["keys"][k] = round(kwh, 1)
    for key, vals in fine.items():
        if not vals:
            continue
        lo, hi = min(vals), max(vals)
        have = {r["ts"] for r in db.query("SELECT ts FROM series WHERE key=? AND ts>=? AND ts<=?", (key, lo, hi))}
        rows = [(key, ts, v, v, v) for ts, v in vals.items() if ts not in have and ts < limit]
        if rows:
            db.executemany("INSERT OR IGNORE INTO series(key,ts,avg,min,max) VALUES(?,?,?,?,?)", rows)
            log += [(iid, "series", key, r[1], None) for r in rows]
        stats["series"] += len(rows)
    db.executemany("INSERT INTO import_rows(import_id, tbl, key, ts, old) VALUES(?,?,?,?,?)", log)
    meta = {"start": info["start"], "end": info["end"], "interval_s": info["interval_s"], "replace": replace, **stats}
    db.execute("UPDATE imports SET info=? WHERE id=?", (json.dumps(meta), iid))
    return {"id": iid, **meta}


def list_imports(db) -> list[dict]:
    ensure_schema(db)
    return [{"id": r["id"], "ts": r["ts"], "name": r["name"], **json.loads(r["info"] or "{}")}
            for r in db.query("SELECT id, ts, name, info FROM imports ORDER BY id DESC")]


def undo(db, iid: int) -> int:
    """Import rückgängig: eingefügte Werte löschen, überschriebene wiederherstellen."""
    ensure_schema(db)
    rows = db.query("SELECT tbl, key, ts, old FROM import_rows WHERE import_id=?", (iid,))
    if not rows and not db.one("SELECT 1 FROM imports WHERE id=?", (iid,)):
        raise KeyError(iid)
    db.executemany("DELETE FROM energy WHERE key=? AND bucket=?",
                   [(r["key"], r["ts"]) for r in rows if r["tbl"] == "energy" and r["old"] is None])
    db.executemany("UPDATE energy SET wh=? WHERE key=? AND bucket=?",
                   [(r["old"], r["key"], r["ts"]) for r in rows if r["tbl"] == "energy" and r["old"] is not None])
    db.executemany("DELETE FROM series WHERE key=? AND ts=?", [(r["key"], r["ts"]) for r in rows if r["tbl"] == "series"])
    db.execute("DELETE FROM import_rows WHERE import_id=?", (iid,))
    db.execute("DELETE FROM imports WHERE id=?", (iid,))
    return len(rows)


def public(info: dict) -> dict:
    return {k: v for k, v in info.items() if not k.startswith("_")}
