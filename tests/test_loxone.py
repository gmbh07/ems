"""Loxone-Schnittstelle: Werte, Befehle, Vorlagen, UDP, Geräte im Miniserver."""
import asyncio
import json
import re
import xml.etree.ElementTree as ET
from urllib.parse import unquote

import httpx
import pytest

from ems.config import DeviceConfig
from ems.drivers import catalog, create_driver
from ems.drivers.loxone import LoxoneError, Miniserver, parse_value
from ems.loxone import LoxoneBridge, key_of
from tests.test_app import H, client, ems, login_admin  # noqa: F401


@pytest.fixture(autouse=True)
def _no_lock():
    Miniserver._locked.clear()
    yield
    Miniserver._locked.clear()


class FakeMini:
    """Miniserver im Speicher: Bausteine mit Wert, protokolliert Schreibzugriffe."""

    def __init__(self, **io):
        self.io, self.writes, self.requests, self.password = io, [], 0, "geheim"

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests += 1
        path = req.url.raw_path.decode()
        if path == "/jdev/cfg/api":
            return httpx.Response(200, json={"LL": {"control": "dev/cfg/api", "value": "{'snr': 'AA:BB', 'version':'15.0.1.1'}", "Code": "200"}})
        if req.headers.get("authorization") != httpx.BasicAuth("ems", self.password)._auth_header:
            return httpx.Response(401)
        if path == "/data/LoxAPP3.json":
            return httpx.Response(200, json={"rooms": {"r": {"name": "Technik"}}, "cats": {}, "controls": {
                "u1": {"name": "Netz", "type": "Meter", "room": "r", "uuidAction": "u1"}}})
        parts = [unquote(p) for p in path.removeprefix("/jdev/sps/io/").split("/")]
        if parts[0] not in self.io:
            return httpx.Response(404)
        if len(parts) == 2 and parts[1] == "all":
            return httpx.Response(200, json={"LL": {"value": "0", "Code": "200", "output0": {"name": "Pf", "nr": 1, "value": -1.5}}})
        if len(parts) == 2:
            self.writes.append((parts[0], parts[1]))
        return httpx.Response(200, json={"LL": {"control": path, "value": self.io[parts[0]], "Code": "200"}})

    def attach(self, ms: Miniserver) -> Miniserver:
        ms.client = httpx.AsyncClient(transport=httpx.MockTransport(self))
        return ms


def driver(kind, mini, **options):
    d = create_driver(DeviceConfig(id="x", driver=f"loxone_{kind}", host="192.0.2.20",
                                   options={"user": "ems", "password": "geheim", **options}), None)
    mini.attach(d.ms)
    return d


async def _key(c):
    return (await c.post("/api/system/api_keys", json={"name": "Loxone"}, headers=H)).json()["key"]


# ----------------------------------------------------------------------------- Zugang und Werte
async def test_values_need_key_and_switch(client, ems):
    await login_admin(client)
    key = await _key(client)
    assert (await client.get("/api/loxone/values")).status_code == 401      # Browser-Sitzung genügt nicht
    assert (await client.get("/api/loxone/values", auth=("loxone", key))).status_code == 403
    await client.put("/api/loxone", json={"enabled": True}, headers=H)
    r = await client.get("/api/loxone/values", auth=("egal", key))
    assert r.status_code == 200 and "sys_heartbeat" in r.json() and r.json()["mode_pv_mode"] == 0
    bad = await client.get("/api/loxone/values", auth=("loxone", "falsch"))
    assert bad.status_code == 401 and bad.headers["www-authenticate"].startswith("Basic")
    await client.put("/api/loxone", json={"values": ["sys:heartbeat"]}, headers=H)
    assert list((await client.get("/api/loxone/values", headers={"X-API-Key": key})).json()) == ["sys_heartbeat"]
    assert (await client.get("/api/loxone")).json()["status"]["last_poll"]["ts"] > 0


async def test_commands(client, ems):
    await login_admin(client)
    key = await _key(client)

    async def cmd(path, code=200):
        r = await client.get(f"/api/loxone/cmd/{path}", auth=("loxone", key))
        assert r.status_code == code, r.text
        return r.json()
    await cmd("ext_battery_power_w/-3000", 403)                              # nicht freigegeben
    await client.put("/api/loxone", json={"write": True}, headers=H)
    assert (await client.get("/api/loxone/cmd/mode_pv_mode/1")).status_code == 401
    await cmd("ext_battery_power_w/-3000")
    ext = ems.ctrl.external.to_dict(60)["battery_power_w"]
    assert ext["value"] == -3000 and not ext["pinned"]
    await client.put("/api/loxone", json={"expire": False}, headers=H)
    await cmd("ext_pv_limit_pct/60,5")
    assert ems.ctrl.external.to_dict(60)["pv_limit_pct"]["pinned"]
    for bad in ("ext_pv_limit_pct/101", "ext_pv_limit_pct/nan", "ext_pv_limit_w/inf", "ext_pv_limit_w/abc",
                "mode_battery_mode/1.5", "mode_battery_mode/9"):
        await cmd(bad, 400)
    await cmd("system_reboot/1", 404)
    await cmd("ext_clear/1")
    assert ems.ctrl.external.to_dict(60) == {}
    await cmd("mode_battery_mode/1")
    await cmd("mode_max_export_w/0")
    assert ems.cfg.battery_control.mode == "self_consumption" and ems.cfg.site.max_export_w == 0


async def test_device_mode_and_logic(client, ems):
    await login_admin(client)
    key = await _key(client)
    await client.post("/api/devices", json={"config": {"name": "Wallbox", "driver": "goe_http", "kind": "wallbox",
                                                       "host": "127.0.0.1", "port": 1}}, headers=H)
    await client.put("/api/loxone", json={"write": True, "enabled": True}, headers=H)
    ems.logic.save({"enabled": True, "blocks": [{"id": "b1", "type": "manual", "name": "Sollwert", "enabled": True,
                                                 "inputs": {}, "params": {"value": 1}}]})
    cmds = {c["id"]: c for c in (await client.get("/api/loxone")).json()["commands"]}
    mode = next(c for c in cmds if c.startswith("dev_"))
    assert "3 Sofort" in cmds[mode]["label"]
    assert (await client.get(f"/api/loxone/cmd/{mode}/3", auth=("l", key))).status_code == 200
    assert ems.devices[0].cfg.loadpoint.mode == "now" and not ems.devices[0].cfg.control.active
    vals = (await client.get("/api/loxone/values", auth=("l", key))).json()
    assert vals[mode] == 3 and vals[mode.replace("_mode", "_online")] == 0
    assert (await client.get("/api/loxone/cmd/logic_b1/21.5", auth=("l", key))).status_code == 200
    assert ems.logic.blocks[0]["params"]["value"] == 21.5


async def test_password_is_never_returned(client, ems):
    await login_admin(client)
    r = (await client.put("/api/loxone", json={"host": "192.0.2.20", "user": "ems", "password": "geheim"}, headers=H)).json()
    assert r["config"]["password"] == "" and r["config"]["password_set"]
    await client.put("/api/loxone", json={"password": "", "port": 81}, headers=H)
    assert ems.loxone.config()["password"] == "geheim"                       # leer = unverändert
    await client.put("/api/loxone", json={"host": "192.0.2.99"}, headers=H)
    assert ems.loxone.config()["password"] == ""                             # nicht an ein anderes Ziel senden
    for bad in ({"host": "http://192.0.2.20"}, {"udp_port": 0}, {"links": [{"source": "", "item": "x"}]}, {"host": "", "udp_enabled": True}):
        assert (await client.put("/api/loxone", json=bad, headers=H)).status_code == 400


# ----------------------------------------------------------------------------- Vorlagen
async def test_templates_match_output(client, ems):
    await login_admin(client)
    await client.put("/api/loxone", json={"enabled": True, "write": True, "udp_port": 7711}, headers=H)

    async def tpl(kind, base="http://192.0.2.10:8080"):
        r = await client.post("/api/loxone/template", json={"kind": kind, "base": base, "key": "abc"}, headers=H)
        return r, (ET.fromstring(r.content) if r.status_code == 200 else None)
    r, vi = await tpl("vi")
    assert vi.tag == "VirtualInHttp" and vi.get("Address") == "http://loxone:abc@192.0.2.10:8080/api/loxone/values"
    text = json.dumps(ems.loxone.values(), separators=(",", ":"))
    checks = [c.get("Check") for c in vi]
    assert len(checks) == len(set(checks)) == len(ems.loxone.selected())
    found = sum(bool(re.search(re.escape(c.removesuffix("\\v")) + r"-?\d", text)) for c in checks)
    assert found == len(ems.loxone.values())
    _, viu = await tpl("viu")
    assert viu.get("Port") == "7711" and [c.get("Check") for c in viu] == checks
    _, vo = await tpl("vo")
    on = {c.get("CmdOn") for c in vo}
    assert "/api/loxone/cmd/ext_battery_power_w/<v>" in on and "/api/loxone/cmd/ext_clear/1" in on
    for bad in ("192.0.2.10", "ftp://x", "http://u:p@x", "http://x/pfad"):
        assert (await tpl("vi", bad))[0].status_code == 400


def test_keys_are_unique_and_clean():
    assert key_of("site:grid_power") == "site_grid_power"
    a, b = key_of('dev:x:Zähler "1"'), key_of('dev:x:Zöhler "1"')
    assert a != b and re.fullmatch(r"[A-Za-z0-9_.-]+", a)


# ----------------------------------------------------------------------------- Senden
async def test_udp_sends_changes_only(ems, monkeypatch):
    got = asyncio.Queue()

    class P(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            got.put_nowait(data.decode())
    tr, _ = await asyncio.get_running_loop().create_datagram_endpoint(P, local_addr=("127.0.0.1", 0))
    cfg = {**ems.loxone.config(), "host": "127.0.0.1", "udp_port": tr.get_extra_info("sockname")[1]}
    vals = {"a": 1.0, "b": -2.5}
    monkeypatch.setattr(ems.loxone, "values", lambda c=None: dict(vals))
    assert await ems.loxone.send_udp(cfg) == 1
    assert await asyncio.wait_for(got.get(), 2) == '"a":1\n"b":-2.5\n'
    assert await ems.loxone.send_udp(cfg) == 0
    vals["b"] = 3.0
    await ems.loxone.send_udp(cfg)
    assert await asyncio.wait_for(got.get(), 2) == '"b":3\n'
    ems.loxone._close_udp()
    tr.close()
    assert all(len(p) <= 900 for p in LoxoneBridge.packets({f"wert_{i}": 1.0 for i in range(500)}))


async def test_links_write_virtual_inputs(ems, monkeypatch):
    mini = FakeMini(**{"PV Leistung": "0", "API": "0"})
    monkeypatch.setattr(ems.loxone, "miniserver", lambda cfg=None: mini.attach(Miniserver("192.0.2.20", 80, "ems", "geheim")))
    monkeypatch.setattr(ems.loxone, "snapshot", lambda: {"site:pv_power": 4200.0, "site:x": None})
    cfg = {**ems.loxone.config(), "links": [{"source": "site:pv_power", "item": "PV Leistung"}, {"source": "site:x", "item": "leer"},
                                            {"source": "site:pv_power", "item": "API!Regler;AI1"}, {"source": "site:pv_power", "item": "fehlt"}]}
    assert await ems.loxone.send_links(cfg) == 2
    assert mini.writes == [("PV Leistung", "4200"), ("API", "SET(Regler;AI1;4200)")]
    assert "nicht gefunden" in ems.loxone.http["error"]
    assert await ems.loxone.send_links(cfg) == 0                             # unverändert


# ----------------------------------------------------------------------------- Miniserver und Geräte
def test_parse_value():
    assert parse_value("3.2kW") == (3200, "W") and parse_value("12,5 kWh") == (12500, "Wh")
    assert parse_value("-4") == (-4, "") and parse_value("On") == (1, "") and parse_value("21.5°") == (21.5, "°")
    assert parse_value("offen") == (None, "")


async def test_miniserver_info_and_lockout():
    mini = FakeMini(Netz="1")
    ms = mini.attach(Miniserver("192.0.2.20", 80, "ems", "geheim"))
    assert await ms.info() == {"serial": "AA:BB", "version": "15.0.1.1"}
    assert (await ms.controls())[0] == {"uuid": "u1", "name": "Netz", "type": "Meter", "room": "Technik", "category": ""}
    mini.password = "neu"
    n = mini.requests
    for _ in range(3):                                                       # nur ein Versuch, dann Pause
        with pytest.raises(LoxoneError, match="abgelehnt"):
            await ms.read("Netz")
    assert mini.requests == n + 1


async def test_loxone_devices():
    assert {e["id"] for e in catalog() if e["vendor"] == "Loxone"} == {
        "loxone_meter", "loxone_switch", "loxone_heater", "loxone_wallbox", "loxone_sgready"}
    mini = FakeMini(**{"Netz": "0", "Bezug": "1234.5", "Pumpe": "1", "P": "250 W", "Strom": "10", "Auto": "On", "Soll": "0"})
    v = await driver("meter", mini, item_power="Netz#Pf", item_import="Bezug").read()
    assert v == {"power": -1500, "energy_import_wh": 1234500, "energy_export_wh": None}
    sw = driver("switch", mini, item_set="Pumpe", item_power="P")
    assert (await sw.read())["enabled"] == 1 and sw.last["power"] == 250
    await sw.control("switch", {"on": False})
    await sw.control("switch", None)
    wb = driver("wallbox", mini, item_amps="Strom", item_plugged="Auto", item_power="P")
    assert (await wb.read())["status"] == 2
    await wb.control("charge", {"enabled": True, "amps": 13})
    await wb.control("charge", {"enabled": False, "amps": 6})
    await driver("heater", mini, item_set="Soll").control("power", {"watts": 1500})
    await driver("heater", mini, item_set="Soll").control("power", None)
    sg = driver("sgready", mini, item_set="Soll!WP;Mode")
    with pytest.raises(LoxoneError):
        await driver("meter", mini).read()
    mini.writes.append("sg")
    mini.io["Soll"] = "0"
    await sg.control("sg_ready", {"state": 3})
    assert (await sg.read())["sg_state"] is None
    assert mini.writes == [("Pumpe", "Off"), ("Strom", "13"), ("Strom", "0"), ("Soll", "1500"), ("Soll", "0"), "sg", ("Soll", "SET(WP;Mode;3)")]
