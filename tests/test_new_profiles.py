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


# ---------------------------------------------------------------- Speicherdetails der Hybrid-Wechselrichter
class FailingConn(FakeConn):
    """Gerät ohne BMS-Block: Lesen ab 37000 schlägt fehl."""
    async def read(self, address, count, unit, fc="holding"):
        if address >= 37000 and address != 37007:
            raise IOError("Illegal data address")
        return await super().read(address, count, unit, fc)


async def test_goodwe_battery_details_and_optional_bms():
    hr = {35180: 5123, 35181: 0x10000 - 150, 37003: 251, 37008: 98, 37007: 64}
    put(hr, 35182, -7000, "i32")
    put(hr, 35206, 12345, "u32")
    v = await drv("goodwe_et", holding=hr).read()
    assert v["battery_voltage"] == pytest.approx(512.3) and v["battery_current"] == pytest.approx(15.0)
    assert v["battery_temperature"] == pytest.approx(25.1) and v["battery_soh"] == 98
    assert v["battery_charge_wh"] == 1234500 and v["battery_power"] == 7000
    # ohne BMS-Register bleibt das Gerät online, nur die Zusatzwerte fehlen
    p = load_profile(find_profile("goodwe_et"))
    d = ProfileDriver(FailingConn(hr), 1, {}, p)
    v = await d.read()
    assert v["battery_soc"] == 64 and v["battery_temperature"] is None and v["battery_voltage"] == pytest.approx(512.3)


async def test_sungrow_battery_details_sign_follows_state():
    inp = {12999: 4, 13019: 4980, 13020: 105, 13021: 5000, 13022: 655, 13023: 990, 13024: 0x10000 - 25}
    put(inp, 13040, 4321, "u32", "little")
    v = await drv("sungrow_sh", inp=inp).read()
    assert v["battery_power"] == -5000 and v["battery_current"] == pytest.approx(-10.5)
    assert v["battery_voltage"] == pytest.approx(498.0) and v["battery_soh"] == pytest.approx(99.0)
    assert v["battery_temperature"] == pytest.approx(-2.5) and v["battery_charge_wh"] == 432100


async def test_solinteg_battery_details():
    hr = {30254: 4012, 30255: 123, 30256: 1, 33000: 5000, 33001: 9750, 33003: 215, 33013: 3345, 33015: 3301}
    v = await drv("solinteg_hybrid", holding=hr).read()
    assert v["battery_voltage"] == pytest.approx(401.2) and v["battery_current"] == pytest.approx(12.3)
    assert v["battery_soh"] == pytest.approx(97.5) and v["battery_temperature"] == pytest.approx(21.5)
    assert v["battery_cell_v_max"] == pytest.approx(3.345) and v["battery_cell_v_min"] == pytest.approx(3.301)


class UnitConn(FakeConn):
    """Je Slave-Adresse eigene Register; protokolliert Funktionscodes."""
    def __init__(self, units):
        super().__init__()
        self.units, self.fcs = units, set()

    async def read(self, address, count, unit, fc="holding"):
        self.fcs.add(fc)
        regs = self.units.get(unit, {})
        return [regs.get(a, 0) for a in range(address, address + count)]


async def test_sigenergy_input_registers_plant_and_inverter():
    plant, inv = {}, {}
    put(plant, 30005, -2500, "i32")          # Einspeisung 2,5 kW
    put(plant, 30035, 6000, "i32")
    put(plant, 30037, 3200, "i32")           # lädt 3,2 kW
    plant[30014] = 655
    plant[30087] = 985
    put(plant, 30083, 1600, "u32")           # 16,00 kWh
    put(plant, 30200, 123456, "u64")         # 1234,56 kWh
    put(plant, 30216, 5000, "u64")
    inv[30603] = 231
    inv[30622], inv[30623] = 3412, 3398
    conn = UnitConn({247: plant, 1: inv})
    d = ProfileDriver(conn, 247, {}, load_profile(find_profile("sigenergy")))
    v = await d.read()
    assert conn.fcs == {"input"}                           # 30xxx nur mit Funktionscode 0x04
    assert v["grid_power"] == -2500 and v["pv_power"] == 6000 and v["battery_power"] == 3200
    assert v["battery_soc"] == pytest.approx(65.5) and v["battery_soh"] == pytest.approx(98.5)
    assert v["battery_capacity_wh"] == 16000 and v["battery_charge_wh"] == 1234560 and v["energy_import_wh"] == 50000
    assert v["battery_temperature"] == pytest.approx(23.1) and v["battery_cell_v_max"] == pytest.approx(3.412)
    await d.control("battery_power", {"watts": -1500})
    w = {a: (vals, fc) for a, vals, fc in conn.writes}
    assert w[40034][0] == [0, 1500] and w[40032][0] == [0, 0] and w[40031] == ([6], 6) and w[40029] == ([1], 6)
    conn.writes.clear()
    await d.control("battery_power", None)
    assert conn.writes == [(40029, [0], 6)]
