"""Blindleistung und Leistungsfaktor: Berechnung, Registerkarten, Netzanschluss."""
import math
import struct
from types import SimpleNamespace as NS

import pytest

from ems.control.controller import Controller
from ems.device import power_factor
from ems.drivers.profile_driver import ProfileDriver, find_profile, load_profile


@pytest.mark.parametrize("kind,vals,want", [
    ("meter", {"power": -8000, "reactive_power": 6000}, 0.8),                     # aus P und Q, immer 0…1
    ("meter", {"power": 8000, "reactive_power": 6000, "power_factor": 0.5}, 0.8),  # P und Q gehen vor
    ("hybrid", {"ac_power": 3000, "grid_power": 9, "reactive_power": -4000}, 0.6),
    ("ems", {"ac_power": 9, "grid_power": 3000, "reactive_power": 4000}, 0.6),     # dort Blindleistung am Netz
    ("inverter", {"pv_power": 300, "reactive_power": 400}, 0.6),
    ("inverter", {"ac_power": 500, "power_factor": 95.0}, 0.95),                  # Prozent
    ("meter", {"power": 100, "power_factor": -0.9}, 0.9),
    ("meter", {"power": 0, "reactive_power": 0}, None),
    ("meter", {"power": 900, "voltage_l1": 230, "current_l1": 5}, 900 / 1150),     # einphasig aus U und I
    ("meter", {"power": 0, **{f"{k}_l{i}": v for i, p in ((1, 1150), (2, -575), (3, -575))
                              for k, v in (("voltage", 230), ("current", 5), ("power", p))}}, 2300 / 3450),
    ("meter", {"power": 900, "voltage_l1": 230, "current_l1": 5, "voltage_l2": 230, "current_l2": 5}, None),
    ("meter", {"power": 5, "voltage_l1": 230, "current_l1": 0.1}, None),          # zu klein für eine Aussage
    ("hybrid", {"ac_power": 900, "voltage_l1": 230, "current_l1": 5}, None),
    ("meter", {"power": 900}, None),
])
def test_power_factor(kind, vals, want):
    got = power_factor(kind, vals)
    assert got is None if want is None else got == pytest.approx(want)


class Conn:
    """Registerspeicher; nicht belegte Adressen ab `missing` lehnt das Gerät ab."""
    name = "test"

    def __init__(self, regs, missing=()):
        self.regs, self.missing = regs, missing

    async def read(self, start, count, unit, fc="holding"):
        if any(a in self.missing for a in range(start, start + count)):
            raise ValueError("illegal data address")
        return [self.regs.get(a, 0) for a in range(start, start + count)]


def f32(addr, v):
    return dict(zip((addr, addr + 1), struct.unpack(">HH", struct.pack(">f", v))))


def i32(addr, v, little=False):
    w = struct.unpack(">HH", struct.pack(">i", v))
    return dict(zip((addr, addr + 1), w[::-1] if little else w))


async def read(profile, regs, missing=()):
    return await ProfileDriver(Conn(regs, missing), 1, {}, load_profile(find_profile(profile))).read()


async def test_profiles_read_reactive_power():
    v = await read("siemens_pac2200", {**f32(65, -8000), **f32(67, 6000), **f32(69, -0.8)})
    assert (v["power"], v["reactive_power"]) == (-8000, 6000) and v["power_factor"] == pytest.approx(-0.8)
    v = await read("huawei_sun2000_inverter", {**i32(32080, 5000), **i32(32082, -300), 32084: 998})
    assert v["reactive_power"] == -300 and v["power_factor"] == pytest.approx(0.998)
    v = await read("sungrow_sg", {**i32(5032, -450, little=True), 5034: 990})
    assert v["reactive_power"] == -450 and v["power_factor"] == pytest.approx(0.99)
    v = await read("solis_hybrid", {**i32(33079, 3000), **i32(33081, 4000)})
    assert v["reactive_power"] == 4000 and v["power_factor"] == pytest.approx(0.6)


async def test_missing_reactive_registers_do_not_disturb():
    v = await read("siemens_pac2200", f32(65, 1234), missing=(67, 68, 69, 70))
    assert v["power"] == 1234 and v["reactive_power"] is None and v["power_factor"] is None


async def test_solinteg_power_factor_from_voltage_and_current():
    regs = {a: 2300 for a in (11009, 11011, 11013)} | {a: 50 for a in (11010, 11012, 11014)}
    v = await read("solinteg_hybrid", {**regs, **i32(11016, -3000)})
    assert v["power_factor"] == pytest.approx(3000 / 3450) and v.get("reactive_power") is None
    assert (await read("solinteg_hybrid", {}))["power_factor"] is None


def test_grid_reactive_power_only_from_meters():
    """Ein Hybridwechselrichter meldet die eigene Blindleistung, nicht die am Netzanschluss."""
    for kind, want in (("meter", 4000.0), ("hybrid", None)):
        d = NS(id="x", kind=kind, state=NS(online=True), cfg=NS(grid_meter=True, battery=NS(capacity_wh=0)),
               meter_power=-9000.0, v={"reactive_power": 4000.0}.get, flow_pv=False, flow_battery=False,
               load_power=0.0, max_charge=0)
        assert Controller._site_values(NS(flow_devices=[d], devices=[d], cfg=NS(site=NS())))["grid_reactive_power"] == want
    assert math.isclose(Controller.export_p_limit(
        NS(cfg=NS(site=NS(export_limit_va=True, export_pf_min=.9)), site={"grid_reactive_power": 6000.0}), 10000.0), 8000)
