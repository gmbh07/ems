"""Aus evcc übernommene Registerkarten (tools/evcc/convert.py) und Betriebsarten-Steuerung battery_mode."""
import asyncio

import pytest

from ems import expr
from ems.config import Config, DeviceConfig
from ems.control.controller import Controller
from ems.device import Device
from ems.drivers import catalog, create_driver
from ems.drivers.base import CANONICAL, Driver
from ems.drivers.profile_driver import list_profiles
from ems.modbus import REG_COUNT, ConnectionPool
from sim.simulator import ModbusTcpServer, RegisterBank, put, s16

PORT = 5341
EVCC = {k: v for k, v in list_profiles().items() if k.startswith("evcc_")}


def test_evcc_profiles_present_and_consistent():
    assert len(EVCC) >= 60
    for name, p in EVCC.items():
        assert p["kind"] in ("inverter", "hybrid"), name
        assert p["verified"] is False and "evcc" in p["source"], name
        pts = p["points"]
        for pn, pt in pts.items():
            assert pt["type"] in REG_COUNT, (name, pn)
        env_names = set(pts) | set(p.get("params") or {}) | set(p["values"])
        for key, src in p["values"].items():
            assert key in CANONICAL or key.startswith("battery_"), (name, key)
            node = expr._compile(str(src))
            free = {n.id for n in expr.ast.walk(node) if isinstance(n, expr.ast.Name)} - set(expr._FUNCS)
            assert free <= env_names, (name, key, free - env_names)
        for cname, ctl in (p.get("controls") or {}).items():
            assert cname in ("battery_mode", "pv_limit"), (name, cname)
            var = {"battery_mode": "mode", "pv_limit": "pct"}[cname]
            for step in ctl["write"] + ctl["release"]:
                for src in (step["value"], step.get("when", "1")):
                    node = expr._compile(str(src))
                    free = {n.id for n in expr.ast.walk(node) if isinstance(n, expr.ast.Name)} - set(expr._FUNCS)
                    assert free <= env_names | {var}, (name, cname, free)
                assert step["fc"] in (6, 16, "coil"), (name, step)


def test_evcc_catalog_offers_brand_aliases():
    ids = {e["id"]: e for e in catalog()}
    alias = [e for e in ids.values() if e["id"].startswith("evcc_solinteg_gen3@")]
    assert {e["vendor"] for e in alias} >= {"M-TEC", "Wattsonic"}
    assert ids["kostal_plenticore"]["port"] == 1502 and ids["kostal_plenticore"]["unit_id"] == 71
    assert ids["solaredge_sunspec"]["vendor"] == "SolarEdge"


@pytest.fixture
async def solax():
    b = RegisterBank()
    put(b.ir, 22, [s16(-1500)])          # evcc: Batterie = -Register (+ = Entladen) -> hier 1500 W Entladen
    put(b.ir, 28, [64])                  # SOC
    srv = await asyncio.start_server(ModbusTcpServer({1: b}).handle, "127.0.0.1", PORT)
    yield b
    srv.close()


async def test_evcc_solax_values_and_battery_modes(solax):
    pool = ConnectionPool()
    try:
        d = create_driver(DeviceConfig(id="sx", driver="evcc_solax", host="127.0.0.1", port=PORT), pool)
        await d.setup()
        assert d.kind == "hybrid" and "battery_mode" in d.capabilities and "battery_power" not in d.capabilities
        assert d.battery_modes == (1, 2, 3)
        v = await d.read()
        assert v["battery_soc"] == 64
        assert v["battery_power"] == pytest.approx(-1500)  # EMS-Vorzeichen: + = Laden, - = Entladen
        await d.control("battery_mode", {"mode": 3})        # Laden aus dem Netz
        assert solax.hr[86] == 1 and solax.hr[32] == 1 and solax.hr[31] == 3
        await d.control("battery_mode", {"mode": 2})        # Entladen sperren
        assert solax.hr[32] == 0 and solax.hr[31] == 3
        await d.control("battery_mode", None)               # Freigabe = Normalbetrieb
        assert solax.hr[31] == 0

        alias = create_driver(DeviceConfig(id="q", driver="evcc_solax@1", host="127.0.0.1", port=PORT), pool)
        assert alias.model == d.model
    finally:
        await pool.close_all()


class ModeDriver(Driver):
    def __init__(self, modes=(1, 2, 3)):
        super().__init__({})
        self.kind = "hybrid"
        self.capabilities = {"battery_mode"}
        self.battery_modes = tuple(modes)

    async def read(self):
        return {}


def _ctrl(mode, **bc):
    cfg = Config(battery_control={"mode": mode, **bc})
    d = Device(DeviceConfig(id="b", driver="x", host="h", kind="hybrid", control={"battery": True},
                            battery={"min_soc": 10, "max_soc": 95}), ModeDriver())
    d.state.online = True
    d.state.values = {"battery_soc": 50}
    return Controller(cfg, [d]), d


def test_battery_mode_targets():
    c, d = _ctrl("self_consumption")
    assert c._battery_mode_targets() == {"b": None}               # Gerät regelt selbst
    assert c._battery_mode_targets(block_discharge=True) == {"b": 2}
    c, d = _ctrl("fixed", fixed_power_w=3000)
    assert c._battery_mode_targets() == {"b": 3}
    d.state.values = {"battery_soc": 96}
    assert c._battery_mode_targets() == {"b": 2}                  # voll: halten statt laden
    c, d = _ctrl("fixed", fixed_power_w=0)
    assert c._battery_mode_targets() == {"b": 2}
    c, d = _ctrl("fixed", fixed_power_w=-2000)
    assert c._battery_mode_targets() == {"b": None}               # Entladen (5) nicht unterstützt → Normal
    d.driver.battery_modes = (1, 2, 3, 5)
    assert c._battery_mode_targets() == {"b": 5}
    c, d = _ctrl("off")
    assert c._battery_mode_targets() == {"b": None}
