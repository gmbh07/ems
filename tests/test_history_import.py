"""Import historischer Energiedaten aus Datei-Exporten (z. B. Fronius Solar.web) – CSV und Excel."""
import io
import zipfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ems import history_import as hi
from ems.db import Database
from ems.gridfees import Q15_IMPORT

TZ = "Europe/Vienna"


def solarweb_csv(days=1, start="01.02.2025"):
    """Wie ein Solar.web-Export: Kopf in zwei Zeilen (Name / Einheit), 5-Minuten-Werte in Wh, Dezimalkomma."""
    d0 = datetime.strptime(start, "%d.%m.%Y")
    lines = ["Datum und Uhrzeit;Energie Erzeugung;Energie vom Netz bezogen;Energie ins Netz eingespeist;"
             "Eigenverbrauch;Verbrauch",
             "[dd.MM.yyyy HH:mm];[Wh];[Wh];[Wh];[Wh];[Wh]"]
    for i in range(days * 288):
        t = d0.timestamp() + i * 300
        dt = datetime.fromtimestamp(t)
        pv = 250.0 if 10 <= dt.hour < 14 else 0.0
        imp = 0.0 if pv else 50.0
        exp = 150.0 if pv else 0.0
        lines.append(f"{dt:%d.%m.%Y %H:%M};{pv:.1f};{imp:.1f};{exp:.1f};{pv - exp:.1f};{pv - exp + imp:.1f}"
                     .replace(".", ",", 0))
    return "\n".join(l.replace(".0;", ",0;") for l in lines).encode("utf-8")


def make_xlsx(rows):
    """Minimales .xlsx (ein Blatt, Text als Inline-Strings, Datum als Excel-Zahl)."""
    def cell(i, v):
        col = chr(65 + i)
        if isinstance(v, str):
            return f'<c r="{col}" t="inlineStr"><is><t>{v}</t></is></c>'
        return f'<c r="{col}"><v>{v}</v></c>'
    body = "".join(f'<row r="{n + 1}">' + "".join(cell(i, v) for i, v in enumerate(r)) + "</row>"
                   for n, r in enumerate(rows))
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>')
    return buf.getvalue()


def test_detect_columns_units_and_interval():
    info = hi.analyse(hi.read_rows(solarweb_csv()))
    assert info["interval_s"] == 300 and info["rows"] == 288
    keys = {c["name"].split(" [")[0]: (c["key"], c["unit"]) for c in info["columns"]}
    assert keys["Energie Erzeugung"] == ("pv", "Wh")
    assert keys["Energie vom Netz bezogen"] == ("grid_import", "Wh")
    assert keys["Energie ins Netz eingespeist"] == ("grid_export", "Wh")
    assert keys["Eigenverbrauch"][0] is None and keys["Verbrauch"] == ("home", "Wh")


def mapping_of(info):
    return {c["index"]: {"key": c["key"], "unit": c["unit"]} for c in info["columns"] if c["key"]}


def test_import_hourly_series_quarter_peaks_skip_and_undo():
    db = Database(":memory:")
    tz = ZoneInfo(TZ)
    info = hi.analyse(hi.read_rows(solarweb_csv()))
    h12 = int(datetime(2025, 2, 1, 12, tzinfo=tz).timestamp())
    h3 = int(datetime(2025, 2, 1, 3, tzinfo=tz).timestamp())
    db.execute("INSERT INTO energy(key,bucket,wh) VALUES('site:grid_import',?,999)", (h3,))   # eigene EMS-Werte
    res = hi.apply(db, info, mapping_of(info), TZ, "solarweb.csv", now=datetime(2026, 1, 1).timestamp())
    e = {(r["key"], r["bucket"]): r["wh"] for r in db.query("SELECT key, bucket, wh FROM energy")}
    assert e[("site:pv", h12)] == pytest.approx(12 * 250)
    assert e[("site:grid_export", h12)] == pytest.approx(12 * 150)
    assert e[("site:grid_import", h3)] == 999                          # nicht überschrieben
    assert res["skipped"] == 1 and res["keys"]["grid_import"] == pytest.approx(19 * 0.6)   # 20 h Nacht − 1 eigene
    # Leistungskurve (5 min) und Viertelstunden-Bezug für die Netzentgelte
    s = db.one("SELECT avg FROM series WHERE key='site:grid' AND ts=?", (h3,))
    assert s["avg"] == pytest.approx(600)                              # 50 Wh in 5 min = 600 W
    q = db.one("SELECT max(avg) AS m FROM series WHERE key=?", (Q15_IMPORT,))
    assert q["m"] == pytest.approx(0.6)
    assert hi.list_imports(db)[0]["energy"] == res["energy"]
    hi.undo(db, res["id"])
    assert db.one("SELECT count(*) AS n FROM energy")["n"] == 1         # nur der eigene Wert bleibt
    assert db.one("SELECT count(*) AS n FROM series")["n"] == 0
    assert hi.list_imports(db) == []


def test_replace_restores_old_values_on_undo():
    db = Database(":memory:")
    tz = ZoneInfo(TZ)
    info = hi.analyse(hi.read_rows(solarweb_csv()))
    h3 = int(datetime(2025, 2, 1, 3, tzinfo=tz).timestamp())
    db.execute("INSERT INTO energy(key,bucket,wh) VALUES('site:grid_import',?,999)", (h3,))
    res = hi.apply(db, info, mapping_of(info), TZ, "x", replace=True, now=datetime(2026, 1, 1).timestamp())
    assert db.one("SELECT wh FROM energy WHERE key='site:grid_import' AND bucket=?", (h3,))["wh"] == 600
    hi.undo(db, res["id"])
    assert db.one("SELECT wh FROM energy WHERE key='site:grid_import' AND bucket=?", (h3,))["wh"] == 999


def test_xlsx_daily_values_in_kwh_spread_over_hours():
    rows = [["Solar.web Export"], ["Datum", "EnergyProductionTotal (kWh)", "EnergyPurchased (kWh)",
                                    "EnergyFeedIn (kWh)"]]
    for d in range(3):
        rows.append([45658 + d, 14.0, 4.8, 6.0])                        # 01.01.2025 … als Excel-Datum
    info = hi.analyse(hi.read_rows(make_xlsx(rows)))
    assert info["interval_s"] == 86400 and info["start"].startswith("2025-01-01")
    m = mapping_of(info)
    assert sorted(x["key"] for x in m.values()) == ["grid_export", "grid_import", "pv"]
    db = Database(":memory:")
    hi.apply(db, info, m, TZ, "x.xlsx", now=datetime(2026, 1, 1).timestamp())
    tot = {r["key"]: r["s"] for r in db.query("SELECT key, sum(wh) AS s FROM energy GROUP BY key")}
    assert tot["site:pv"] == pytest.approx(42000) and tot["site:grid_import"] == pytest.approx(14400)
    assert tot["site:home"] == pytest.approx(3 * (14.0 + 4.8 - 6.0) * 1000)   # aus der Bilanz
    night = int(datetime(2025, 1, 1, 2, tzinfo=ZoneInfo(TZ)).timestamp())
    assert db.one("SELECT wh FROM energy WHERE key='site:pv' AND bucket=?", (night,))["wh"] == 0   # PV tagsüber
    assert db.one("SELECT count(*) AS n FROM series")["n"] == 0           # keine Kurven aus Tageswerten


def test_rejects_unreadable_files():
    with pytest.raises(ValueError):
        hi.read_rows(b"")
    with pytest.raises(ValueError):
        hi.analyse(hi.read_rows(b"a;b\n1;2\n"))
    with pytest.raises(ValueError):
        hi.read_rows(b"\xd0\xcf\x11\xe0rest")


def netz_csv():
    """Wie ein Smart-Meter-Export des Netzbetreibers: Langformat Zählpunkt;Von;Bis;Wert;Einheit, erst Tageswerte,
    dann Viertelstunden – über die Umstellung auf Winterzeit (02:00–03:00 kommt zweimal) und mit zwei Zählpunkten."""
    zp_in, zp_out = "AT0000000000000000000000000000001", "AT0000000000000000000000000000002"
    lines = ["Zählpunkt;Von;Bis;Wert;Einheit;"]
    for d in (24, 25):
        lines.append(f"{zp_in};{d}.10.2025 00:00;{d + 1}.10.2025 00:00;2,4;kWh;")
    t = datetime(2025, 10, 26)
    rows = []
    while t < datetime(2025, 10, 27):
        rows.append(t)
        if t.hour == 2 and t.minute == 45 and len(rows) < 20:      # Stunde 02:00–03:00 doppelt
            t = datetime(2025, 10, 26, 2)
            continue
        t = t.replace(minute=(t.minute + 15) % 60) if t.minute < 45 else t.replace(hour=t.hour + 1, minute=0) \
            if t.hour < 23 else datetime(2025, 10, 27)
    for zp, val in ((zp_in, "0,25"), (zp_out, "0,1")):
        for a in rows:
            b = a.replace(minute=a.minute + 15) if a.minute < 45 else \
                (a.replace(hour=a.hour + 1, minute=0) if a.hour < 23 else datetime(2025, 10, 27))
            lines.append(f"{zp};{a:%d.%m.%Y %H:%M};{b:%d.%m.%Y %H:%M};{val};kWh;")
    return "\r\n".join(lines).encode("utf-8")


def test_grid_operator_long_format_with_mixed_intervals_and_dst(tmp_path):
    info = hi.analyse(hi.read_rows(netz_csv()))
    assert info["long_format"] and info["has_end"] and info["intervals"] == [900, 86400]
    assert info["rows"] == 2 + 100
    cols = info["columns"]
    assert len(cols) == 2 and cols[0]["name"].endswith("0001") and cols[0]["unit"] == "kWh"
    assert cols[0]["key"] == "grid_import" and cols[1]["key"] is None       # zweiter Zählpunkt: selbst zuordnen
    assert round(cols[0]["sum"], 2) == 4.8 + 25.0
    db = Database(tmp_path / "e.db")
    res = hi.apply(db, info, {2: {"key": "grid_import", "unit": "kWh"}, 3: {"key": "grid_export", "unit": "kWh"}},
                   TZ, "netz.csv", now=datetime(2026, 1, 1).timestamp())
    tz = ZoneInfo(TZ)
    a, b = datetime(2025, 10, 26, tzinfo=tz).timestamp(), datetime(2025, 10, 27, tzinfo=tz).timestamp()
    day = db.query("SELECT bucket, wh FROM energy WHERE key='site:grid_import' AND bucket>=? AND bucket<?", (a, b))
    assert len(day) == 25 and all(r["wh"] == pytest.approx(1000) for r in day)    # 25 Stunden je 1 kWh
    prev = db.query("SELECT wh FROM energy WHERE key='site:grid_import' AND bucket<?", (a,))
    assert len(prev) == 48 and sum(r["wh"] for r in prev) == pytest.approx(4800)  # Tageswerte verteilt
    q = db.query("SELECT avg FROM series WHERE key=? AND ts>=? AND ts<?", (Q15_IMPORT, a, b))
    assert len(q) == 100 and all(r["avg"] == pytest.approx(1.0) for r in q)
    assert res["keys"] == {"grid_import": 29.8, "grid_export": 10.0}
    assert db.one("SELECT count(*) AS n FROM series WHERE key='site:grid'")["n"] == 300


def eda_csv(start_utc, quarters, series, dup=None):
    """Wie der ausführliche Smart-Meter-Export österreichischer Netzbetreiber: je Messreihe (OBIS, Beschreibung,
    Gemeinschaft) eigene Zeilen, Zeitzone MEZ/MESZ je Zeitpunkt, Status gemessen/estimiert, Export-Datum vorne.
    series: [(obis, beschreibung, eeg, wert, ab_viertelstunde)] – erfundene Kennungen."""
    tz = ZoneInfo(TZ)
    head = ("Export_Bezeichnung;Export_Datum;Anlage;Zählpunkt;Konfiguration;Energierichtung;Von;Zeitzone;Bis;Zeitzone;"
            "OBIS;Messintervall;Beschreibung;EEG;Wert;Einheit;Status;")
    lines = [head]

    def loc(u):
        d = u.astimezone(tz)
        return d.strftime("%d.%m.%Y %H:%M:%S"), "MESZ" if d.dst() else "MEZ"

    for obis, text, eeg, val, first in series:
        for q in range(first, quarters):
            a = start_utc + timedelta(minutes=15 * q)
            (va, za), (vb, zb) = loc(a), loc(a + timedelta(minutes=15))
            row = (f'"Test";01.01.2027 10:00:00;12345;AT0000000000000000000000000000001;IME;Einspeisung;'
                   f"{va};{za};{vb};{zb};1-1:2.9.0 {obis};QH;{text};{eeg};{val};kWh;gemessen;")
            lines.append(row)
            if dup and (obis, eeg, q) == dup:
                lines.append(row.replace(f";{val};kWh;gemessen;", ";0,500000;kWh;estimiert;"))
    return "\r\n".join(lines).encode("utf-8-sig")


def test_eda_export_with_communities_status_and_dst(tmp_path):
    """Gesamt-Einspeisung aus G.01, davor aus P.01 (+ Anteile der Gemeinschaften), Herbst-Umstellung über MEZ/MESZ."""
    eeg1, eeg2 = "AT00000000000000RC0000000000000001", "AT00000000000000RC0000000000000002"
    start = datetime(2025, 10, 24, 22, 0, tzinfo=timezone.utc)          # 25.10.2025 00:00 MESZ
    n = 96 + 100                                                         # 25.10. + 26.10. (25 Stunden)
    data = eda_csv(start, n, [("P.01", "Einspeisung ins Netz", "", "0,050000", 0),
                              ("G.01", "Einspeisung lt. Messung (gesamt)", "", "0,100000", 96),
                              ("G.03T", "Einspeisung in EEG", eeg1, "0,010000", 96),
                              ("G.03T", "Einspeisung in EEG", eeg2, "0,040000", 96)],
                   dup=("G.03T", eeg1, 120))
    # ab der Gemeinschaft gilt: ins Netz (0,05) = gesamt (0,10) − Anteile (0,01 + 0,04)
    info = hi.analyse(hi.read_rows(data))
    assert info["time_name"] == "Von" and info["long_format"] and info["intervals"] == [900]
    assert info["rows"] == n
    cols = info["columns"]
    total = cols[0]
    assert total["derived"] and total["key"] == "grid_export" and total["unit"] == "kWh"
    assert "Netz + Gemeinschaft" in total["name"]
    assert round(total["sum"], 3) == round(96 * 0.05 + 100 * 0.10, 3)
    assert [c["key"] for c in cols[1:]] == [None] * 4                    # Einzelreihen nicht doppelt
    eeg_cols = [c for c in cols if eeg1 in c["name"]]
    assert len(eeg_cols) == 1 and round(eeg_cols[0]["sum"], 3) == 1.0   # gemessen schlägt estimiert
    db = Database(tmp_path / "e.db")
    res = hi.apply(db, info, {total["index"]: {"key": "grid_export", "unit": "kWh"}}, TZ, "eda.csv",
                   now=datetime(2026, 1, 1).timestamp())
    assert res["keys"] == {"grid_export": 14.8}
    tz = ZoneInfo(TZ)
    a, b = datetime(2025, 10, 26, tzinfo=tz).timestamp(), datetime(2025, 10, 27, tzinfo=tz).timestamp()
    day = db.query("SELECT wh FROM energy WHERE key='site:grid_export' AND bucket>=? AND bucket<?", (a, b))
    assert len(day) == 25 and all(r["wh"] == pytest.approx(400) for r in day)


def test_eda_export_without_total_and_spring_dst(tmp_path):
    """Nur „ins Netz“ (keine Gemeinschaft): Spalte wird direkt vorgeschlagen; Frühjahr 01:45 MEZ → 03:00 MESZ."""
    start = datetime(2026, 3, 28, 23, 0, tzinfo=timezone.utc)           # 29.03.2026 00:00 MEZ
    info = hi.analyse(hi.read_rows(eda_csv(start, 92, [("P.01", "Einspeisung ins Netz", "", "0,250000", 0)])))
    assert info["intervals"] == [900] and len(info["columns"]) == 1
    col = info["columns"][0]
    assert col["key"] == "grid_export" and not col["derived"]
    db = Database(tmp_path / "e.db")
    hi.apply(db, info, {col["index"]: {"key": "grid_export", "unit": "kWh"}}, TZ, "eda.csv",
             now=datetime(2026, 6, 1).timestamp())
    rows = db.query("SELECT wh FROM energy WHERE key='site:grid_export'")
    assert len(rows) == 23 and all(r["wh"] == pytest.approx(1000) for r in rows)
