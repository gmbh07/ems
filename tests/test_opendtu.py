"""OpenDTU über die Web-API: Leistung begrenzen (Funkverzögerung, Wiederholung, Neustart, fehlendes Passwort)."""
import json
from urllib.parse import parse_qs

import httpx
import pytest

from ems.config import DeviceConfig
from ems.device import Device
from ems.drivers import catalog, http_drivers
from ems.drivers.http_drivers import OpenDTU
from ems.drivers import sunspec
from ems.drivers.sunspec import OpenDTUSunSpec
from tests.test_protocols import FakeConn, opendtu_registers


class Dtu:
    """Zwei Mikrowechselrichter hinter einer OpenDTU; Befehle wirken erst mit confirm()."""

    def __init__(self):
        self.now, self.posts = 1000.0, []
        self.inv = {"1161": dict(limit=100.0, power=300, reachable=True), "1162": dict(limit=100.0, power=500, reachable=True)}
        self.max = {"1161": 800, "1162": 1200}

    def handler(self, req):
        ok = req.headers.get("authorization") == httpx.BasicAuth("admin", "geheim")._auth_header
        path = req.url.path
        if path == "/api/livedata/status":
            return httpx.Response(200, json={
                "inverters": [{"serial": s, "name": s, "reachable": i["reachable"], "limit_relative": i["limit"]} for s, i in self.inv.items()],
                "total": {"Power": {"v": sum(i["power"] for i in self.inv.values()), "u": "W"}}})
        if not ok:
            return httpx.Response(401)
        if path == "/api/security/authenticate":
            return httpx.Response(200, json={"type": "success"})
        if path == "/api/limit/status":
            return httpx.Response(200, json={s: {"limit_relative": i["limit"], "max_power": self.max[s]} for s, i in self.inv.items()})
        assert path == "/api/limit/config" and req.method == "POST"
        d = json.loads(parse_qs(req.content.decode())["data"][0])
        self.posts.append((d["serial"], d["limit_type"], d["limit_value"]))
        return httpx.Response(200, json={"type": "success", "message": "Settings saved!"})

    def confirm(self):
        for sn, _, pct in self.posts:
            self.inv[sn]["limit"] = pct
        self.posts.clear()


@pytest.fixture
def dtu(monkeypatch):
    d = Dtu()
    monkeypatch.setattr(http_drivers.time, "monotonic", lambda: d.now)
    return d


async def driver(dtu, password="geheim"):
    drv = OpenDTU("192.0.2.9", 80, {"password": password} if password else {})
    drv.client = httpx.AsyncClient(transport=httpx.MockTransport(dtu.handler), auth=drv.client.auth)
    await drv.setup()
    return drv


async def test_limit_is_relative_and_not_persistent(dtu):
    drv = await driver(dtu)
    v = await drv.read()
    assert v["rated_power"] == 2000 and v["ac_power"] == 800 and "pv_limit" in drv.capabilities and not drv.messages
    await drv.control("pv_limit", {"watts": 611, "rated": 2000})
    assert dtu.posts == [("1161", 1, 30.0), ("1162", 1, 30.0)]          # abgerundet, nie über der Vorgabe
    dtu.confirm()
    dtu.now += 30
    await drv.read()
    await drv.control("pv_limit", {"watts": 611, "rated": 2000})
    assert dtu.posts == []                                              # unverändert: kein Funkverkehr
    await drv.control("pv_limit", None)
    assert [p[2] for p in dtu.posts] == [100.0, 100.0]


async def test_fast_changes_are_spaced_and_last_value_wins(dtu):
    drv = await driver(dtu)
    await drv.read()
    for w in (1000, 600, 0):
        await drv.control("pv_limit", {"watts": w, "rated": 2000})
        dtu.now += 2
    assert [p[2] for p in dtu.posts] == [50.0, 50.0]
    await drv.read()                                                    # 6 s nach dem ersten Befehl
    assert [p[2] for p in dtu.posts][2:] == [0.0, 0.0]


async def test_unconfirmed_limit_is_repeated_and_reported(dtu):
    drv = await driver(dtu)
    await drv.read()
    await drv.control("pv_limit", {"watts": 0, "rated": 2000})
    dtu.inv["1161"]["limit"] = 0.0
    dtu.posts.clear()
    dtu.now += 61
    await drv.read()
    assert dtu.posts == [("1162", 1, 0.0)] and [m["level"] for m in drv.messages] == ["warn"] and "1162" in drv.messages[0]["text"]
    dtu.confirm()
    await drv.read()
    assert not drv.messages


async def test_no_message_at_dusk(dtu):
    drv = await driver(dtu)
    await drv.read()
    await drv.control("pv_limit", {"watts": 1000, "rated": 2000})
    for i in dtu.inv.values():
        i["power"] = 4                                                  # Dämmerung: Befehle werden nicht mehr bestätigt
    dtu.now += 300
    await drv.read()
    assert not drv.messages
    for i in dtu.inv.values():
        i["power"] = 200
    dtu.now += 5
    await drv.read()
    assert not drv.messages                                             # erst nach der vollen Wartezeit bei Tageslicht
    dtu.now += 61
    await drv.read()
    assert len(drv.messages) == 2


async def test_limit_is_sent_again_after_the_night(dtu):
    drv = await driver(dtu)
    await drv.read()
    await drv.control("pv_limit", {"watts": 1000, "rated": 2000})
    dtu.confirm()
    dtu.inv["1161"]["reachable"] = False
    dtu.now += 100
    await drv.read()
    assert dtu.posts == []
    dtu.inv["1161"]["reachable"] = True                                 # OpenDTU meldet noch den alten Wert
    dtu.now += 100
    await drv.read()
    assert dtu.posts == [("1161", 1, 50.0)]


@pytest.mark.parametrize("password,level", [(None, "info"), ("falsch", "warn")])
async def test_without_valid_password_read_only(dtu, password, level):
    drv = await driver(dtu, password)
    v = await drv.read()
    assert v["ac_power"] == 800 and "pv_limit" not in drv.capabilities and drv.messages[0]["level"] == level
    d = Device(DeviceConfig(id="d", driver="opendtu_http", host="x", kind="inverter"), drv)
    d.state.online = True
    assert not d.can_limit_pv and not d.controllable


async def test_not_controllable_until_rated_power_is_known(dtu):
    dtu.max["1162"] = 0
    drv = await driver(dtu)
    assert "rated_power" not in await drv.read() and "pv_limit" not in drv.capabilities
    dtu.max["1162"] = 1200
    dtu.now += 31
    assert (await drv.read())["rated_power"] == 2000 and "pv_limit" in drv.capabilities


def test_catalog_offers_control():
    c = {e["id"]: e for e in catalog([])}
    assert c["opendtu_http"]["controls"] == ["pv_limit"] and c["opendtu_sunspec"]["controls"] == ["pv_limit"]


async def test_release_is_sent_on_shutdown_despite_spacing(dtu):
    drv = await driver(dtu)
    await drv.read()
    await drv.control("pv_limit", {"watts": 0, "rated": 2000})
    dtu.posts.clear()
    await drv.control("pv_limit", None)
    assert dtu.posts == []
    await drv.close()
    assert dtu.posts == [("1161", 1, 100.0), ("1162", 1, 100.0)]


# ----------------------------------------------------------------------------- Modbus (Firmware mit Schreibzugriff)
def with_control(regs, rated=2000, status=(2, 0, 0, 0)):
    regs = dict(regs)
    regs.update({40232 + i: 0xFFFF for i in range(60)})
    regs.update({40232: 120, 40233: 26, 40234: 4, 40235: rated, 40236: 0, 40260: 123, 40261: 24, 40262 + 21: 0xFFFF,
                 40286: 64900, 40287: 4, 40292: 0xFFFF, 40293: 0})
    regs.update({40288 + i: v for i, v in enumerate(status)})
    return regs


async def test_modbus_limit_with_write_access():
    conn = FakeConn(with_control(opendtu_registers(812.5, 1234000.0, 850.0)))
    drv = OpenDTUSunSpec(conn, 125, {"battery_control": False})
    await drv.setup()
    v = await drv.read()
    assert v["rated_power"] == 2000 and v["ac_power"] == 812.5 and v["inverters_online"] == 2 and not drv.messages
    assert "pv_limit" in drv.capabilities and drv.limit_revert_s() == 300
    await drv.control("pv_limit", {"watts": 600, "rated": 2000})
    assert conn.holding[40265] == 300 and conn.holding[40267] == 300 and conn.holding[40269] == 1      # 30,0 %, Rückfall 300 s
    await drv.control("pv_limit", None)
    assert conn.holding[40269] == 0


async def test_modbus_write_access_switched_on_and_off_later(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(sunspec.time, "monotonic", lambda: now[0])
    base = opendtu_registers(812.5, 1234000.0, 850.0)
    conn = FakeConn(base)
    drv = OpenDTUSunSpec(conn, 125, {"battery_control": False})
    await drv.setup()
    await drv.read()
    assert "pv_limit" not in drv.capabilities and drv.messages[0]["level"] == "info"
    conn.holding = with_control(base, status=(2, 1, 1, 0))
    now[0] += 61
    await drv.read()
    assert "pv_limit" in drv.capabilities and len(drv.messages) == 1 and "Befehlen" in drv.messages[0]["text"]
    now[0] += 61
    await drv.read()
    assert any("bestätigen" in m["text"] for m in drv.messages)
    conn.holding = with_control(opendtu_registers(8.0, 1234000.0, 8.5), status=(2, 1, 0, 0))   # Dämmerung: nichts zu begrenzen
    now[0] += 61
    await drv.read()
    assert not drv.messages
    conn.holding = base
    now[0] += 61
    v = await drv.read()
    assert "pv_limit" not in drv.capabilities and "rated_power" not in v


async def test_modbus_interrupted_rescan_recovers(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(sunspec.time, "monotonic", lambda: now[0])
    base = opendtu_registers(812.5, 1234000.0, 850.0)
    conn = FakeConn(base)
    drv = OpenDTUSunSpec(conn, 125, {"battery_control": False})
    await drv.setup()
    conn.holding, read = with_control(base), conn.read

    async def broken(address, count, unit, fc="holding"):
        if address == 40170:
            raise ConnectionError("getrennt")
        return await read(address, count, unit, fc)
    conn.read = broken
    now[0] += 61
    with pytest.raises(ConnectionError):
        await drv.read()
    conn.read = read
    assert (await drv.read())["ac_power"] == 812.5 and "pv_limit" in drv.capabilities
