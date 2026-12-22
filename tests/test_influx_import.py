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
        if q.strip() == "buckets()":
            return httpx.Response(200, text=",result,table,name,id\r\n,_result,0,_monitoring,1\r\n,_result,0,iobroker,2\r\n")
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


CFG = {"id": "1", "name": "ioBroker", "url": "http://192.0.2.10:8086", "org": "home", "token": "geheim"}
B = {"conn": "1", "bucket": "iobroker"}
MAPPING = [
    {**B, "measurement": "fronius.0.powerflow.P_Grid", "role": "grid", "unit": "W", "invert": False},
    {**B, "measurement": "fronius.0.powerflow.P_PV", "role": "pv", "unit": "W", "invert": False},
    {**B, "measurement": "fronius.0.powerflow.P_Akku", "role": "battery", "unit": "W", "invert": True},
    {**B, "measurement": "fronius.0.storage.SOC", "role": "soc", "unit": "%", "invert": False},
    {**B, "measurement": "smartmeter.0.import_kwh", "role": "grid_import", "unit": "kWh", "invert": False},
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
        assert await client.buckets() == ["iobroker"]                          # Systembuckets ausgeblendet
        assert "fronius.0.powerflow.P_Grid" in await client.measurements("iobroker")
        inf = await client.info("iobroker", "fronius.0.storage.SOC")
        assert inf["first"] == DAY and inf["last_value"] == "50.0"
        prog = []
        hours, fine = await ix.collect({"1": client}, MAPPING, DAY, DAY + 86400, lambda d, t, m: prog.append((d, t)))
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
        asyncio.run(client.measurements("iobroker"))
    with pytest.raises(ValueError, match="http"):
        ix.InfluxClient({**CFG, "url": "192.0.2.10"})
    assert ix.clean_mapping([{**B, "measurement": "x", "role": "bogus"}, {**B, "measurement": "y", "role": "pv", "unit": "kW"},
                             {"conn": "9", "bucket": "b", "measurement": "z", "role": "pv"}], [CFG]) == [
        {**B, "measurement": "y", "role": "pv", "unit": "kW", "invert": False}]


def test_several_connections_and_buckets():
    """PV aus einem Bucket des ersten Servers, Netz aus einem anderen Bucket eines zweiten Servers."""
    data = dataset()
    c1 = ix.InfluxClient(CFG, client=fake_influx({"pv": data["fronius.0.powerflow.P_PV"]}, []))
    c2 = ix.InfluxClient({**CFG, "id": "2"}, client=fake_influx({"netz": data["fronius.0.powerflow.P_Grid"]}, []))
    mapping = [{"conn": "1", "bucket": "solar", "measurement": "pv", "role": "pv", "unit": "W"},
               {"conn": "2", "bucket": "zaehler", "measurement": "netz", "role": "grid", "unit": "W"}]
    hours, fine = asyncio.run(ix.collect({"1": c1, "2": c2}, mapping, DAY, DAY + 86400))
    h11 = int(datetime(2025, 6, 1, 11, tzinfo=TZ).timestamp())
    assert hours["pv"][h11] == pytest.approx(3000) and hours["grid_export"][h11] == pytest.approx(1500)
    assert hours["home"][h11] == pytest.approx(1500)


def test_old_single_connection_config_is_migrated():
    db = Database(":memory:")
    db.set_meta(ix.META_KEY, '{"url": "http://192.0.2.10:8086", "org": "o", "bucket": "iob", "token": "t", '
                             '"mapping": [{"measurement": "m", "role": "grid", "unit": "W", "invert": false}]}')
    cfg = ix.load_cfg(db)
    assert cfg["connections"][0]["url"] == "http://192.0.2.10:8086" and cfg["connections"][0]["token"] == "t"
    assert cfg["mapping"] == [{"measurement": "m", "role": "grid", "unit": "W", "invert": False, "conn": "1", "bucket": "iob"}]
    pub = ix.public_cfg(cfg)
    assert "token" not in pub["connections"][0] and pub["connections"][0]["token_set"]
    c2 = ix.upsert_conn(cfg, {"name": "Zweiter", "url": "http://192.0.2.11:8086", "org": "o", "token": "x"})
    assert c2["id"] == "2" and ix.upsert_conn(cfg, {"id": "1", "token": ""})["token"] == "t"   # leer = behalten


def test_estimates_replaced_measured_kept_and_stacked_undo():
    """Solar.web-Tageswerte (auf Stunden geschätzt) werden ersetzt, Smart-Meter-Viertelstunden nicht;
    „Rückgängig“ in beliebiger Reihenfolge stellt den richtigen Zustand her."""
    db = Database(":memory:")
    h = int(datetime(2025, 6, 1, 11, tzinfo=TZ).timestamp())
    meas = hi.write_import(db, {"grid_import": {h: 400.0}}, {}, "netz.csv", {"interval_s": 900}, now=DAY + 9e6)
    est = hi.write_import(db, {"pv": {h: 2500.0}, "grid_import": {h + 3600: 300.0}}, {}, "solarweb.csv",
                          {"interval_s": 86400}, now=DAY + 9e6)
    db.execute("INSERT INTO energy(key,bucket,wh) VALUES('site:home',?,111)", (h,))            # EMS-Messung
    flux = hi.write_import(db, {"pv": {h: 3000.0}, "grid_import": {h: 999.0, h + 3600: 350.0}, "home": {h: 222.0}}, {},
                           "InfluxDB", {"interval_s": 300}, now=DAY + 9e6, replace_estimates=True)
    e = lambda k, t: db.one("SELECT wh FROM energy WHERE key=? AND bucket=?", (k, t))
    assert e("site:pv", h)["wh"] == 3000 and e("site:grid_import", h + 3600)["wh"] == 350    # Schätzungen ersetzt
    assert e("site:grid_import", h)["wh"] == 400 and e("site:home", h)["wh"] == 111          # Messungen bleiben
    assert flux["estimates"] == 2 and flux["skipped"] == 2
    # zuerst den Schätz-Import entfernen: die InfluxDB-Werte bleiben, ihr Vorwert ist nun „nichts“
    hi.undo(db, est["id"])
    assert e("site:pv", h)["wh"] == 3000
    hi.undo(db, flux["id"])
    assert e("site:pv", h) is None and e("site:grid_import", h + 3600) is None
    assert e("site:grid_import", h)["wh"] == 400
    hi.undo(db, meas["id"])
    assert db.one("SELECT count(*) AS n FROM energy")["n"] == 1                               # nur EMS-Wert
    # umgekehrte Reihenfolge: InfluxDB zuerst entfernen stellt die Schätzung wieder her
    est = hi.write_import(db, {"pv": {h: 2500.0}}, {}, "solarweb.csv", {"interval_s": 86400}, now=DAY + 9e6)
    flux = hi.write_import(db, {"pv": {h: 3000.0}}, {}, "InfluxDB", {"interval_s": 300}, now=DAY + 9e6,
                           replace_estimates=True)
    hi.undo(db, flux["id"])
    assert e("site:pv", h)["wh"] == 2500
    hi.undo(db, est["id"])
    assert e("site:pv", h) is None
