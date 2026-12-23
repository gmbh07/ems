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
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

MAX_BYTES = 200 * 1024 * 1024
KEYS = {"grid_import": "Netzbezug", "grid_export": "Einspeisung", "pv": "PV-Erzeugung", "home": "Verbrauch",
        "battery_charge": "Speicher laden", "battery_discharge": "Speicher entladen"}
UNITS = ("Wh", "kWh", "W", "kW")
COUNTER_UNITS = {"kWh-Stand": 1000.0, "Wh-Stand": 1.0}     # Zählerstand, nur für den Verbrauch einzelner Geräte
DEVICE_KEY = re.compile(r"dev:[^:]+:(in|import)")          # Verbrauch eines Geräts (Zähler: import)
# Preisspalten (z. B. aus Rechnungen): werden nicht als Energie geschrieben, sondern als Tarife je Zeitraum
PRICE_KEYS = {"price_import": "Bezugspreis (Tarif)", "price_export": "Einspeisevergütung (Tarif)"}
PRICE_UNITS = ("ct/kWh", "€/kWh")
SCHEMA = """
CREATE TABLE IF NOT EXISTS imports(id INTEGER PRIMARY KEY, ts REAL, name TEXT, info TEXT);
CREATE TABLE IF NOT EXISTS import_rows(import_id INTEGER NOT NULL, tbl TEXT NOT NULL, key TEXT NOT NULL,
    ts INTEGER NOT NULL, old REAL);
CREATE INDEX IF NOT EXISTS import_rows_id ON import_rows(import_id);
CREATE INDEX IF NOT EXISTS import_rows_key ON import_rows(tbl, key, ts);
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
    # Preis je kWh (z. B. „Bezugspreis [ct/kWh]“); Geldbeträge wie „Einspeisevergütung [€]“ sind keine Preise
    per_kwh = re.search(r"(ct|cent|€|eur)\s*/\s*kwh", h)
    named = re.search(r"preis|tarif|verguetung", h) and not re.search(
        r"[\[(]\s*(€|eur|euro)\s*[\])]|ertrag|einsparung|kosten|betrag|summe", h)
    if per_kwh or named:
        return "price_export" if re.search(r"einspeis|verguetung|export|feed", h) else "price_import"
    m = re.search(r"1-1:([12])\.9\.0", h)                 # OBIS-Kennzahl: 1.9.0 Bezug, 2.9.0 Einspeisung
    if m:
        return "grid_import" if m.group(1) == "1" else "grid_export"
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


def price_unit(header: str, values: list[float]) -> str:
    h = _norm(header)
    if re.search(r"(€|eur)\s*/\s*kwh", h):
        return "€/kWh"
    if re.search(r"(ct|cent)\s*/\s*kwh", h):
        return "ct/kWh"
    return "€/kWh" if values and max(abs(v) for v in values) < 1 else "ct/kWh"


# ---------------------------------------------------------------------------------------------- Tabelle erkennen
_UNIT_VALUES = {"kwh": "kWh", "wh": "Wh", "kw": "kW", "w": "W"}


_CET = ZoneInfo("Europe/Vienna")
_TZ_VALUES = {"mez": 0, "cet": 0, "winterzeit": 0, "mesz": 1, "cest": 1, "sommerzeit": 1}
# Status je Wert: gemessen vor geschätzt vor ungültig (bei doppelten Zeilen gilt der bessere)
_STATUS = {"gemessen": 0, "measured": 0, "real": 0, "ok": 0, "gueltig": 0, "valid": 0, "abgerechnet": 0,
           "estimiert": 1, "geschaetzt": 1, "estimated": 1, "ersatzwert": 1, "vorlaeufig": 1, "berechnet": 1,
           "fehlt": 2, "ungueltig": 2, "invalid": 2, "missing": 2}


def _time_rank(name) -> int:
    """Eignung als Zeitspalte nach dem Namen: Beginn > neutral > Ende > Export-/Erstelldatum."""
    n = _norm(name)
    if re.search(r"export|erstellt|created|abgerufen|download|abfrage", n):
        return -2
    if re.search(r"(^|[^a-z])(bis|ende|end|to)([^a-z]|$)|endzeit|enddatum|zeitende", n):
        return -1
    if re.search(r"(^|[^a-z])(von|beginn|start|from|ab)([^a-z]|$)|zeitstempel|timestamp|datum|zeit|time|date", n):
        return 1
    return 0


def _end_column(names: list[str], raw: list[tuple], tcol: int) -> int | None:
    """Spalte „Bis“/„Ende“: Datum, das in fast jeder Zeile nach der Zeitspalte liegt. Längere Zeiträume als ein
    Monat (z. B. Abrechnungs- oder Tarifzeiträume) nur bei einer Spalte namens „Bis“/„Ende“ mit wechselnden Werten."""
    sample = raw[:500]
    order = sorted((i for i in range(len(names)) if i != tcol and _time_rank(names[i]) > -2),
                   key=lambda i: (_time_rank(names[i]) != -1, abs(i - tcol)))
    for i in order:
        named = _time_rank(names[i]) == -1
        ok, long, seen = 0, False, set()
        for t, r in sample:
            e = parse_time(r[i]) if len(r) > i else None
            seen.add(e)
            if e and e > t and (e - t) <= timedelta(days=31):
                ok += 1
            elif e and e > t and named and (e - t) <= timedelta(days=400):
                ok, long = ok + 1, True
        if sample and ok >= 0.9 * len(sample) and (not long or len(seen) > 0.5 * len(sample)):
            return i
    return None


def _unit_column(names: list[str], raw: list[tuple]) -> int | None:
    for i in range(len(names)):
        vals = {str(r[i]).strip().lower() for _, r in raw[:500] if len(r) > i and r[i] not in (None, "")}
        if vals and vals <= set(_UNIT_VALUES):
            return i
    return None


def _tz_columns(names: list[str], raw: list[tuple]) -> list[int]:
    """Spalten mit MEZ/MESZ (Winter-/Sommerzeit) – machen die doppelte Stunde im Herbst eindeutig."""
    out = []
    for i in range(len(names)):
        vals = {_norm(r[i]) for _, r in raw[:2000] if len(r) > i and r[i] not in (None, "")}
        if vals and vals <= set(_TZ_VALUES):
            out.append(i)
    return out


def _status_column(names: list[str], raw: list[tuple], skip: set) -> int | None:
    for i in range(len(names)):
        if i in skip:
            continue
        vals = {_norm(r[i]) for _, r in raw[:5000] if len(r) > i and r[i] not in (None, "")}
        if vals and (vals <= set(_STATUS) or (re.search(r"status|qualitaet|quality", _norm(names[i]))
                                              and len(vals) <= 10 and vals & set(_STATUS))):
            return i
    return None


def _from_offset(t: datetime, summer: int) -> datetime:
    """Ortszeit mit Angabe MEZ/MESZ → Ortszeit Europe/Vienna mit eindeutigem fold."""
    aware = t.replace(tzinfo=timezone(timedelta(hours=2 if summer else 1)))
    return aware.astimezone(_CET).replace(tzinfo=None)


def _ambiguous(t: datetime) -> bool:
    """Doppelte Ortszeit (Herbst, 02:00–03:00)?"""
    return t.replace(tzinfo=_CET, fold=0).utcoffset() > t.replace(tzinfo=_CET, fold=1).utcoffset()


def _group_columns(names: list[str], raw: list[tuple], skip: set[int]) -> list[int]:
    """Langformat (z. B. Netzbetreiber: Zählpunkt; Von; Bis; Wert; Einheit): Textspalten, deren Werte die
    Messreihe bestimmen (Zählpunkt, OBIS-Kennzahl, Beschreibung, Gemeinschaft …)."""
    sample = raw[::max(1, len(raw) // 5000)]       # über die ganze Datei verteilt (Reihen stehen oft in Blöcken)
    cand = []
    for i in range(len(names)):
        if i in skip or re.search(r"intervall|interval|aufloesung|resolution|zeitzone|time ?zone|status",
                                  _norm(names[i])):
            continue
        vals = [r[i] for _, r in sample if len(r) > i and r[i] not in (None, "")]
        if not vals or any(parse_num(v) is not None or parse_time(v) for v in vals[::max(1, len(vals) // 50)]):
            continue
        distinct = {str(v).strip() if (v := (r[i] if len(r) > i else None)) is not None else "" for _, r in raw}
        cand.append((i, len(distinct), len(vals) >= 0.9 * len(sample)))
    varying = [i for i, n, _ in cand if 2 <= n <= 50]
    if varying:
        return varying
    single = [i for i, n, full in cand if n == 1 and full]
    named = [i for i in single if re.search(r"zaehlpunkt|messpunkt|obis|kennzahl|beschreibung|richtung",
                                            _norm(names[i]))]
    return named or single[:1]                     # beschreibende Spalten bleiben in der Bezeichnung


_OBIS = re.compile(r"1-1:([12])\.9\.0\s*([PG])\.0*(\d+)")


def _eda_direction(label: str, obis: str) -> str:
    """Richtung einer Messreihe: der Bezug aus der Gemeinschaft („Eigendeckung“) trägt beim Netzbetreiber die
    Kennzahl 1-1:2.9.0 G.03, gehört aber zum Bezugszählpunkt – die Beschreibung entscheidet, sonst die OBIS-Kennzahl."""
    t = _norm(label)
    imp = re.search(r"bezug|verbrauch|eigendeckung|lieferung", t)
    exp = re.search(r"einspeis|erzeugung|uberschuss|überschuss", t)
    if imp and not exp:
        return "1"
    if exp and not imp:
        return "2"
    return obis


def _eda_groups(labels: list[str]) -> dict[str, dict[str, list[int]]]:
    """Messreihen nach OBIS-Kennzahl (österreichische Smart-Meter-Daten): je Richtung (1 Bezug, 2 Einspeisung)
    G.01 = gesamt lt. Messung, P.01 = Netz bzw. Lieferant, G.02 ff. = Anteile von Energiegemeinschaften."""
    out: dict[str, dict[str, list[int]]] = {}
    for j, label in enumerate(labels):
        m = _OBIS.search(label)
        if not m:
            continue
        d, kind, num = _eda_direction(label, m.group(1)), m.group(2), int(m.group(3))
        g = out.setdefault(d, {"total": [], "net": [], "shares": [], "all": []})
        g["all"].append(j)
        if kind == "G" and num == 1:
            g["total"].append(j)
        elif kind == "P" and num == 1:
            g["net"].append(j)
        elif kind == "G":
            g["shares"].append(j)
    return out


def _eda_totals(labels: list[str], rows: list[list]) -> dict[str, tuple[str, int, bool]]:
    """Gesamtwert je Richtung als zusätzliche Spalte: „gesamt lt. Messung“, wo vorhanden, sonst Netz + Anteile
    der Gemeinschaften (vor dem Beitritt zu einer Gemeinschaft ist „Netz“ schon alles). Die Ergänzung wird nur
    verwendet, wenn gesamt = Netz + Anteile in den Zeiten mit allen Reihen tatsächlich aufgeht."""
    out: dict[str, tuple[str, int, bool]] = {}
    width = 2 + len(labels)
    for d, g in sorted(_eda_groups(labels).items()):
        if len(g["total"]) != 1 or len(g["net"]) > 1 or not (g["net"] or g["shares"]):
            continue
        tj, nj, sj = 2 + g["total"][0], (2 + g["net"][0]) if g["net"] else None, [2 + j for j in g["shares"]]

        def num(row, i):
            v = row[i]
            return None if v is None else parse_num(v)

        diff = base = 0.0
        n = 0
        if nj is not None:
            for row in rows:
                tv, nv = num(row, tj), num(row, nj)
                if tv is None or nv is None:
                    continue
                diff += abs(tv - nv - sum(num(row, i) or 0.0 for i in sj))
                base += abs(tv)
                n += 1
        verified = n > 0 and diff <= 0.01 * base + 0.0005 * n
        idx = width + len(out)
        for row in rows:
            tv = num(row, tj)
            if tv is None and nj is not None and (nv := num(row, nj)) is not None:
                shares = [x for i in sj if (x := num(row, i)) is not None]
                tv = nv + sum(shares) if verified else (nv if not shares else None)
            while len(row) < idx:
                row.append(None)
            row.append(tv)
        what = "Bezug" if d == "1" else "Einspeisung"
        out[d] = (f"{what} gesamt (lt. Messung, davor {'Netz + Gemeinschaft' if verified else 'Netz'})", idx, verified)
    return out


_DATE_ONLY = re.compile(r"\d{1,2}\.\d{1,2}\.\d{2,4}|\d{4}-\d{2}-\d{2}")
_TIME_ONLY = re.compile(r"\d{1,2}:\d{2}(:\d{2})?")


def _join_date_time(rows: list[list]) -> None:
    """Getrennte Spalten „Datum“ und „Zeit“ (z. B. Statistik aus der Loxone-App) zu einer Zeitspalte verbinden."""
    def hit(r, i):
        return (len(r) > i + 1 and isinstance(r[i], str) and isinstance(r[i + 1], str)
                and _DATE_ONLY.fullmatch(r[i].strip()) and _TIME_ONLY.fullmatch(r[i + 1].strip()))
    head = rows[:400]
    for i in range(min(8, max(len(r) for r in head) - 1)):
        if sum(1 for r in head if hit(r, i)) >= max(2, len(head) // 2):
            for r in rows:
                if hit(r, i):
                    r[i], r[i + 1] = f"{r[i].strip()} {r[i + 1].strip()}", None
            return


def analyse(rows: list[list]) -> dict:
    """Kopfzeile, Zeitspalte, Datenzeilen und Spaltenvorschläge finden."""
    rows = [r for r in rows if r and any(c not in (None, "") for c in r)]
    if not rows:
        raise ValueError("Keine Daten in der Datei")
    _join_date_time(rows)
    # Zeitspalte und erste Datenzeile: Spalte, in der die meisten Zeilen ein Datum enthalten. Gibt es mehrere
    # (z. B. Export-Datum, Von, Bis), entscheidet der Spaltenname.
    width = max(len(r) for r in rows[:400])
    cands = []
    for col in range(min(16, width)):
        hits = [i for i, r in enumerate(rows[:400]) if len(r) > col and parse_time(r[col])]
        if len(hits) >= 2:
            hrow = rows[hits[0] - 1] if hits[0] >= 1 else []
            cands.append((col, hits, _time_rank(hrow[col] if len(hrow) > col else "")))
    if not cands:
        raise ValueError("Keine Spalte mit Datum/Uhrzeit gefunden")
    most = max(len(h) for _, h, _ in cands)
    tcol, hits, _ = max((c for c in cands if len(c[1]) >= 0.8 * most), key=lambda c: (c[2], len(c[1]), -c[0]))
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
    tzcols = _tz_columns(names, raw)
    tz_t = next((c for c in tzcols if c > tcol and (ecol is None or ecol < tcol or c < ecol)), None)
    if tz_t is None and ecol is None and tzcols:
        tz_t = tzcols[0]
    tz_e = next((c for c in tzcols if ecol is not None and c > ecol and c != tz_t), None)
    scol = _status_column(names, raw, {tcol, ecol, ucol, *tzcols})
    skip = {c for c in (tcol, ecol, ucol, scol, *tzcols) if c is not None}
    gcols = _group_columns(names, raw, skip)

    def gkey(r) -> tuple:
        return tuple(str(r[c]).strip() if len(r) > c and r[c] is not None else "" for c in gcols)

    def status_rank(r) -> int:
        return _STATUS.get(_norm(r[scol]), 1) if scol is not None and len(r) > scol and r[scol] else 0

    # Zeilen mit Ende; doppelte Ortszeit (Umstellung auf Winterzeit): mit Zeitzonen-Spalte (MEZ/MESZ) eindeutig,
    # sonst zweites Auftreten = Winterzeit (fold=1)
    seen: set = set()
    recs = []
    for t, r in raw:
        g = gkey(r)
        e = parse_time(r[ecol]) if ecol is not None and len(r) > ecol else None
        if tz_t is not None:
            if (v := _TZ_VALUES.get(_norm(r[tz_t]) if len(r) > tz_t else "")) is not None:
                t = _from_offset(t, v)
            if e is not None and tz_e is not None and \
                    (v := _TZ_VALUES.get(_norm(r[tz_e]) if len(r) > tz_e else "")) is not None:
                e = _from_offset(e, v)
        else:
            k = (g, t, r[scol] if scol is not None and len(r) > scol else None)
            if k in seen and _ambiguous(t):
                t = t.replace(fold=1)
            seen.add(k)
            if e is not None and t.fold:
                e = e.replace(fold=1) if (e - t) < timedelta(hours=2) else e
        recs.append((t, r, e, g))

    units: dict[int, str] = {}
    derived: set[int] = set()
    suppressed: set[int] = set()
    shares: dict[int, dict] = {}
    gcol = gcols[0] if gcols else None
    if gcols:
        # Langformat → je Messreihe (Zählpunkt, OBIS-Kennzahl, Gemeinschaft …) eine Spalte
        valcols = [i for i in range(len(names)) if i not in skip and i not in gcols
                   and sum(parse_num(r[i]) is not None for _, r, _, _ in recs[:500] if len(r) > i) >= 0.5 * min(500, len(recs))]
        if len(valcols) > 1:
            named = [i for i in valcols if re.search(r"wert|value|menge|energie|energy|kwh|amount", _norm(names[i]))]
            valcols = named if len(named) == 1 else \
                [i for i in valcols if len({parse_num(r[i]) for _, r, _, _ in recs[:2000] if len(r) > i}) > 1]
        if len(valcols) != 1:
            gcols, gcol = [], None
        else:
            vc = valcols[0]
            groups = list(dict.fromkeys(g for *_, g in recs))
            gindex = {g: j for j, g in enumerate(groups)}
            if len(gcols) == 1:
                labels = [f"{names[vc]} – {names[gcols[0]]} {g[0]}" for g in groups]
            else:                                   # Beschreibung zuerst, dann die übrigen Kennspalten
                order = sorted(range(len(gcols)), key=lambda k: not re.search(
                    r"beschreibung|bezeichnung|description|text|name", _norm(names[gcols[k]])))
                labels = [" · ".join(g[k] for k in order if g[k]) or "Wert" for g in groups]
            new_names = [names[tcol], names[ecol] if ecol is not None else "Ende"] + labels
            table: dict = {}
            ranks: dict = {}
            unit_count: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
            for t, r, e, g in recs:
                key = (t, t.fold, e)
                row = table.setdefault(key, [t, e] + [None] * len(groups))
                j = gindex[g]
                rk = status_rank(r)
                if ranks.get((key, j), 99) < rk:     # gemessen schlägt geschätzt (doppelte Zeile)
                    continue
                ranks[(key, j)] = rk
                row[2 + j] = r[vc] if len(r) > vc else None
                if ucol is not None and len(r) > ucol and r[ucol]:
                    unit_count[2 + j][_UNIT_VALUES.get(str(r[ucol]).strip().lower(), "")] += 1
            del ranks
            for j, cnt in unit_count.items():
                u = max(cnt, key=cnt.get)
                if u:
                    units[j] = u
            ccol = next((k for k, c in enumerate(gcols) if re.search(r"eeg|gemeinschaft|community|teilnahme",
                                                                      _norm(names[c]))), None)
            names = new_names
            recs = [(row[0], row, row[1], "") for row in table.values()]
            tcol, ecol, ucol = 0, 1, None
            # Smart-Meter-Daten mit Energiegemeinschaft: Gesamtwert je Richtung ergänzen
            eda = _eda_groups(labels)
            for d, (label, idx, verified) in _eda_totals(labels, [row for _, row, _, _ in recs]).items():
                names.append(label)
                derived.add(idx)
                suppressed.update(eda[d]["all"])
                units[idx] = next((units[2 + j] for j in eda[d]["all"] if 2 + j in units), "kWh")
                if not verified:
                    continue
                for j in eda[d]["shares"]:              # Anteil je Gemeinschaft → Monatswerte der Gemeinschaft
                    cid = groups[j][ccol] if ccol is not None else ""
                    if not cid:
                        cid = next((v for v in groups[j] if re.search(r"RC\d|^AT\w{20,}$", v)), labels[j])
                    shares[2 + j] = {"community_id": cid, "direction": "export" if d == "2" else "import"}
    if gcol is None and ucol is not None:
        u = _UNIT_VALUES.get(str(raw[0][1][ucol]).strip().lower())
        if u:
            units = {i: u for i in range(len(names))}

    recs.sort(key=lambda x: (x[0].replace(tzinfo=None), x[0].fold))
    data = [(t, r, e) for t, r, e, _ in recs]
    if ecol is not None:
        durs = [(lambda x: x[1] - x[0])(_span_ts(t, e, None)) for t, _, e in data if e]
        interval = statistics.median(durs) if durs else 3600.0
    else:
        deltas = [(b[0] - a[0]).total_seconds() for a, b in zip(data, data[1:]) if b[0] > a[0]]
        interval = statistics.median(deltas) if deltas else 3600.0
    monthly = interval >= 27 * 86400
    if ecol is not None:
        cnt: dict[int, int] = defaultdict(int)
        for d in durs:
            cnt[int(d)] += 1
        # Tag mit Zeitumstellung (23/25 h) nicht als eigenes Intervall anzeigen
        intervals = sorted(k for k, c in cnt.items()
                           if not (c <= 4 and any(cnt.get(k + x, 0) > c for x in (-3600, 3600))))
    else:
        intervals = [int(interval)]
    cols = []
    long_format = gcol is not None
    for i, name in enumerate(names):
        if i in (tcol, ecol, ucol):
            continue
        vals = [v for v in (parse_num(r[i]) if len(r) > i else None for _, r, _ in data) if v is not None]
        if len(vals) < max(1, len(data) // 20) or (not long_format and len(vals) < len(data[:2000]) // 4):
            continue
        key = None if (i - 2) in suppressed and i not in derived else guess_key(name)
        unit = price_unit(name, vals[:2000]) if key in PRICE_KEYS else units.get(i) or guess_unit(name, vals[:2000])
        if key is None and unit in ("kWh", "Wh") and re.search(r"zaehlerstand|meter ?reading", _norm(name)):
            unit += "-Stand"
        cols.append({"index": i, "name": name, "key": key, "unit": unit,
                     "sample": vals[:3], "sum": round(sum(vals), 3), "derived": i in derived, **shares.get(i, {})})
    if not cols:
        raise ValueError("Keine Spalten mit Zahlen gefunden")
    cols.sort(key=lambda c: not c["derived"])         # berechnete Gesamtwerte zuerst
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


def _span_ts(a: datetime, b: datetime, tz: ZoneInfo | None) -> tuple[float, float]:
    """Intervall als Unix-Zeitstempel. Über die Zeitumstellung zählt die echte Dauer; steht eine kurze Zeile
    ohne Zeitzonen-Angabe am Ende der Sommerzeit (Ende „03:00“ statt der zweiten „02:00“), gilt die kürzere."""
    tz = tz or _CET
    ta, tb = a.replace(tzinfo=tz).timestamp(), b.replace(tzinfo=tz).timestamp()
    naive = (b - a).total_seconds()
    short = min(naive, tb - ta)
    if naive > 0 and abs((tb - ta) - naive) == 3600 and 0 < short <= 3600:
        tb = ta + short
    return ta, tb


def _pv_weight(h: datetime) -> float:
    x = (h.hour + 0.5 - 6) / 14                   # Tageslicht 6–20 Uhr
    return math.sin(math.pi * x) if 0 < x < 1 else 0.0


def to_records(info: dict, mapping: dict[int, dict], end_stamp: bool = False,
               tz: ZoneInfo | None = None) -> list[dict]:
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
            if v is None or not (m.get("key") in KEYS or DEVICE_KEY.fullmatch(m.get("key") or "")):
                continue
            u = m.get("unit", "Wh")
            ta, tb = _span_ts(a, b, tz)
            sec = tb - ta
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
        ta, tb = _span_ts(rec["t"], rec["end"], tz)
        h0 = int(ta) // 3600 * 3600
        hrs = list(range(h0, math.ceil(tb), 3600)) or [h0]
        for k, wh in rec.items():
            if k in ("t", "end", "_derived"):
                continue
            if len(hrs) <= 1:
                weights = [1.0]
            elif k in ("pv", "grid_export"):                 # Einspeisung nur, wenn die Sonne scheint
                weights = [_pv_weight(datetime.fromtimestamp(h, tz)) for h in hrs]
                if not sum(weights):
                    weights = [1.0] * len(hrs)
            else:
                weights = [1.0] * len(hrs)
            tot = sum(weights)
            for h, w in zip(hrs, weights):
                out[k][h] += wh * w / tot
    # Verbrauch aus der Bilanz, wenn die Datei keinen enthält
    if "home" not in out and "pv" in out and ("grid_import" in out or "grid_export" in out):
        for ts in set(out["pv"]) | set(out.get("grid_import", {})):
            v = (out["pv"].get(ts, 0) + out.get("grid_import", {}).get(ts, 0) - out.get("grid_export", {}).get(ts, 0)
                 + out.get("battery_discharge", {}).get(ts, 0) - out.get("battery_charge", {}).get(ts, 0))
            out["home"][ts] = max(0.0, v)
    return out


def counter_hours(info: dict, index: int, factor: float, tz: ZoneInfo) -> dict[int, float]:
    """Zählerstand → Wh je Stunde. Der Zuwachs zwischen zwei Ablesungen wird nach Dauer auf die Stunden verteilt.
    Sinkt der Stand, wurde der Zähler getauscht bzw. zurückgesetzt; ein Aussetzer (Stand ist binnen eines Tages wieder
    da) zählt nicht als neuer Verbrauch."""
    out: dict[int, float] = defaultdict(float)
    prev = before = None
    for t, r, _e in info["_data"]:
        v = parse_num(r[index]) if len(r) > index else None
        if v is None:
            continue
        ts = t.replace(tzinfo=tz).timestamp()
        if before is not None and v >= before[1]:
            if ts - before[0] <= 86400:
                prev = before
            before = None
        if prev is not None and v < prev[1]:
            before = before or prev
        elif prev is not None and ts > prev[0]:
            a, wh = prev[0], (v - prev[1]) * factor
            for h in range(int(a // 3600) * 3600, math.ceil(ts), 3600):
                out[h] += wh * (min(h + 3600, ts) - max(h, a)) / (ts - a)
        prev = (ts, v)
    return out


def fine_series(records: list[dict], tz: ZoneInfo) -> dict[str, dict[int, float]]:
    """Bei Intervallen bis 15 min: Leistung (W) je 5-Minuten-Slot und Viertelstunden-Bezug/-Verbrauch (kW)."""
    from .gridfees import Q15_HOME, Q15_IMPORT
    series: dict[str, dict[int, float]] = defaultdict(dict)
    q: dict[str, dict[int, list]] = {"imp": defaultdict(lambda: [0.0, 0.0]), "home": defaultdict(lambda: [0.0, 0.0])}
    for rec in records:
        ta, tb = _span_ts(rec["t"], rec["end"], tz)
        sec = tb - ta
        if sec > 900 or sec <= 0:
            continue
        ts0 = int(ta)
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


# ---------------------------------------------------------------------------------------------- Energiegemeinschaften
def community_months(info: dict, index: int, unit: str = "kWh") -> tuple[dict[str, float], str | None]:
    """kWh je Monat (Ortszeit, Intervallbeginn) einer Spalte und erster Tag mit Energie."""
    factor = {"kWh": 1.0, "Wh": 0.001}.get(unit)
    if factor is None:
        raise ValueError("Für Gemeinschaften nur Energiewerte (kWh/Wh)")
    out: dict[str, float] = defaultdict(float)
    first = None
    for t, r, _e in info["_data"]:
        v = parse_num(r[index]) if len(r) > index else None
        if v is None:
            continue
        out[t.strftime("%Y-%m")] += v * factor
        if v > 0 and (first is None or t.date().isoformat() < first):
            first = t.date().isoformat()
    return {k: round(v, 3) for k, v in sorted(out.items())}, first


def merge_communities(communities: list[dict], assign: list[dict], today, overwrite: bool = False
                      ) -> tuple[list[dict], dict]:
    """Monatswerte aus den Messdaten in die Energiegemeinschaften der Einstellungen eintragen.

    assign: [{community: Name, community_id, direction: export|import, months: {JJJJ-MM: kWh}, first: JJJJ-MM-TT,
              new: bool}]. Neue Monate bekommen die Herkunft „meter“. Monate aus Portal, PDF-Abrechnung oder von Hand
    bleiben unverändert, außer overwrite (dann nur die kWh dieser Richtung)."""
    out = [dict(c, months=[dict(m) for m in c.get("months", [])], meter_ids=list(c.get("meter_ids", [])))
           for c in communities]
    stats = {"months": 0, "updated": 0, "skipped": 0, "created": [], "kwh": {}}
    month_now = today.strftime("%Y-%m")
    for a in assign:
        name = str(a.get("community") or "").strip()
        if not name:
            continue
        c = next((x for x in out if x.get("name") == name), None)
        if c is None:
            if not a.get("new"):
                raise ValueError(f"Gemeinschaft „{name}“ gibt es nicht")
            c = {"name": name, "kind": "eeg_local", "from_date": a.get("first") or f"{min(a['months'])}-01",
                 "months": [], "meter_ids": []}
            out.append(c)
            stats["created"].append(name)
        cid = a.get("community_id")
        for x in out:                                  # eine ID gehört genau einer Gemeinschaft
            if x is not c and cid in x.get("meter_ids", []):
                x["meter_ids"].remove(cid)
        if cid and cid not in c["meter_ids"]:
            c["meter_ids"].append(cid)
        if a.get("first") and a["first"] < (c.get("from_date") or "9999"):
            c["from_date"] = a["first"]
        field = "export_kwh" if a.get("direction", "export") == "export" else "import_kwh"
        months = {m["month"]: m for m in c["months"]}
        total = 0.0
        for mo, kwh in a["months"].items():
            if mo > month_now:
                continue
            cur = months.get(mo)
            if cur is None:
                if kwh <= 0:
                    continue
                months[mo] = {"month": mo, "import_kwh": 0.0, "export_kwh": 0.0, "source": "meter", field: kwh}
                stats["months"] += 1
            elif cur.get("source", "manual") == "meter" or overwrite:
                if abs((cur.get(field) or 0.0) - kwh) > 0.0005:
                    cur[field] = kwh
                    stats["updated"] += 1
            else:
                stats["skipped"] += 1
                continue
            total += kwh
        c["months"] = sorted(months.values(), key=lambda m: m["month"])
        stats["kwh"][name] = round(stats["kwh"].get(name, 0.0) + total, 1)
    return out, stats


def price_periods(info: dict, mapping: dict[int, dict]) -> dict[str, list[dict]]:
    """Preisspalten → Zeiträume je Tag mit gleichem Preis: {price_import: [{from_date, to_date, ct}]}.
    Eine Zeile gilt von ihrem Beginn bis vor ihr Ende (bzw. das nächste Intervall); aufeinanderfolgende Tage mit
    gleichem Preis werden zusammengefasst. Leere Zellen = kein Preis für diesen Zeitraum."""
    interval, monthly = info["interval_s"], info["monthly"]
    out: dict[str, list[dict]] = {}
    for i, m in mapping.items():
        key = m.get("key")
        if key not in PRICE_KEYS:
            continue
        factor = 100.0 if m.get("unit") == "€/kWh" else 1.0
        spans = []
        for t, r, e in info["_data"]:
            v = parse_num(r[i]) if len(r) > i else None
            if v is None:
                continue
            a, b = (t, e) if e is not None else _span(t, interval, monthly)
            last = (b - timedelta(seconds=1)).date() if b > a else a.date()
            spans.append((a.date(), last, round(v * factor, 4)))
        spans.sort()
        merged: list[dict] = []
        for a, b, ct in spans:
            prev = merged[-1] if merged else None
            if prev and prev["ct"] == ct and a <= prev["_to"] + timedelta(days=1):
                prev["_to"] = max(prev["_to"], b)
                continue
            if prev and a <= prev["_to"]:              # Überschneidung: die spätere Zeile gilt ab ihrem Beginn
                prev["_to"] = a - timedelta(days=1)
                if prev["_to"] < prev["_from"]:
                    merged.pop()
            merged.append({"_from": a, "_to": b, "ct": ct})
        out[key] = [{"from_date": x["_from"].isoformat(), "to_date": x["_to"].isoformat(), "ct": x["ct"]}
                    for x in merged]
    return out


def merge_tariffs(plans: list[dict], periods: list[dict], label: str, grid_included: bool = False
                  ) -> tuple[list[dict], int, int]:
    """Zeiträume als manuelle Tarife eintragen. Tarife eines früheren Imports derselben Datei (gleiche Bezeichnung)
    werden ersetzt, ebenso Tarife anderer Importe, die ganz im Zeitraum der neuen Datei liegen (eine erweiterte Datei
    löst die alte ab); von Hand eingetragene Tarife bleiben – im Zeitraum eines importierten Tarifs gilt er, weil er
    später beginnt (sonst gilt der von Hand eingetragene)."""
    lo = min((p["from_date"] for p in periods), default=None)
    hi_ = max((p["to_date"] or "9999-12-31" for p in periods), default=None)

    def replaced(p: dict) -> bool:
        if p.get("label") == label:
            return True
        return bool(lo and str(p.get("label") or "").startswith("Import:") and p.get("from_date")
                    and p["from_date"] >= lo and (p.get("to_date") or "9999-12-31") <= hi_)
    kept = [p for p in plans if not replaced(p)]
    removed = len(plans) - len(kept)
    new = [{"from_date": p["from_date"], "to_date": p["to_date"], "kind": "fixed", "ct": p["ct"], "label": label,
            **({"grid_included": True} if grid_included else {})} for p in periods]
    return sorted(kept + new, key=lambda p: p.get("from_date") or ""), len(new), removed


# ---------------------------------------------------------------------------------------------- Datenbank
def ensure_schema(db) -> None:
    for stmt in SCHEMA.strip().split(";"):
        if stmt.strip():
            db.execute(stmt)


def apply(db, info: dict, mapping: dict[int, dict], tz_name: str, name: str, replace: bool = False,
          end_stamp: bool = False, now: float | None = None) -> dict:
    """Import schreiben; Stunden mit eigenen EMS-Werten bleiben unverändert (außer replace)."""
    tz = ZoneInfo(tz_name)
    counters = {i: m for i, m in mapping.items() if m.get("unit") in COUNTER_UNITS}
    records = to_records(info, {i: m for i, m in mapping.items() if i not in counters}, end_stamp, tz)
    hours = hourly(records, tz)
    for i, m in counters.items():
        if vals := counter_hours(info, i, COUNTER_UNITS[m["unit"]], tz):
            hours[m["key"]] = vals
    fine = fine_series(records, tz)
    if not hours:
        raise ValueError("Keine verwertbaren Werte in den zugeordneten Spalten")
    return write_import(db, hours, fine, name, {"start": info["start"], "end": info["end"],
                                                "interval_s": info["interval_s"]}, replace, now)


ESTIMATE_S = 3600     # Importe mit gröberen Werten (Tag, Monat) wurden auf Stunden verteilt → nur geschätzt


def estimated_hours(db, key: str, lo: int, hi: int) -> set[int]:
    """Stunden eines Schlüssels, deren aktueller Wert aus einem Import mit Tages-/Monatswerten stammt (auf Stunden
    verteilt, also geschätzt). Maßgeblich ist jeweils der zuletzt schreibende Import."""
    last: dict[int, float] = {}
    for r in db.query("SELECT r.ts, r.import_id, i.info FROM import_rows r JOIN imports i ON i.id = r.import_id "
                      "WHERE r.tbl='energy' AND r.key=? AND r.ts>=? AND r.ts<=? ORDER BY r.import_id", (key, lo, hi)):
        last[r["ts"]] = r["info"]
    out, cache = set(), {}
    for ts, info in last.items():
        if info not in cache:
            try:
                cache[info] = float(json.loads(info or "{}").get("interval_s") or 0) > ESTIMATE_S
            except (ValueError, TypeError):
                cache[info] = False
        if cache[info]:
            out.add(ts)
    return out


def write_import(db, hours: dict[str, dict[int, float]], fine: dict[str, dict[int, float]], name: str, meta0: dict,
                 replace: bool = False, now: float | None = None, replace_estimates: bool = False) -> dict:
    """Stundenenergie (site:<schlüssel>) und Verlaufswerte schreiben, jede Änderung für „Rückgängig“ protokollieren.
    Stunden mit eigenen EMS-Werten bzw. früheren Importen bleiben unverändert (außer replace). replace_estimates:
    Stunden, die nur aus Tages-/Monatswerten geschätzt sind, durch die genaueren Werte ersetzen."""
    ensure_schema(db)
    now = time.time() if now is None else now
    limit = int(now // 3600 * 3600) - 3600                 # laufende Stunde gehört dem EMS
    cur = db.execute("INSERT INTO imports(ts, name, info) VALUES(?,?,?)", (now, name, "{}"))
    iid = cur.lastrowid
    stats = {"energy": 0, "skipped": 0, "series": 0, "keys": {}, "written": {}, "skipped_keys": {}, "estimates": 0}
    log = []
    for k, vals in hours.items():
        key = k if DEVICE_KEY.fullmatch(k) else f"site:{k}"
        lo, hi = min(vals), max(vals)
        have = {r["bucket"]: r["wh"] for r in db.query(
            "SELECT bucket, wh FROM energy WHERE key=? AND bucket>=? AND bucket<=?", (key, lo, hi))}
        est = estimated_hours(db, key, lo, hi) if replace_estimates and not replace else set()
        rows, kwh = [], 0.0
        for ts, wh in vals.items():
            if ts > limit:
                continue
            if ts in have and ts in est:
                stats["estimates"] += 1
            elif ts in have and not replace:               # schon vorhanden (EMS-Messung oder früherer Import)
                stats["skipped"] += 1
                stats["skipped_keys"][k] = stats["skipped_keys"].get(k, 0) + 1
                continue
            rows.append((key, ts, round(wh, 3)))
            log.append((iid, "energy", key, ts, have.get(ts)))
            kwh += wh / 1000
        if rows:
            db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?) "
                           "ON CONFLICT(key,bucket) DO UPDATE SET wh=excluded.wh", rows)
        stats["energy"] += len(rows)
        stats["written"][k] = len(rows)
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
    meta = {**meta0, "replace": replace, **stats}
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
    # Werte, die ein späterer Import ersetzt hat, gehören jetzt diesem: dort nur den ursprünglichen Vorwert hinterlegen,
    # damit dessen „Rückgängig“ den Zustand vor beiden Importen herstellt
    later: dict[tuple, int] = {}
    for r in db.query("SELECT b.rowid AS rid, b.import_id, a.tbl, a.key, a.ts FROM import_rows a JOIN import_rows b "
                      "ON b.tbl=a.tbl AND b.key=a.key AND b.ts=a.ts AND b.import_id>a.import_id WHERE a.import_id=? "
                      "ORDER BY b.import_id DESC", (iid,)):
        later[(r["tbl"], r["key"], r["ts"])] = r["rid"]             # niedrigste spätere import_id gewinnt
    if later:
        db.executemany("UPDATE import_rows SET old=? WHERE rowid=?",
                       [(r["old"], later[(r["tbl"], r["key"], r["ts"])]) for r in rows if (r["tbl"], r["key"], r["ts"]) in later])
        rows = [r for r in rows if (r["tbl"], r["key"], r["ts"]) not in later]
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
