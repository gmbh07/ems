"""smart1-Portal (CSV-Export-API): Anlagen, Zähler-Zuordnung, Import der 5-Minuten-Werte – gegen ein simuliertes Portal."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from ems import smart1
from ems.db import Database
from ems.recorder import energy_report
from ems.smart1 import Smart1Error, Smart1Service, hourly_wh, parse_csv

TZ = "Europe/Vienna"
KEY = "0123456789abcdef0123456789abcdef"
PLANTS = 'DeviceId;DeviceUid;DeviceName;DeviceAddressStreet;DeviceAddressZip;DeviceAddressCity;DeviceLat;DeviceLong\n\n' \
         '212;S1503-00001;Testanlage;"Weg 1";1000;Ort;48.1;13.0\n'
COUNTERS = ('"Counter Id";Name;Hardware;Type;Max;On;Color;Index;Interface;"PAC Multiplicator";"PAC Offset";Parameter;'
            'Inverters;"Counter 1";"Counter 2";Operation\n\n'
            'pv_global_1;PV-Erzeugung;pv_global;Energy;9000;on;yellow_1;1;pv;;0;;2_1;;;\n'
            'buscounter_2;Überschuss;buscounter;Energy;9000;on;green_1;1;1_16_X;1;0;;;;;\n'
            'buscounter_3;Bezug;buscounter;Energy;9000;on;red_1;1;1_16_X;1;0;;;;;\n'
            'buscounter_4;"Phase 1 V";buscounter;Voltage;300;on;yellow_3;1;1_16_X;1;0;;;;;\n')


def month_csv(month: str, ids: list[str]) -> str:
    """Zwei Tage im Monat: je Stunde 10–12 Uhr PV 1200 W, Einspeisung 600 W; nachts Bezug 300 W (5-min-Raster)."""
    lines = ["DeviceId;LinearId;Timestamp;Value1;Value2"]
    y, m = int(month[:4]), int(month[4:6])
    for d in (3, 4):
        t = datetime(y, m, d)
        while t < datetime(y, m, d + 1):
            pv = 1200 if 10 <= t.hour < 12 else 0
            vals = {"pv_global_1": pv, "buscounter_2": pv / 2, "buscounter_3": 300 if t.hour < 6 else 0}
            for lid in ids:
                lines.append(f'212;{lid};"{t:%Y-%m-%d %H:%M}:00";{vals[lid]};0')
            t += timedelta(minutes=5)
    return "\n".join(lines)


@pytest.fixture
def portal():
    calls = []

    def handler(req: httpx.Request):
        p = req.url.path
        calls.append(p)
        if req.url.params.get("apikey") != KEY:
            return httpx.Response(200, text="<html>Login</html>", headers={"content-type": "text/html"})
        if p == "/export/plants":
            return httpx.Response(200, text=PLANTS)
        if p == "/export/counters/212":
            return httpx.Response(200, text=COUNTERS)
        if p.startswith("/export/data/csv/212/linear/month/detailed/"):
            parts = p.split("/")
            return httpx.Response(200, text=month_csv(parts[-2], parts[-1].split(",")))
        return httpx.Response(404)
    return handler, calls


def service(tmp_path, handler):
    db = Database(tmp_path / "ems.db")
    s = Smart1Service(db, lambda: TZ)
    s.http_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    s.pause = 0
    return db, s


def test_parse_csv_and_hourly_integration():
    rows = parse_csv(PLANTS)
    assert rows[0]["DeviceId"] == "212" and rows[0]["DeviceAddressStreet"] == "Weg 1"
    tz = ZoneInfo(TZ)
    pts = [{"LinearId": "x", "Timestamp": f"2026-05-01 10:{m:02d}:00", "Value1": "1200"} for m in range(0, 60, 5)]
    h = hourly_wh(pts, tz)["x"]
    assert sum(h.values()) == pytest.approx(1200)          # 12 × 5 min × 1200 W = 1,2 kWh


async def test_connect_guess_and_import(tmp_path, portal):
    handler, calls = portal
    db, s = service(tmp_path, handler)
    with pytest.raises(Smart1Error):
        await s.connect("kurz")
    info = await s.connect(KEY)
    assert info["plant"] == "212" and info["plants"][0]["name"] == "Testanlage"
    assert info["mapping"] == {"pv_global_1": "pv", "buscounter_2": "grid_export", "buscounter_3": "grid_import"}
    assert "apikey" not in str(info) and KEY not in str(info)

    today = datetime.now(ZoneInfo(TZ)).date()
    m0 = (today.replace(day=1) - timedelta(days=40)).replace(day=1)
    s.configure(import_from=m0.isoformat())
    # Ein Tag mit eigener EMS-Messung darf nicht überschrieben werden
    own = datetime(m0.year, m0.month, 4, 11, tzinfo=ZoneInfo(TZ)).timestamp()
    db.execute("INSERT INTO energy(key,bucket,wh) VALUES('site:pv',?,500)", (own,))
    info = await s.sync()
    assert info["ok"] and info["imported_days"] >= 1
    rep = energy_report(db, datetime(m0.year, m0.month, 3, tzinfo=ZoneInfo(TZ)).timestamp(),
                        datetime(m0.year, m0.month, 5, tzinfo=ZoneInfo(TZ)).timestamp(), "day", TZ)
    days = {b["t"]: b for b in rep["buckets"]}
    d3, d4 = f"{m0:%Y-%m}-03", f"{m0:%Y-%m}-04"
    assert days[d3]["pv"] == pytest.approx(2400) and days[d3]["grid_export"] == pytest.approx(1200)
    assert days[d3]["grid_import"] == pytest.approx(1800)
    assert days[d3]["home"] == pytest.approx(2400 + 1800 - 1200)          # abgeleitet
    assert days[d4]["pv"] == pytest.approx(500) and "grid_import" not in days[d4]   # eigene Messung bleibt

    # zweiter Lauf: nichts doppelt
    n = len(calls)
    await s.sync()
    rep2 = energy_report(db, datetime(m0.year, m0.month, 3, tzinfo=ZoneInfo(TZ)).timestamp(),
                         datetime(m0.year, m0.month, 4, tzinfo=ZoneInfo(TZ)).timestamp(), "day", TZ)
    assert rep2["buckets"][0]["pv"] == pytest.approx(2400)
    assert len(calls) - n < 4                          # nur noch die jüngsten Monate

    assert s.remove_imported() >= 1
    left = db.query("SELECT key, wh FROM energy")
    assert left == [{"key": "site:pv", "wh": 500.0}]


async def test_wrong_key_and_duplicate_roles(tmp_path, portal):
    handler, _ = portal
    _, s = service(tmp_path, handler)
    with pytest.raises(Smart1Error, match="HTML statt CSV"):
        await s.connect("ffffffffffffffffffffffffffffffff")
    await s.connect(KEY)
    info = s.configure(mapping={"pv_global_1": "pv", "buscounter_2": "pv"})   # zwei PV-Zähler: addiert
    assert info["mapping"] == {"pv_global_1": "pv", "buscounter_2": "pv"}
    info = s.configure(mapping={"pv_global_1": "pv", "unbekannt": "grid_import"}, auto=False)
    assert info["mapping"] == {"pv_global_1": "pv"} and info["auto"] is False
    assert smart1.guess_role({"Name": "Phase 1 V", "Type": "Voltage"}) is None


async def test_import_over_daily_history_but_not_over_meter_data(tmp_path, portal):
    """Tage mit Datei-Importen zählen nicht als eigene Messung: Tageswerte (z. B. Solar.web) ersetzt smart1,
    Viertelstundenwerte des Netzbetreibers bleiben; Entfernen löscht nur die smart1-Werte."""
    from ems import history_import as hi
    handler, _ = portal
    db, s = service(tmp_path, handler)
    await s.connect(KEY)
    tz = ZoneInfo(TZ)
    today = datetime.now(tz).date()
    m0 = (today.replace(day=1) - timedelta(days=40)).replace(day=1)
    s.configure(import_from=m0.isoformat())
    hi.ensure_schema(db)
    db.execute("INSERT INTO imports(id, ts, name, info) VALUES(1, 0, 'tage.csv', '{\"interval_s\": 86400}')")
    db.execute("INSERT INTO imports(id, ts, name, info) VALUES(2, 0, 'netz.csv', '{\"interval_s\": 900}')")
    h = int(datetime(m0.year, m0.month, 3, 10, tzinfo=tz).timestamp())
    for key, iid, wh in (("site:pv", 1, 77.0), ("site:grid_import", 2, 55.0)):
        db.execute("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", (key, h, wh))
        db.execute("INSERT INTO import_rows(import_id, tbl, key, ts, old) VALUES(?,?,?,?,NULL)", (iid, "energy", key, h))
    info = await s.sync()
    assert info["ok"] and info["imported_days"] >= 1
    val = lambda k: db.one("SELECT wh FROM energy WHERE key=? AND bucket=?", (k, h))["wh"]
    assert val("site:pv") == pytest.approx(1200)            # Tageswert ersetzt durch 5-min-Werte
    assert val("site:grid_import") == 55.0                    # Netzbetreiber bleibt
    assert not db.query("SELECT 1 FROM import_rows WHERE key='site:pv'")   # Rückgängig fasst smart1 nicht an
    s.remove_imported()
    assert db.one("SELECT wh FROM energy WHERE key='site:grid_import' AND bucket=?", (h,))["wh"] == 55.0
    assert db.one("SELECT wh FROM energy WHERE key='site:pv' AND bucket=?", (h,)) is None


def test_incomplete_smart1_days_keep_daily_values(tmp_path):
    """Kennt der smart1 den Speicher oder einen Wechselrichter erst später, stimmt seine Bilanz nicht: Tageswerte eines
    Imports bleiben, sonst wird der Tagesverbrauch gleichmäßig verteilt. Vollständige Tage übernimmt er stundengenau."""
    from ems import history_import as hi
    from ems.smart1 import day_hours
    db = Database(tmp_path / "ems.db")
    s = Smart1Service(db, lambda: TZ)
    tz = ZoneInfo(TZ)
    hi.ensure_schema(db)
    db.execute("INSERT INTO imports(id, ts, name, info) VALUES(1, 0, 'tage.csv', '{\"interval_s\": 86400}')")
    mapping = {"p": "pv", "i": "grid_import", "e": "grid_export", "c": "battery_charge", "d": "battery_discharge"}
    hourly = {k: {} for k in mapping}

    def put(day, pv, storage):
        """Haus 500 W, PV 9–15 Uhr, Speicher lädt am Tag 1,5 kW und versorgt die Nacht; Netz nachts nur Spuren."""
        for h in day_hours(day, tz):
            sun = 9 <= datetime.fromtimestamp(h, tz).hour < 15
            hourly["i"][h] = 0.4
            if sun:
                hourly["p"][h], hourly["e"][h] = pv, 3000.0
            if storage:
                hourly["c" if sun else "d"][h] = 1500.0 if sun else 500.0

    def daily(day, **kwh):
        for k, v in kwh.items():
            for h in day_hours(day, tz):
                db.execute("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", (f"site:{k}", h, v * 1000 / 24))
                db.execute("INSERT INTO import_rows(import_id, tbl, key, ts, old) VALUES(1,'energy',?,?,NULL)", (f"site:{k}", h))

    d = [date(2026, 7, n) for n in range(1, 7)]
    put(d[0], 5000, True)                                    # alles da
    put(d[1], 5000, False)                                   # Speicher fehlt, Tageswerte vorhanden
    put(d[2], 5000, False)                                   # Speicher fehlt, keine Tageswerte
    put(d[3], 3500, False)                                   # Speicher und ein Wechselrichter fehlen, Tageswerte vorhanden
    put(d[4], 1000, False)                                   # mehr Einspeisung als Erzeugung, keine Tageswerte
    for x in (d[0], d[1], d[3]):
        daily(x, pv=30, home=11)
    imported = set()
    _, fine, coarse = s._sources(tz, imported)
    s._store(hourly, mapping, tz, date(2026, 7, 1), date(2026, 7, 1), date(2026, 7, 20), set(), imported, fine, coarse)

    def day(key, x):
        v = {r["bucket"]: r["wh"] for r in db.query("SELECT bucket, wh FROM energy WHERE key=?", (f"site:{key}",))}
        return [v.get(h) for h in day_hours(x, tz)]
    assert day("home", d[0]) == pytest.approx([500.4] * 24) and day("pv", d[0])[12] == 5000
    assert day("home", d[1]) == pytest.approx([11000 / 24] * 24) and day("pv", d[1])[12] == 5000
    assert day("home", d[2]) == pytest.approx([(6 * 2000 + 24 * 0.4) / 24] * 24)
    assert day("home", d[3]) == pytest.approx([11000 / 24] * 24) and day("pv", d[3]) == pytest.approx([1250] * 24)
    assert day("home", d[4]) == [None] * 24 and day("pv", d[4])[12] == 1000
    assert imported == {x.isoformat() for x in d[:5]} and s.status["kept"] == 2


async def test_mapping_change_refetches_and_sums_counters(tmp_path, portal):
    """Geänderte Zuordnung holt übernommene Tage neu; zwei Zähler mit gleicher Rolle werden addiert."""
    handler, calls = portal
    db, s = service(tmp_path, handler)
    await s.connect(KEY)
    tz = ZoneInfo(TZ)
    today = datetime.now(tz).date()
    m0 = (today.replace(day=1) - timedelta(days=70)).replace(day=1)
    s.configure(import_from=m0.isoformat())
    await s.sync()
    h = int(datetime(m0.year, m0.month, 3, 10, tzinfo=tz).timestamp())
    val = lambda k: db.one("SELECT wh FROM energy WHERE key=? AND bucket=?", (k, h))["wh"]
    assert val("site:pv") == pytest.approx(1200)
    s.configure(mapping={"pv_global_1": "pv", "buscounter_2": "pv", "buscounter_3": "grid_import"})
    assert s._get("refetch") == "1"
    await s.sync()
    assert val("site:pv") == pytest.approx(1800)                         # 1200 + 600 addiert
    assert s._get("refetch") != "1"
    s.configure(mapping={"pv_global_1": "pv", "buscounter_2": "pv", "buscounter_3": "grid_import"})
    assert s._get("refetch") != "1"                                      # unverändert: kein Neuladen
