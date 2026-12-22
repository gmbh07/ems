"""Verbindungsvarianten: OCPP-Zentrale, go-e über Modbus/MQTT, OpenDTU über SunSpec/HTTP, Katalog-Alternativen."""
import asyncio
import json
import socket
import struct

import httpx
import pytest
import uvicorn
import websockets

from ems.api import create_app
from ems.app import EmsApp
from ems.config import Config, DeviceConfig
from ems.drivers import catalog, create_driver
from ems.drivers.http_drivers import OpenDTU, goe_set, goe_values
from ems.drivers.mqtt_drivers import GoeMqtt
from ems.drivers.profile_driver import ProfileDriver, find_profile, load_profile
from ems.drivers.sunspec import SunSpecDriver
from ems.modbus import encode
from ems.ocpp import SERVER, OcppDriver


class FakeConn:
    """Modbus-Verbindung im Speicher (holding/input getrennt), protokolliert Schreibzugriffe."""
    name = "fake"

    def __init__(self, holding=None, inp=None):
        self.holding, self.input, self.writes = dict(holding or {}), dict(inp or {}), []

    async def read(self, address, count, unit, fc="holding"):
        regs = self.input if fc == "input" else self.holding
        return [regs.get(a, 0) for a in range(address, address + count)]

    async def write(self, address, values, unit, fc=16):
        self.writes.append((address, list(values), fc))
        for i, v in enumerate(values):
            self.holding[address + i] = v


def put(regs, addr, value, dtype):
    for i, r in enumerate(encode(value, dtype)):
        regs[addr + i] = r


# ----------------------------------------------------------------------------- Katalog
def test_catalog_offers_all_connection_variants():
    c = {e["id"]: e for e in catalog()}
    assert set(c["goe_http"]["alternatives"]) == {"goe_mqtt", "goe_modbus", "ocpp@go_e"}
    assert {c[i]["protocol_label"] for i in ("goe_http", "goe_mqtt", "goe_modbus", "ocpp@go_e")} == {
        "HTTP (lokale API)", "MQTT", "Modbus TCP", "OCPP 1.6J / 2.0.1"}
    assert "ocpp@keba" in c["keba_p30"]["alternatives"]
    assert "sunspec@sma" in c["sma"]["alternatives"] and c["sunspec@sma"]["unit_id"] == 126
    assert c["opendtu_sunspec"]["alternatives"] == ["opendtu_http"]
    assert c["opendtu_sunspec"]["unit_id"] == 125 and c["opendtu_sunspec"]["kind"] == "inverter"
    assert c["ocpp"]["alternatives"] == []
    pool = None
    d = create_driver(DeviceConfig(id="wb", driver="ocpp@go_e", host="goe-123"), pool)
    assert isinstance(d, OcppDriver) and d.vendor == "go-e" and d.cp_id == "goe-123"
    assert isinstance(create_driver(DeviceConfig(id="m", driver="goe_mqtt", host="broker"), pool), GoeMqtt)


# ----------------------------------------------------------------------------- go-e
def test_goe_value_mapping_and_commands():
    v = goe_values({"car": 2, "nrg": [230, 231, 229, 0, 10.1, 10.0, 9.9, 0, 0, 0, 0, 6900], "amx": 10,
                    "psm": 2, "eto": 123400, "wh": 1500, "alw": True, "tma": [30.5, 31]})
    assert v["status"] == 2 and v["power"] == 6900 and v["phases"] == 3 and v["temperature"] == 31
    assert goe_set(None) == {"frc": 0}
    assert goe_set({"enabled": True, "amps": 7.6, "phases": 1}) == {"frc": 2, "amx": 8, "psm": 1}
    assert goe_set({"enabled": False}) == {"frc": 1}


async def test_goe_modbus_profile():
    inp = {100: 2}
    for addr, val in ((108, 230), (110, 231), (112, 229), (114, 160), (116, 158), (118, 161),
                      (120, 1104000), (128, 3605), (132, 360000)):
        put(inp, addr, val, "u32")
    conn = FakeConn({200: 1, 299: 16, 332: 2}, inp)
    drv = ProfileDriver(conn, 1, {}, load_profile(find_profile("goe_modbus")))
    v = await drv.read()
    assert v["status"] == 2 and v["power"] == pytest.approx(11040)
    assert v["current_l1"] == pytest.approx(16.0) and v["voltage_l2"] == 231
    assert v["energy_total_wh"] == pytest.approx(360500) and v["session_energy_wh"] == pytest.approx(1000)
    assert v["phases"] == 3 and v["max_current"] == 16
    await drv.control("charge", {"enabled": True, "amps": 10, "phases": 1})
    assert conn.writes == [(299, [10], 16), (332, [1], 16), (337, [2], 16)]
    conn.writes.clear()
    await drv.control("charge", None)
    assert conn.writes == [(337, [0], 16)]


class FakeMqtt:
    def __init__(self):
        self.sent = []

    async def publish(self, topic, payload):
        self.sent.append((topic, json.loads(payload)))


async def test_goe_mqtt_read_and_control(monkeypatch):
    drv = GoeMqtt("broker", None, {"serial": "012345"})
    monkeypatch.setattr(drv, "_task", object())        # keinen echten Broker kontaktieren
    with pytest.raises(ConnectionError):
        await drv.read()
    drv.data.update({"car": 4, "nrg": [230, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0], "alw": False, "psm": 1})
    drv.updated = __import__("time").time()
    v = await drv.read()
    assert v["status"] == 1 and v["phases"] == 1 and v["enabled"] == 0
    drv._client = FakeMqtt()
    await drv.control("charge", {"enabled": True, "amps": 12, "phases": 3})
    assert drv._client.sent == [("go-eCharger/012345/frc/set", 2), ("go-eCharger/012345/amx/set", 12),
                                ("go-eCharger/012345/psm/set", 2)]


# ----------------------------------------------------------------------------- OpenDTU
def opendtu_registers(power, energy_wh, dc):
    """Register wie der OpenDTU-Modbus-Server (Unit 125): Modell 1, 12 und 113 ab 40000."""
    h = {}
    h[40000], h[40001] = 0x5375, 0x6E53            # "SunS"
    h[40002], h[40003] = 1, 66
    name = b"OpenDTU".ljust(32, b"\0")
    for i in range(16):
        h[40004 + i] = struct.unpack(">H", name[2 * i:2 * i + 2])[0]
    h[40070], h[40071] = 12, 98
    h[40170], h[40171] = 113, 60
    for idx in range(2, 62, 2):
        put(h, 40170 + idx, float("nan"), "f32")
    put(h, 40170 + 22, power, "f32")
    put(h, 40170 + 32, energy_wh, "f32")
    put(h, 40170 + 38, dc, "f32")
    h[40170 + 48] = 0
    h[40232], h[40233] = 0, 0
    return h


async def test_opendtu_sunspec_total_inverter():
    drv = SunSpecDriver(FakeConn(opendtu_registers(812.5, 1234000.0, 850.0)), 125, {"battery_control": False})
    await drv.setup()
    assert 113 in drv.models
    v = await drv.read()
    assert v["ac_power"] == pytest.approx(812.5) and v["pv_power"] == pytest.approx(850)
    assert v["energy_total_wh"] == pytest.approx(1234000)


async def test_opendtu_http():
    def handler(req):
        assert req.url.path == "/api/livedata/status"
        return httpx.Response(200, json={
            "inverters": [{"serial": "1161", "reachable": True,
                           "DC": {"0": {"Power": {"v": 210.5, "u": "W"}}, "1": {"Power": {"v": 200.0, "u": "W"}}}},
                          {"serial": "1162", "reachable": False, "DC": {}}],
            "total": {"Power": {"v": 395.2, "u": "W", "d": 1}, "YieldDay": {"v": 1520, "u": "Wh"},
                      "YieldTotal": {"v": 845.123, "u": "kWh", "d": 3}}})
    drv = OpenDTU("dtu", 80, {"password": "x"})
    drv.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    v = await drv.read()
    assert v["ac_power"] == pytest.approx(395.2) and v["pv_power"] == pytest.approx(410.5)
    assert v["energy_total_wh"] == pytest.approx(845123) and v["inverters_online"] == 1
    await drv.close()


# ----------------------------------------------------------------------------- OCPP
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_ocpp_central_system(tmp_path):
    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}}
    ems = EmsApp(Config.model_validate(raw), raw)
    await ems.start()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(ems), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    SERVER.points.pop("WB-1", None)
    drv = OcppDriver("WB-1", {"phase_switch": True})
    try:
        with pytest.raises(ConnectionError):
            await drv.read()
        async with websockets.connect(f"ws://127.0.0.1:{port}/ocpp/WB-1", subprotocols=["ocpp1.6"]) as ws:
            assert ws.subprotocol == "ocpp1.6"

            async def call(uid, action, payload):
                await ws.send(json.dumps([2, uid, action, payload]))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg[0] == 3 and msg[1] == uid:
                        return msg[2]
                    if msg[0] == 2:                       # Anfrage der Zentrale beantworten
                        incoming.append(msg)
                        await ws.send(json.dumps([3, msg[1], {"status": "Accepted"}]))

            incoming = []
            r = await call("1", "BootNotification", {"chargePointVendor": "go-e", "chargePointModel": "Gemini"})
            assert r["status"] == "Accepted"
            await call("2", "StatusNotification", {"connectorId": 1, "status": "Charging", "errorCode": "NoError"})
            tx = await call("3", "StartTransaction", {"connectorId": 1, "idTag": "x", "meterStart": 1000,
                                                      "timestamp": "2026-01-01T00:00:00Z"})
            await call("4", "MeterValues", {"connectorId": 1, "transactionId": tx["transactionId"], "meterValue": [
                {"timestamp": "2026-01-01T00:01:00Z", "sampledValue": [
                    {"value": "3.5", "measurand": "Energy.Active.Import.Register", "unit": "kWh"},
                    {"value": "7360", "measurand": "Power.Active.Import", "unit": "W"},
                    {"value": "10.6", "measurand": "Current.Import", "phase": "L1", "unit": "A"}]}]})
            v = await drv.read()
            assert v["status"] == 2 and v["power"] == 7360 and v["energy_total_wh"] == 3500
            assert v["session_energy_wh"] == 2500 and v["current_l1"] == 10.6
            assert drv.model == "go-e Gemini"

            # Steuerbefehl: die Zentrale sendet SetChargingProfile, die "Wallbox" antwortet Accepted
            ctl = asyncio.create_task(drv.control("charge", {"enabled": True, "amps": 8, "phases": 1}))
            while not any(m[2] == "SetChargingProfile" for m in incoming):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if msg[0] == 2:
                    incoming.append(msg)
                    await ws.send(json.dumps([3, msg[1], {"status": "Accepted"}]))
            await asyncio.wait_for(ctl, 5)
            prof = next(m for m in incoming if m[2] == "SetChargingProfile")[3]["csChargingProfiles"]
            period = prof["chargingSchedule"]["chargingSchedulePeriod"][0]
            assert prof["chargingSchedule"]["chargingRateUnit"] == "A"
            assert period == {"startPeriod": 0, "limit": 8.0, "numberOfPhases": 1}

            # Gerätesuche zeigt die verbundene Wallbox
            transport = httpx.ASGITransport(app=create_app(ems))
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                h = {"X-Requested-With": "ems"}
                await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"}, headers=h)
                res = (await c.get("/api/discovery")).json()["results"]
                assert any(r["driver"] == "ocpp" and r["host"] == "WB-1" and "go-e" in r["name"] for r in res)
        await asyncio.sleep(0.2)
        assert not SERVER.points["WB-1"].connected
    finally:
        server.should_exit = True
        await task
        await ems.stop()


async def test_ocpp_password(tmp_path):
    raw = {"database": str(tmp_path / "ems.db")}
    ems = EmsApp(Config.model_validate(raw), raw)
    await ems.start()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(ems), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    OcppDriver("WB-PW", {"password": "s3cret"})
    try:
        with pytest.raises(Exception):
            async with websockets.connect(f"ws://127.0.0.1:{port}/ocpp/WB-PW", subprotocols=["ocpp1.6"]) as ws:
                await ws.recv()
        async with websockets.connect(f"ws://127.0.0.1:{port}/ocpp/WB-PW", subprotocols=["ocpp1.6"],
                additional_headers={"Authorization": "Basic V0ItUFc6czNjcmV0"}) as ws:
            await ws.send(json.dumps([2, "1", "Heartbeat", {}]))
            assert json.loads(await ws.recv())[0] == 3
    finally:
        SERVER.passwords.pop("WB-PW", None)
        server.should_exit = True
        await task
        await ems.stop()


# ----------------------------------------------------------------------------- SHRDZM
async def test_shrdzm_rest_meter():
    from ems.drivers import HTTP_DRIVERS, catalog
    from ems.drivers.http_drivers import ShrdzmMeter

    def handler(req):
        assert req.url.path == "/getLastData"
        assert req.url.params["user"] == "u1" and req.url.params["password"] == "pw"
        return httpx.Response(200, json={
            "timestamp": "2026-12-17T10:00:00", "1.8.0": "4311687", "2.8.0": "20986675",
            "1.7.0": "0", "2.7.0": "468", "32.7.0": "237.60", "52.7.0": "235.20", "72.7.0": "237.50",
            "31.7.0": "2.44", "51.7.0": "2.70", "71.7.0": "1.85", "13.7.0": "100.00", "16.7.0": "-468"})
    drv = ShrdzmMeter("shrdzm", 80, {"user": "u1", "password": "pw"})
    drv.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    v = await drv.read()
    assert v["grid_power"] == pytest.approx(-468) and v["power"] == pytest.approx(-468)
    assert v["energy_import_wh"] == pytest.approx(4311687) and v["energy_export_wh"] == pytest.approx(20986675)
    assert v["voltage_l2"] == pytest.approx(235.2) and v["current_l3"] == pytest.approx(1.85)
    assert v["power_factor"] == pytest.approx(1.0)
    await drv.close()
    assert HTTP_DRIVERS["shrdzm_http"]["kind"] == "meter"
    c = {e["id"]: e for e in catalog()}
    assert c["shrdzm_http"]["vendor"] == "SHRDZM" and "password" in c["shrdzm_http"]["params"]


async def test_shrdzm_only_net_power_and_missing_keys():
    from ems.drivers.http_drivers import ShrdzmMeter
    drv = ShrdzmMeter("shrdzm", 80, {})
    drv.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"16.7.0": "1250", "1.8.0": "n/a"})))
    v = await drv.read()
    assert v["grid_power"] == pytest.approx(1250)
    assert v["energy_import_wh"] is None and v["voltage_l1"] is None and "power_factor" not in v
    await drv.close()


async def test_shrdzm_modbus_profile():
    h = {0: 1}
    for addr, val, t in ((1, 0, "u32"), (3, 468, "u32"), (5, -468, "i32"), (7, 4311687, "u32"),
                         (9, 20986675, "u32"), (11, 237600, "i32"), (13, 235200, "i32"), (15, 237500, "i32"),
                         (17, 2440, "i32"), (19, 2700, "i32"), (21, 1850, "i32"), (23, 0, "u32"), (25, 120, "u32")):
        for i, r in enumerate(encode(val, t, "little")):
            h[addr + i] = r
    conn = FakeConn(h)
    drv = ProfileDriver(conn, 1, {}, load_profile(find_profile("shrdzm_modbus")))
    v = await drv.read()
    assert v["grid_power"] == pytest.approx(-468) and v["energy_export_wh"] == pytest.approx(20986675)
    assert v["voltage_l1"] == pytest.approx(237.6) and v["current_l3"] == pytest.approx(1.85)
    assert v["reactive_power"] == pytest.approx(-120)
    conn.holding[0] = 0                     # Modul hat (noch) keine gültigen Daten
    v = await drv.read()
    assert v["grid_power"] is None and v["voltage_l1"] is None
    c = {e["id"]: e for e in catalog()}
    assert "shrdzm_http" in c["shrdzm_modbus"]["alternatives"]


async def test_shrdzm_discovery_probe_and_hidden_currents():
    from ems.discovery import Discovery
    h = {0: 1}
    for addr, val, t in ((1, 0, "u32"), (3, 72, "u32"), (5, -72, "i32"), (7, 4247000, "u32"), (9, 42072000, "u32")):
        for i, r in enumerate(encode(val, t, "little")):
            h[addr + i] = r
    assert await Discovery._shrdzm_probe(FakeConn(h))
    assert not await Discovery._shrdzm_probe(FakeConn({**h, 5: 999}))      # Summe passt nicht
    assert not await Discovery._shrdzm_probe(FakeConn({}))                 # leeres Gerät
    drv = ProfileDriver(FakeConn(h), 1, {}, load_profile(find_profile("shrdzm_modbus")))
    v = await drv.read()                      # Zähler liefert weder Spannung noch Strom
    assert v["grid_power"] == pytest.approx(-72) and v["current_l1"] is None and v["voltage_l1"] is None


async def test_smart1_local_profile_and_probe():
    from ems.discovery import Discovery
    inp = {5: 0x1111, 6: 0x1337}
    for addr, val in ((20000, 0.0), (20100, 12.5), (20500, 0.0), (21000, 0.0), (21100, 82.5), (23300, 64.0),
                      (21300, 50.02), (21500, 70.1), (21600, 231.4), (20300, 0.0), (20400, 60.0)):
        put(inp, addr, val, "f32")
    prof = load_profile(find_profile("smart1_local"))
    drv = ProfileDriver(FakeConn(inp=inp), 1, {}, prof)
    v = await drv.read()
    # Speicher entlädt nachts 82,5 W ins Haus: Verbrauch = Netz + Erzeugung = 12,5 + 82,5
    assert v["battery_power"] == pytest.approx(-82.5) and v["battery_soc"] == pytest.approx(64)
    assert v["grid_power"] == pytest.approx(12.5) and v["ac_power"] == pytest.approx(82.5)
    assert v["frequency"] == pytest.approx(50.02, abs=1e-3) and v["voltage_l1"] == pytest.approx(231.4, abs=1e-3)
    assert drv.last["temp_boiler"] == pytest.approx(70.1, abs=1e-3)
    assert drv.point_meta["temp_boiler"] == {"label": "Temperatur Boiler", "unit": "°C"}
    # Speicher schon als eigenes Gerät eingebunden -> hier nicht doppelt zählen
    v = await ProfileDriver(FakeConn(inp=inp), 1, {"use_battery": 0}, prof).read()
    assert v.get("battery_power") is None and v["ac_power"] == pytest.approx(0)
    probe = prof["discovery"][0]
    assert await Discovery._profile_probe(FakeConn(inp=inp), 1, probe)
    assert not await Discovery._profile_probe(FakeConn(), 1, probe)


async def test_smart1_local_reads_control_values_every_cycle():
    """Netz, PV, Speicher, Phasen und EVU-Abschaltung in jedem Zyklus, Temperaturen und Ähnliches seltener."""
    inp = {}
    for addr, val in ((20100, 500.0), (21500, 60.0), (23300, 50.0), (23700, 0.0)):
        put(inp, addr, val, "f32")
    conn = FakeConn(inp=inp)
    drv = ProfileDriver(conn, 1, {}, load_profile(find_profile("smart1_local")))
    calls, read = [], conn.read

    async def counted(start, *a, **kw):
        calls.append(start)
        return await read(start, *a, **kw)
    conn.read = counted
    await drv.read()
    assert len(calls) == 40
    calls.clear()
    for addr, val in ((20100, 900.0), (21500, 65.0), (23300, 51.0), (23700, 1.0)):
        put(conn.input, addr, val, "f32")
    v = await drv.read()
    assert sorted(calls) == [20000, 20100, 20500, 21000, 21100, 21900, 22000, 22100, 22200, 22300, 22400, 23700]
    assert v["grid_power"] == pytest.approx(900) and drv.last["evu_abschaltung"] == 1
    assert v["battery_soc"] == pytest.approx(50) and drv.last["temp_boiler"] == pytest.approx(60)   # letzter Wert bleibt
    drv._slow_until = {k: 0 for k in drv._slow_until}
    v = await drv.read()
    assert v["battery_soc"] == pytest.approx(51) and drv.last["temp_boiler"] == pytest.approx(65)


def test_profiles_unit_ids_are_numbers():
    """„unit“ bei einem Punkt ist die Modbus-Unit-ID – Maßeinheiten stehen in „uom“."""
    from ems.drivers.profile_driver import list_profiles
    for pid in list_profiles():
        prof = load_profile(find_profile(pid))
        for name, p in (prof.get("points") or {}).items():
            assert p.get("unit") is None or isinstance(p["unit"], int), f"{pid}.{name}: unit={p['unit']!r}"


async def test_smart1_local_is_ems_and_counts_in_site():
    from ems.config import Config, DeviceConfig
    from ems.control.controller import Controller
    from ems.device import Device
    inp = {}
    for addr, val in ((20000, 0.0), (20100, 12.5), (20500, 0.0), (21000, 0.0), (21100, 82.5), (23300, 64.0)):
        put(inp, addr, val, "f32")
    prof = load_profile(find_profile("smart1_local"))
    assert prof["kind"] == "ems"
    drv = ProfileDriver(FakeConn(inp=inp), 1, {}, prof)
    dev = Device(DeviceConfig(id="s1", name="smart1", driver="smart1_local", host="x"), drv)
    meter = Device(DeviceConfig(id="m", name="Netz", driver="shrdzm_modbus", host="y", grid_meter=True),
                   ProfileDriver(FakeConn(), 1, {}, load_profile(find_profile("shrdzm_modbus"))))
    await dev.poll()
    ctrl = Controller(Config(), [dev])
    site = ctrl._site_values()
    assert site["inverter_ac_power"] == pytest.approx(82.5) and site["battery_soc"] == pytest.approx(64)
    assert meter.kind == "meter" and dev.kind == "ems"


async def test_smart1_local_over_real_modbus_tcp():
    """Ende-zu-Ende über TCP (der Fehler „unit %“ trat nur mit echter Verbindung auf)."""
    from sim.simulator import ModbusTcpServer, RegisterBank
    from sim.simulator import f32 as sf32
    from sim.simulator import put as sput

    from ems.discovery import Discovery
    from ems.modbus import ModbusConnection
    bank = RegisterBank()
    sput(bank.ir, 5, [0x1111, 0x1337])
    for addr, val in ((20100, 300.0), (20500, 4200.0), (21000, 1500.0), (21100, 0.0), (23300, 55.0), (21500, 61.5)):
        sput(bank.ir, addr, sf32(val))
    srv = await asyncio.start_server(ModbusTcpServer({1: bank}).handle, "127.0.0.1", 5337)
    conn = ModbusConnection("127.0.0.1", 5337, timeout=2)
    try:
        prof = load_profile(find_profile("smart1_local"))
        v = await ProfileDriver(conn, 1, {}, prof).read()
        assert v["pv_power"] == pytest.approx(4200) and v["battery_power"] == pytest.approx(1500)
        assert v["grid_power"] == pytest.approx(300) and v["ac_power"] == pytest.approx(2700)
        assert await Discovery._profile_probe(conn, 1, prof["discovery"][0])
    finally:
        await conn.close()
        srv.close()
        await srv.wait_closed()


async def test_smart1_localapi_xmlrpc():
    import xmlrpc.client

    import httpx

    from ems.drivers.http_drivers import HTTP_DRIVERS, Smart1LocalApi
    seen = []

    def items():
        def it(key, name, val, unit, valid=True):
            return {"Key": key, "Name": name, "Current_Value": val, "Unit": unit, "Valid": valid}
        return {"counter_1": it("counter_1", "Bezug", "120", "W"),
                "counter_2": it("counter_2", "Einspeisung", "0", "W"),
                "sensor_3": it("sensor_3", "PV gesamt", "3,5", "kW"),
                "sensor_4": it("sensor_4", "Speicher Ladeleistung gesamt", "1000", "W"),
                "sensor_5": it("sensor_5", "Speicher Entladeleistung gesamt", "0", "W"),
                "sensor_6": it("sensor_6", "SOC gesamt", "71.5", "%"),
                "onewire_7": it("onewire_7", "Boiler oben", "40.8125", "°C"),
                "onewire_8": it("onewire_8", "defekt", "0", "°C", False)}

    def handler(request):
        params, method = xmlrpc.client.loads(request.content)
        seen.append((method, params))
        replies = {
            "getAllCurrentLinearValues": items(),
            "getDeviceInfo": {"FullVersion": "1.20.15", "SerialNumber": "S0000-00001", "SystemStatus": "warning",
                              "SystemStatusCode": 20, "Watchdog": "Non-Existing"},
            "getLinearDevices": {
                "counter_1": {"Key": "counter_1", "Name": "Bezug", "LinearType": "counter", "Unit": "W",
                              "Unit_Time_Add": "h", "Today_Usage": "1500", "30Day_Usage": "45000", "Year_Usage": "0"},
                "regulation_9": {"Key": "regulation_9", "Name": "Relais", "LinearType": "regulation", "Unit": "%",
                                 "Unit_Time_Add": "", "SwitchState": "100", "SwitchMode": "1"}},
            "getPhotovoltaicConfiguration": {"Inverters": {"Inverter_B1_A1": {
                "desc": "WR 1", "Configured": "error", "Monitoring": "on",
                "String_1": {"StringID": 1, "PAC": 1000, "PDC": 1100, "UDC": 480, "Temperature": 40},
                "String_2": {"StringID": 2, "PAC": 900, "PDC": 1000, "UDC": 470, "Temperature": 0}}}},
            "getAlertList": {"1": {"Text": "Speicher nicht erreichbar", "Level": "error", "Active": True}},
        }
        if params[0] != "geheim":
            res = {"ErrorCode": 3, "ErrorString": "wrong password", "Reply": {}}
        else:
            res = {"ErrorCode": 0, "ErrorString": "", "Reply": replies[method]}
        body = xmlrpc.client.dumps((res,), methodresponse=True, encoding="iso-8859-1")
        return httpx.Response(200, content=body.encode("iso-8859-1"), headers={"Content-Type": "text/xml"})

    assert HTTP_DRIVERS["smart1_localapi"]["kind"] == "ems" and HTTP_DRIVERS["smart1_localapi"]["port"] == 20000
    drv = Smart1LocalApi("127.0.0.1", 20000, {"password": "geheim"})
    drv.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    v = await drv.read()
    assert ("getAllCurrentLinearValues", ("geheim",)) in seen
    # Geräteangaben, Tages-/Jahreswerte, Schaltzustand, Wechselrichter und Meldungen
    assert drv.info["Firmware"] == "1.20.15" and drv.info["Systemstatus"] == "warning (Code 20)"
    assert drv.last["counter_1_heute"] == 1500 and drv.point_meta["counter_1_heute"] == {"label": "Bezug heute", "unit": "Wh"}
    assert drv.last["regulation_9_schaltzustand"] == 100
    assert drv.last["Inverter_B1_A1_pac"] == 1900 and drv.last["Inverter_B1_A1_s1_udc"] == 480
    assert drv.last["pv_wechselrichter_summe"] == 1900 and "Inverter_B1_A1_s2_temp" not in drv.last
    texts = [m["text"] for m in drv.messages]
    assert any("Systemstatus" in t for t in texts) and any("WR 1" in t for t in texts)
    assert any("defekt" in t for t in texts)                          # Element ohne gültigen Wert
    assert {"level": "error", "text": "smart1-Alarm: Speicher nicht erreichbar"} in drv.messages
    n_calls = len(seen)
    await drv.read()
    assert len(seen) == n_calls + 1                                  # Details nur alle 60 s
    assert v["pv_power"] == pytest.approx(3500) and v["grid_power"] == pytest.approx(120)
    assert v["battery_power"] == pytest.approx(1000) and v["battery_soc"] == pytest.approx(71.5)
    assert v["ac_power"] == pytest.approx(2500)
    assert drv.last["onewire_7"] == pytest.approx(40.8125) and drv.last["onewire_8"] is None
    assert drv.point_meta["onewire_7"] == {"label": "Boiler oben", "unit": "°C"}
    # Speicher nicht übernehmen, PV über anderen Namen (Groß-/Kleinschreibung egal)
    drv.options.update({"use_battery": False, "item_pv": "pv GESAMT", "item_export": "-", "item_import": ""})
    v = await drv.read()
    assert v["battery_power"] is None and v["battery_soc"] is None and v["ac_power"] == pytest.approx(3500)
    assert v["grid_power"] == pytest.approx(120)
    drv.options["password"] = "falsch"
    with pytest.raises(RuntimeError, match="wrong password"):
        await drv.read()
    await drv.close()


async def test_smart1_localapi_inventory_and_suggestion():
    """Übernahme-Assistent: alle Elemente, Zählerstände, Wechselrichter und Zuordnungsvorschlag (andere Namen)."""
    import xmlrpc.client

    import httpx

    from ems.drivers.http_drivers import Smart1LocalApi

    def it(key, name, val, unit, valid=True):
        return {"Key": key, "Name": name, "Current_Value": val, "Unit": unit, "Valid": valid}

    replies = {
        "getAllCurrentLinearValues": {
            "c1": it("counter_1", "Netz Bezug", "300", "W"), "c2": it("counter_2", "Netz Einspeisung", "0", "W"),
            "s3": it("sensor_3", "PV Dach Süd", "1,2", "kW"), "s4": it("sensor_4", "Photovoltaik Summe", "2,5", "kW"),
            "s5": it("sensor_5", "Batterie Laden", "500", "W"), "s6": it("sensor_6", "Batterie Entladen", "0", "W"),
            "s7": it("sensor_7", "Batterie Ladestand", "55", "%"), "o8": it("onewire_8", "Puffer", "61", "°C"),
            "r9": it("regulation_9", "Heizstab", "0", "%")},
        "getDeviceInfo": {"FullVersion": "1.21.3", "SerialNumber": "S0000-00002", "SystemStatus": "info"},
        "getLinearDevices": {
            "counter_1": {"Key": "counter_1", "Name": "Netz Bezug", "LinearType": "counter", "Unit": "W",
                          "Unit_Time_Add": "h", "Today_Usage": "2100", "30Day_Usage": "61000", "Year_Usage": "900000"},
            "regulation_9": {"Key": "regulation_9", "Name": "Heizstab", "LinearType": "regulation", "Unit": "%"}},
    }

    def handler(request):
        _, method = xmlrpc.client.loads(request.content)
        res = ({"ErrorCode": 0, "Reply": replies[method]} if method in replies
               else {"ErrorCode": 1, "ErrorString": "unknown method"})
        return httpx.Response(200, content=xmlrpc.client.dumps((res,), methodresponse=True).encode(),
                              headers={"Content-Type": "text/xml"})

    drv = Smart1LocalApi("127.0.0.1", 20000, {"password": "x", "item_export": "-"})
    drv.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    inv = await drv.inventory()
    assert inv["info"]["FullVersion"] == "1.21.3"
    keys = {i["key"]: i for i in inv["items"]}
    assert keys["counter_1"]["type"] == "counter" and keys["regulation_9"]["type"] == "regulation"
    assert keys["sensor_3"]["value"] == pytest.approx(1.2) and keys["onewire_8"]["unit"] == "°C"
    assert {t["key"]: t["value"] for t in inv["totals"]} == {"counter_1_heute": 2100, "counter_1_30t": 61000,
                                                             "counter_1_jahr": 900000}
    assert inv["inverters"] == [] and inv["unsupported"] == ["getPhotovoltaicConfiguration"]
    s = inv["suggest"]
    assert s["item_pv"] == "Photovoltaik Summe"                 # Summe vor einzelner Dachfläche
    assert s["item_import"] == "Netz Bezug" and s["item_export"] == "-"   # „-“ bleibt
    assert s["item_charge"] == "Batterie Laden" and s["item_discharge"] == "Batterie Entladen"
    assert s["item_soc"] == "Batterie Ladestand"
    # Schlüssel der Zählerstände = Rohwerte, die der Treiber beim Lesen liefert
    await drv.read()
    assert all(t["key"] in drv.last for t in inv["totals"])
    await drv.close()
