"""smart1-Portal (CSV-Export-API): Anlagen, Zähler-Zuordnung, Import der 5-Minuten-Werte – gegen ein simuliertes Portal."""
from datetime import datetime, timedelta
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
    with pytest.raises(Smart1Error, match="nur einem Zähler"):
        s.configure(mapping={"pv_global_1": "pv", "buscounter_2": "pv"})
    info = s.configure(mapping={"pv_global_1": "pv", "unbekannt": "grid_import"}, auto=False)
    assert info["mapping"] == {"pv_global_1": "pv"} and info["auto"] is False
    assert smart1.guess_role({"Name": "Phase 1 V", "Type": "Voltage"}) is None
