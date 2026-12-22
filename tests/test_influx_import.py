"""Import historischer Werte aus InfluxDB 2.x (ioBroker-Adapter „influxdb“) – mit nachgebauter Flux-API."""
import asyncio
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from ems import history_import as hi
from ems import influx_import as ix
from ems.db import Database
from ems.gridfees import Q15_IMPORT

TZ = ZoneInfo("Europe/Vienna")
DAY = datetime(2025, 6, 1, tzinfo=TZ).timestamp()


def dataset():
    """Erfundene Werte wie von ioBroker: nur bei Änderung gespeichert (alle 10 min), Fronius-Vorzeichen."""
    d = {"fronius.0.powerflow.P_Grid": [], "fronius.0.powerflow.P_PV": [], "fronius.0.powerflow.P_Akku": [],
         "fronius.0.storage.SOC": [], "smartmeter.0.import_kwh": []}
    for i in range(0, 24 * 6):                               # alle 10 min
        t = DAY + i * 600
        h = datetime.fromtimestamp(t, TZ).hour
        pv = 3000.0 if 10 <= h < 14 else 0.0
        d["fronius.0.powerflow.P_PV"].append((t, pv))
        d["fronius.0.powerflow.P_Grid"].append((t, -1500.0 if pv else 500.0))
        d["fronius.0.powerflow.P_Akku"].append((t, -1000.0 if pv else 0.0))   # Fronius: − = laden
        d["fronius.0.storage.SOC"].append((t, 50.0 + (h - 10) * 10 if pv else 50.0))
    for k in range(25):                                       # Zählerstand je Stunde, 0,5 kWh/h nachts
        t = DAY + k * 3600
        night = sum(1 for j in range(k) if not 10 <= datetime.fromtimestamp(DAY + j * 3600, TZ).hour < 14)
        d["smartmeter.0.import_kwh"].append((t + 59, 1000.0 + 0.5 * night))
    return d


def fake_influx(data, calls):
    def iso(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(req: httpx.Request):
        assert req.headers["Authorization"] == "Token geheim"
        q = req.content.decode()
        calls.append(q)
        if "schema.measurements" in q:
            rows = "".join(f",_result,0,{m}\r\n" for m in data)
            return httpx.Response(200, text="#datatype,string,long,string\r\n,result,table,_value\r\n" + rows)
        m = re.search(r'r\._measurement == "([^"]+)"', q).group(1)
        pts = data.get(m, [])
        if "first()" in q or "last()" in q:
            p = pts[0] if "first()" in q else pts[-1]
            return httpx.Response(200, text=f",result,table,_time,_value\r\n,_result,0,{iso(p[0])},{p[1]}\r\n")
        a, b = re.search(r"range\(start: (\S+), stop: (\S+)\)", q).groups()
        ta = datetime.fromisoformat(a.replace("Z", "+00:00")).timestamp()
        tb = datetime.fromisoformat(b.replace("Z", "+00:00")).timestamp()
        sel = [p for p in pts if ta <= p[0] < tb]
        if "every: 1h" in q:                                 # last je Stunde, Zeit = Fensterbeginn
            last = {}
            for t, v in sel:
                last[int(t) // 3600 * 3600] = v
            sel = sorted(last.items())
        body = ",result,table,_time,_value\r\n" + "".join(f",_result,0,{iso(t)},{v}\r\n" for t, v in sel)
        return httpx.Response(200, text="#group,false,false,false,false\r\n" + body + "\r\n")
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


CFG = {"url": "http://192.0.2.10:8086", "org": "home", "bucket": "iobroker", "token": "geheim"}
MAPPING = [
    {"measurement": "fronius.0.powerflow.P_Grid", "role": "grid", "unit": "W", "invert": False},
    {"measurement": "fronius.0.powerflow.P_PV", "role": "pv", "unit": "W", "invert": False},
    {"measurement": "fronius.0.powerflow.P_Akku", "role": "battery", "unit": "W", "invert": True},
    {"measurement": "fronius.0.storage.SOC", "role": "soc", "unit": "%", "invert": False},
    {"measurement": "smartmeter.0.import_kwh", "role": "grid_import", "unit": "kWh", "invert": False},
]


def test_parse_annotated_csv_with_several_tables():
    text = ("#datatype,string,long,dateTime:RFC3339,double\r\n,result,table,_time,_value\r\n"
            ",_result,0,2025-06-01T00:00:00Z,1.5\r\n\r\n,result,table,_time,_value\r\n,_result,1,2025-06-01T00:05:00Z,2\r\n")
    rows = ix.parse_csv(text)
    assert [r["_value"] for r in rows] == ["1.5", "2"]


def test_flux_strings_are_escaped():
    assert ix.flux_str('a"b\\c') == '"a\\"b\\\\c"'


def test_hold_and_counter_conversion():
    pts = [(0, 100.0), (600, 200.0), (10000, 300.0)]
    s = ix.hold_slots(pts, 0, 10600)
    assert s[300] == 100 and s[600] == 200 and s[900] == 200
    assert 600 + ix.MAX_HOLD_S not in s                       # nach einer Stunde ohne Wert: Lücke
    assert s[9900] == 300 and s[10200] == 300
    c = ix.counter_hours([(0, 10.0), (3600, 10.5), (3 * 3600, 11.5), (4 * 3600, 2.0)])
    assert c == {3600: 0.5, 7200: 0.5, 10800: 0.5}            # Lücke verteilt, Zählertausch ausgelassen


def test_import_from_influx_with_undo():
    calls = []
    data = dataset()
    client = ix.InfluxClient(CFG, client=fake_influx(data, calls))

    async def go():
        assert "fronius.0.powerflow.P_Grid" in await client.measurements()
        inf = await client.info("fronius.0.storage.SOC")
        assert inf["first"] == DAY and inf["last_value"] == "50.0"
        prog = []
        hours, fine = await ix.collect(client, MAPPING, DAY, DAY + 86400, lambda d, t, m: prog.append((d, t)))
        assert prog[-1][0] == prog[-1][1] == 2 * len(MAPPING)               # Tag liegt in UTC in zwei Monaten
        return hours, fine
    hours, fine = asyncio.run(go())
    db = Database(":memory:")
    h11 = int(datetime(2025, 6, 1, 11, tzinfo=TZ).timestamp())
    h3 = int(datetime(2025, 6, 1, 3, tzinfo=TZ).timestamp())
    db.execute("INSERT INTO energy(key,bucket,wh) VALUES('site:pv',?,777)", (h11,))      # eigene EMS-Messung
    res = hi.write_import(db, hours, fine, "InfluxDB iobroker", {"start": "2025-06-01T00:00", "end": "2025-06-02T00:00",
                                                                  "interval_s": 300}, now=DAY + 30 * 86400)
    e = {(r["key"], r["bucket"]): r["wh"] for r in db.query("SELECT key, bucket, wh FROM energy")}
    assert e[("site:pv", h11)] == 777                                        # nicht überschrieben
    assert e[("site:grid_export", h11)] == pytest.approx(1500)
    assert e[("site:battery_charge", h11)] == pytest.approx(1000)
    assert e[("site:grid_import", h3)] == pytest.approx(500)                  # aus dem Zählerstand
    assert ("site:grid_import", h11) not in e or e[("site:grid_import", h11)] == pytest.approx(0)
    assert e[("site:home", h3)] == pytest.approx(500)                         # Bilanz aus Leistungen
    assert e[("site:home", h11)] == pytest.approx(3000 - 1500 - 1000)
    v = {(r["key"], r["ts"]): r["avg"] for r in db.query("SELECT key, ts, avg FROM series")}
    assert v[("site:battery", h11 + 300)] == pytest.approx(1000)               # + = laden wie im EMS
    assert v[("site:grid", h3 + 300)] == pytest.approx(500)                    # gehaltener Wert zwischen den Einträgen
    assert v[("site:soc", h11)] == pytest.approx(60)
    assert v[(Q15_IMPORT, h3)] == pytest.approx(0.5)
    assert res["skipped"] == 1 and res["series"] > 288 * 4
    hi.undo(db, res["id"])
    assert db.one("SELECT count(*) AS n FROM energy")["n"] == 1
    assert db.one("SELECT count(*) AS n FROM series")["n"] == 0


def test_errors_are_readable():
    def handler(req):
        return httpx.Response(401, json={"message": "unauthorized"})
    client = ix.InfluxClient(CFG, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="Token"):
        asyncio.run(client.measurements())
    with pytest.raises(ValueError, match="http"):
        ix.InfluxClient({**CFG, "url": "192.0.2.10"})
    assert ix.clean_mapping([{"measurement": "x", "role": "bogus"}, {"measurement": "y", "role": "pv", "unit": "kW"}]) == [
        {"measurement": "y", "role": "pv", "unit": "kW", "invert": False}]
