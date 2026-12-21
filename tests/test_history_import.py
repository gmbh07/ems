"""Import historischer Energiedaten aus Datei-Exporten (z. B. Fronius Solar.web) – CSV und Excel."""
import io
import zipfile
from datetime import date, datetime, timedelta, timezone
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
    assert res["skipped_keys"] == {"grid_import": 1} and sum(res["written"].values()) == res["energy"]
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


def eda_csv(start_utc, quarters, series, dup=None, obis_dir=None):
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
        od = (obis_dir or {}).get(obis, "2")
        for q in range(first, quarters):
            a = start_utc + timedelta(minutes=15 * q)
            (va, za), (vb, zb) = loc(a), loc(a + timedelta(minutes=15))
            row = (f'"Test";01.01.2027 10:00:00;12345;AT0000000000000000000000000000001;IME;Einspeisung;'
                   f"{va};{za};{vb};{zb};1-1:{od}.9.0 {obis};QH;{text};{eeg};{val};kWh;gemessen;")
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


def test_eda_import_side_eigendeckung_belongs_to_import():
    """Bezugszählpunkt: Eigendeckung aus der Gemeinschaft hat die Kennzahl 1-1:2.9.0 G.03, gehört aber zum Bezug."""
    eeg1 = "AT00000000000000RC0000000000000001"
    start = datetime(2026, 2, 27, 23, 0, tzinfo=timezone.utc)
    data = eda_csv(start, 96, [("P.01", "Bezug vom Netz", "", "0,150000", 0),
                               ("G.01", "Verbrauch lt. Messung (gesamt)", "", "0,200000", 0),
                               ("G.03", "Bezug von EEG (Eigendeckung)", eeg1, "0,050000", 0)],
                   obis_dir={"P.01": "1", "G.01": "1", "G.03": "2"})
    cols = hi.analyse(hi.read_rows(data))["columns"]
    keys = [c["key"] for c in cols if c["key"]]
    assert keys == ["grid_import"] and "Netz + Gemeinschaft" in cols[0]["name"]
    share = [c for c in cols if c.get("community_id")]
    assert len(share) == 1 and share[0]["community_id"] == eeg1 and share[0]["direction"] == "import"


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


def _eda_two_months():
    """28.02.–01.03.2026: P.01 0,05 + EEG1 0,01 + EEG2 0,04 = G.01 0,10 je Viertelstunde (erfundene IDs)."""
    eeg1, eeg2 = "AT00000000000000RC0000000000000001", "AT00000000000000RC0000000000000002"
    start = datetime(2026, 2, 27, 23, 0, tzinfo=timezone.utc)           # 28.02.2026 00:00 MEZ
    data = eda_csv(start, 192, [("P.01", "Einspeisung ins Netz", "", "0,050000", 0),
                                ("G.01", "Einspeisung lt. Messung (gesamt)", "", "0,100000", 0),
                                ("G.03T", "Einspeisung in EEG", eeg1, "0,010000", 0),
                                ("G.03T", "Einspeisung in EEG", eeg2, "0,040000", 0)])
    return hi.analyse(hi.read_rows(data)), eeg1, eeg2


def test_community_shares_to_monthly_values():
    info, eeg1, eeg2 = _eda_two_months()
    shares = {c["community_id"]: c for c in info["columns"] if c.get("community_id")}
    assert set(shares) == {eeg1, eeg2} and all(c["direction"] == "export" for c in shares.values())
    months, first = hi.community_months(info, shares[eeg2]["index"], "kWh")
    assert months == {"2026-02": 3.84, "2026-03": 3.84} and first == "2026-02-28"
    comms = [{"name": "EEG Sonne", "kind": "eeg_local", "from_date": "2026-03-01",
              "months": [{"month": "2026-03", "export_kwh": 3.5, "export_eur": 0.35, "source": "portal"}]}]
    assign = [{"community": "EEG Sonne", "community_id": eeg2, "direction": "export", "months": months,
               "first": first},
              {"community": "Nachbarn", "new": True, "community_id": eeg1, "direction": "export",
               "months": hi.community_months(info, shares[eeg1]["index"])[0], "first": "2026-02-28"}]
    out, st = hi.merge_communities(comms, assign, date(2026, 3, 20))
    sonne, nachbarn = out
    assert sonne["meter_ids"] == [eeg2] and sonne["from_date"] == "2026-02-28"
    assert {m["month"]: (m["export_kwh"], m["source"]) for m in sonne["months"]} == \
        {"2026-02": (3.84, "meter"), "2026-03": (3.5, "portal")}             # Portal-Monat bleibt
    assert nachbarn["meter_ids"] == [eeg1] and len(nachbarn["months"]) == 2 and st["created"] == ["Nachbarn"]
    assert st["months"] == 3 and st["skipped"] == 1
    # überschreiben: nur die kWh, Betrag bleibt
    out, st = hi.merge_communities(out, assign[:1], date(2026, 3, 20), overwrite=True)
    m = next(m for m in out[0]["months"] if m["month"] == "2026-03")
    assert m["export_kwh"] == 3.84 and m["export_eur"] == 0.35 and st["updated"] == 1
    # künftige Monate werden nicht eingetragen
    out, st = hi.merge_communities(comms, assign[:1], date(2026, 2, 28))
    assert [m["month"] for m in out[0]["months"]] == ["2026-02", "2026-03"] and st["months"] == 1
    with pytest.raises(ValueError):
        hi.merge_communities(comms, [{**assign[0], "community": "Gibt es nicht"}], date(2026, 3, 20))


async def test_api_import_writes_communities(tmp_path):
    import httpx

    from ems.api import create_app
    from ems.app import EmsApp
    from ems.config import Config

    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3, "timezone": TZ},
           "system": {"demo_port": 5333},
           "economy": {"communities": [{"name": "EEG Sonne", "kind": "eeg_local", "from_date": "2026-01-01"}]}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    H = {"X-Requested-With": "ems"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(app)), base_url="http://t",
                                     headers=H) as c:
            assert (await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"})).status_code == 200
            eeg1, eeg2 = "AT00000000000000RC0000000000000001", "AT00000000000000RC0000000000000002"
            start = datetime(2026, 2, 27, 23, 0, tzinfo=timezone.utc)
            data = eda_csv(start, 192, [("G.01", "Einspeisung lt. Messung (gesamt)", "", "0,100000", 0),
                                        ("P.01", "Einspeisung ins Netz", "", "0,050000", 0),
                                        ("G.03T", "Einspeisung in EEG", eeg1, "0,010000", 0),
                                        ("G.03T", "Einspeisung in EEG", eeg2, "0,040000", 0)])
            r = await c.post("/api/history/import/preview", content=data,
                             headers={"Content-Type": "application/octet-stream", "X-Filename": "eda.csv"})
            pv = r.json()
            assert r.status_code == 200 and pv["communities"][0]["name"] == "EEG Sonne"
            sh = {x["community_id"]: x["index"] for x in pv["columns"] if x.get("community_id")}
            r = await c.post("/api/history/import", json={
                "token": pv["token"], "columns": [],
                "communities": [{"index": sh[eeg2], "community": "EEG Sonne"},
                                {"index": sh[eeg1], "community": "Nachbarn", "new": True}]})
            assert r.status_code == 200, r.text
            assert r.json()["communities"]["months"] == 4 and r.json()["energy"] == 0
            comms = {x.name: x for x in app.cfg.economy.communities}
            assert comms["EEG Sonne"].meter_ids == [eeg2] and comms["Nachbarn"].meter_ids == [eeg1]
            assert [(m.month, m.export_kwh, m.source) for m in comms["EEG Sonne"].months] == \
                [("2026-02", 3.84, "meter"), ("2026-03", 3.84, "meter")]
            # beim nächsten Import wird die Gemeinschaft über die ID erkannt
            r = await c.post("/api/history/import/preview", content=data,
                             headers={"Content-Type": "application/octet-stream", "X-Filename": "eda.csv"})
            assert eeg2 in next(x for x in r.json()["communities"] if x["name"] == "EEG Sonne")["meter_ids"]
    finally:
        await app.stop()


TARIFF_CSV = ("Von;Bis;Bezugspreis brutto [ct/kWh];Einspeisevergütung [ct/kWh]\n"
              "01.03.2020 00:00;01.10.2020 00:00;18,50;\n"
              "01.10.2020 00:00;01.01.2021 00:00;18,50;6,00\n"
              "01.01.2021 00:00;01.04.2021 00:00;19,25;6,00\n"
              "01.04.2021 00:00;01.05.2021 00:00;19,25;\n").encode("utf-8")


def test_price_columns_become_tariff_periods():
    info = hi.analyse(hi.read_rows(TARIFF_CSV))
    assert info["has_end"]                               # Zeiträume länger als ein Monat: Spalte „Bis“
    cols = {c["key"]: c for c in info["columns"]}
    assert cols["price_import"]["unit"] == "ct/kWh" and cols["price_export"]["unit"] == "ct/kWh"
    mapping = {c["index"]: {"key": c["key"], "unit": c["unit"]} for c in info["columns"]}
    per = hi.price_periods(info, mapping)
    assert per["price_import"] == [{"from_date": "2020-03-01", "to_date": "2020-12-31", "ct": 18.5},
                                   {"from_date": "2021-01-01", "to_date": "2021-04-30", "ct": 19.25}]
    assert per["price_export"] == [{"from_date": "2020-10-01", "to_date": "2021-03-31", "ct": 6.0}]
    # €/kWh wird in ct umgerechnet; Preisspalten schreiben keine Energie
    mapping[cols["price_import"]["index"]]["unit"] = "€/kWh"
    assert hi.price_periods(info, mapping)["price_import"][0]["ct"] == 1850.0
    assert all(set(r) == {"t", "end"} for r in hi.to_records(info, mapping))
    # Geldbeträge sind keine Preise
    assert hi.guess_key("Einspeisevergütung [€]") is None and hi.guess_key("Strompreis") == "price_import"


def test_merge_tariffs_replaces_previous_import():
    own = {"from_date": "2019-01-01", "to_date": None, "kind": "fixed", "ct": 20.0, "label": "Mein Tarif"}
    old = {"from_date": "2020-01-01", "to_date": "2020-12-31", "kind": "fixed", "ct": 1.0, "label": "Import: a.csv"}
    plans, n, removed = hi.merge_tariffs([own, old], [{"from_date": "2020-03-01", "to_date": "2020-12-31", "ct": 18.5}],
                                         "Import: a.csv")
    assert (n, removed) == (1, 1)
    assert [(p["label"], p["ct"]) for p in plans] == [("Mein Tarif", 20.0), ("Import: a.csv", 18.5)]


def test_merge_tariffs_extended_file_replaces_older_import():
    own = {"from_date": "2019-06-01", "to_date": "2019-06-30", "kind": "fixed", "ct": 9.0, "label": "Mein Tarif"}
    old = [{"from_date": "2019-01-01", "to_date": "2019-12-31", "kind": "fixed", "ct": 1.0, "label": "Import: alt.csv"},
           {"from_date": "2030-01-01", "to_date": None, "kind": "fixed", "ct": 2.0, "label": "Import: zukunft.csv"}]
    plans, n, removed = hi.merge_tariffs([own, *old], [{"from_date": "2018-01-01", "to_date": "2024-12-31", "ct": 20.0}],
                                         "Import: neu.csv")
    assert (n, removed) == (1, 1)
    assert sorted(p["label"] for p in plans) == ["Import: neu.csv", "Import: zukunft.csv", "Mein Tarif"]


def test_merge_tariffs_marks_grid_included():
    plans, n, _ = hi.merge_tariffs([], [{"from_date": "2020-01-01", "to_date": "2020-12-31", "ct": 21.0}],
                                   "Import: b.csv", grid_included=True)
    assert n == 1 and plans[0]["grid_included"] is True
    plans, _, _ = hi.merge_tariffs([], [{"from_date": "2020-01-01", "to_date": "2020-12-31", "ct": 21.0}], "Import: b.csv")
    assert not plans[0].get("grid_included")


def test_costs_without_consumption_value():
    from ems.prices import costs
    price = lambda key, ts: 20.0 if key == "grid_import" else 5.0
    # nur Netzwerte (z. B. aus einer Rechnung): Verbrauch = Bezug + selbst genutzte PV
    _, tot = costs({0: {"grid_import": 1000.0, "grid_export": 2000.0}, 3600: {"grid_import": 500.0, "pv": 3000.0,
                                                                            "grid_export": 1000.0}}, price)
    assert tot["without_pv"] == round((1000 + 500 + 2000) / 1000 * 0.20, 2)
    assert tot["benefit"] == round(tot["without_pv"] - (1500 / 1000 * 0.20 - 3000 / 1000 * 0.05), 2)


async def test_api_import_writes_tariffs(tmp_path):
    import httpx

    from ems.api import create_app
    from ems.app import EmsApp
    from ems.config import Config

    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3, "timezone": TZ},
           "system": {"demo_port": 5334},
           "economy": {"import_tariffs": [{"from_date": "2015-01-01", "kind": "fixed", "ct": 25.0, "label": "Alt"}]}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    H = {"X-Requested-With": "ems"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(app)), base_url="http://t",
                                     headers=H) as c:
            assert (await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"})).status_code == 200
            for _ in range(2):                          # zweiter Import derselben Datei ersetzt die Tarife
                r = await c.post("/api/history/import/preview", content=TARIFF_CSV,
                                 headers={"Content-Type": "application/octet-stream", "X-Filename": "tarife.csv"})
                pv = r.json()
                assert r.status_code == 200 and "price_import" in pv["price_keys"]
                cols = [{"index": x["index"], "key": x["key"], "unit": x["unit"]} for x in pv["columns"]]
                r = await c.post("/api/history/import", json={"token": pv["token"], "columns": cols})
                assert r.status_code == 200, r.text
            t = r.json()["tariffs"]
            assert (t["import"], t["export"], t["replaced"], r.json()["energy"]) == (2, 1, 3, 0)
            imp = app.cfg.economy.import_tariffs
            assert [(p.label, p.from_date, p.to_date, p.ct) for p in imp] == [
                ("Alt", "2015-01-01", None, 25.0), ("Import: tarife.csv", "2020-03-01", "2020-12-31", 18.5),
                ("Import: tarife.csv", "2021-01-01", "2021-04-30", 19.25)]
            assert [(p.from_date, p.to_date, p.ct) for p in app.cfg.economy.export_tariffs
                    if p.label == "Import: tarife.csv"] == [("2020-10-01", "2021-03-31", 6.0)]
            # falsche Einheit für eine Preisspalte wird nicht übernommen
            r = await c.post("/api/history/import/preview", content=TARIFF_CSV,
                             headers={"Content-Type": "application/octet-stream", "X-Filename": "tarife.csv"})
            pv = r.json()
            r = await c.post("/api/history/import", json={"token": pv["token"], "columns": [
                {"index": pv["columns"][0]["index"], "key": "price_import", "unit": "kWh"}]})
            assert r.status_code == 400
    finally:
        await app.stop()
