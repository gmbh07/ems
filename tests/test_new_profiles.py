"""Neue Registerkarten (Zähler, Wallboxen, Heizstab): Lesen mit simulierten Registern und Steuerbefehle."""
import pytest

from ems.drivers.profile_driver import ProfileDriver, find_profile, load_profile
from ems.modbus import encode


class FakeConn:
    name = "fake"

    def __init__(self, holding=None, inp=None):
        self.holding, self.input, self.writes = dict(holding or {}), dict(inp or {}), []

    async def read(self, address, count, unit, fc="holding"):
        regs = self.input if fc == "input" else self.holding
        return [regs.get(a, 0) for a in range(address, address + count)]

    async def write(self, address, values, unit, fc=16):
        self.writes.append((address, list(values), fc))


def put(regs, addr, value, dtype, order="big"):
    for i, r in enumerate(encode(value, dtype, order)):
        regs[addr + i] = r


def drv(name, holding=None, inp=None):
    p = load_profile(find_profile(name))
    return ProfileDriver(FakeConn(holding, inp), 1, {}, p)


async def test_carlo_gavazzi_em300_little_endian():
    inp = {}
    put(inp, 40, 12345, "i32", "little")        # 1234,5 W
    put(inp, 0, 2301, "i32", "little")          # 230,1 V
    put(inp, 52, 98765, "i32", "little")        # 9876,5 kWh
    inp[51] = 500
    v = await drv("carlo_gavazzi_em300", inp=inp).read()
    assert v["power"] == pytest.approx(1234.5) and v["voltage_l1"] == pytest.approx(230.1)
    assert v["energy_import_wh"] == pytest.approx(9876500) and v["frequency"] == pytest.approx(50)


async def test_chint_and_kdk_floats():
    inp = {}
    put(inp, 0x2012, -15000.0, "f32")            # 0,1 W
    put(inp, 0x2006, 2305.0, "f32")
    v = await drv("chint_dtsu666", inp=inp).read()
    assert v["power"] == pytest.approx(-1500) and v["voltage_l1"] == pytest.approx(230.5)
    h = {}
    put(h, 0x5012, 2.5, "f32")                   # kW
    put(h, 0x600C, 12.5, "f32")                  # kWh
    v = await drv("kdk_2puct", holding=h).read()
    assert v["power"] == pytest.approx(2500) and v["energy_import_wh"] == pytest.approx(12500)


async def test_bcontrol_em300_split_power():
    h = {}
    put(h, 0, 0, "u32")
    put(h, 2, 23450, "u32")                      # 2345 W Lieferung
    put(h, 512, 1234567, "u64")
    v = await drv("bcontrol_em300", holding=h).read()
    assert v["power"] == pytest.approx(-2345) and v["energy_import_wh"] == pytest.approx(123456.7)


async def test_webasto_next_and_askoma_control():
    h = {1000: 3}
    put(h, 1020, 7400, "u32")
    d = drv("webasto_next", holding=h)
    v = await d.read()
    assert v["status"] == 2 and v["power"] == 7400
    await d.control("charge", {"enabled": True, "amps": 10})
    assert d.conn.writes == [(6000, [1], 6), (5004, [10], 6)]

    a = drv("askoma_ashp", inp={110: 1800, 638: 55})
    v = await a.read()
    assert v["power"] == 1800 and v["temperature"] == 55
    await a.control("power", {"watts": 1500})
    assert a.conn.writes == [(202, [(-1500) & 0xFFFF], 6)]


@pytest.mark.parametrize("name", ["carlo_gavazzi_em100", "chint_ddsu666", "bgetech_drt428m", "hager_ecr380d",
                                  "phoenix_eem_ma", "eastron_sdm120", "spelsberg_smart"])
async def test_profiles_read_without_errors(name):
    v = await drv(name).read()
    assert "power" in v
