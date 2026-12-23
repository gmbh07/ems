"""OpenDTU über die Web-API: Leistung begrenzen (Funkverzögerung, Wiederholung, Neustart, fehlendes Passwort)."""
import json
from urllib.parse import parse_qs

import httpx
import pytest

from ems.config import DeviceConfig
from ems.device import Device
from ems.drivers import catalog, http_drivers
from ems.drivers.http_drivers import OpenDTU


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
    assert c["opendtu_http"]["controls"] == ["pv_limit"] and c["opendtu_sunspec"]["controls"] == []


async def test_release_is_sent_on_shutdown_despite_spacing(dtu):
    drv = await driver(dtu)
    await drv.read()
    await drv.control("pv_limit", {"watts": 0, "rated": 2000})
    dtu.posts.clear()
    await drv.control("pv_limit", None)
    assert dtu.posts == []
    await drv.close()
    assert dtu.posts == [("1161", 1, 100.0), ("1162", 1, 100.0)]
