"""Kompatibilitätsprüfung und KEBA P40."""
import pytest

from ems import compat
from ems.config import DeviceConfig
from ems.device import Device
from ems.drivers import create_driver
from ems.drivers.profile_driver import ProfileDriver, find_profile, load_profile
from ems.modbus import ModbusError, decode, encode


class Keba:
    """Wie das Gerät: nur einzelne Register (höchstens 2 Worte), unbekannte Adressen werden abgelehnt."""
    name = "keba"

    def __init__(self, **over):
        self.regs = {1000: 3, 1004: 7, 1006: 0, 1008: 10000, 1010: 10000, 1012: 10000, 1016: 4113311, 1018: 10201, 1020: 6900000,
                     1036: 50000, 1040: 230, 1042: 230, 1044: 230, 1100: 10000, 1110: 16000, 1200: 0, 1502: 20000,
                     1550: 0, 1552: 3, 1600: 6000, 1602: 0}
        self.regs.update({int(k[1:]): v for k, v in over.items()})
        self.writes, self.reads = [], []

    async def read(self, address, count, unit, fc="holding"):
        self.reads.append(address)
        if count != 2 or self.regs.get(address) is None:
            raise ModbusError("Illegal Data Address")
        return encode(self.regs[address], "u32")

    async def write(self, address, values, unit, fc=16):
        self.writes.append((address, decode(values, "u16"), fc))


def device(conn, profile="keba_p40"):
    drv = ProfileDriver(conn, 255, {}, load_profile(find_profile(profile)))
    return Device(DeviceConfig(id="wb", driver=profile, host="192.0.2.5"), drv)


async def check(conn, profile="keba_p40"):
    d = device(conn, profile)
    await d.poll()
    r = compat.report(d, "Modbus einschalten")
    assert conn.writes == []                      # Prüfung liest nur
    return d, r, {i["label"]: i for i in r["items"]}


async def test_p40_values_and_ok():
    d, r, items = await check(Keba())
    v = d.state.values
    assert (v["status"], v["power"], v["energy_total_wh"], v["session_energy_wh"], v["phases"]) == (2, 6900, 5000, 2000, 3)
    assert r["result"] == "ok" and "16-A" in items["Modell"]["text"]
    assert items["Softwarestand"]["text"] == "1.2.1" and "3-phasig" in items["Phasenumschaltung 1/3"]["text"]
    assert d.driver.supports_phase_switch and items["Ausfallsicherung"]["state"] == "info"


async def test_p40_old_software_and_missing_features():
    d, r, items = await check(Keba(r1018=10100, r1016=4212011, r1552=None, r1550=None))
    assert d.state.values["energy_total_wh"] == 50000            # vor 1.2.1 in Wh
    assert r["result"] == "warn" and items["Energiezähler"]["state"] == "warn"
    assert not d.driver.supports_phase_switch


async def test_wrong_model_suggests_profile():
    _, r, items = await check(Keba(), "keba_p30")
    assert r["result"] == "fail" and items["Modell"]["suggest"] == "keba_p40"
    _, r, items = await check(Keba(r1016=304011))
    assert r["result"] == "fail" and items["Modell"]["suggest"] == "keba_p30"
    assert (await check(Keba(r1016=304011), "keba_p30"))[1]["result"] == "ok"


async def test_p40_pause_never_disables_station():
    conn = Keba()
    d = device(conn)
    await d.poll()
    await d.driver.control("charge", {"enabled": True, "amps": 10, "phases": 1})
    assert conn.writes == [(5050, 3, 6), (5052, 0, 6), (5004, 10000, 6)]
    conn.writes.clear()
    await d.driver.control("charge", {"enabled": True, "amps": 12, "phases": 3})      # schon dreiphasig: nicht umschalten
    assert (5052, 1, 6) not in conn.writes
    conn.writes.clear()
    await d.driver.control("charge", {"enabled": False, "amps": 6, "phases": 0})
    await d.driver.control("charge", None)
    assert conn.writes == [(5004, 0, 6), (5004, 16000, 6)]
    fixed = Keba(r1016=4212311)                                   # ohne eingebaute Umschaltung
    d = device(fixed)
    await d.poll()
    await d.driver.control("charge", {"enabled": True, "amps": 40, "phases": 1})
    assert fixed.writes == [(5004, 32000, 6)]


async def test_slow_points_are_cached():
    conn = Keba()
    d = device(conn)
    await d.poll()
    conn.reads.clear()
    await d.poll()
    assert 1016 not in conn.reads and 1020 in conn.reads
    assert d.driver.last["product"] == 4113311


async def test_offline_is_not_incompatible():
    d = Device(DeviceConfig(id="x", driver="keba_p40", host="127.0.0.1", port=1), device(Keba(r1000=None)).driver)
    await d.poll()
    r = compat.report(d, "Modbus einschalten")
    assert r["result"] == "unknown" and r["items"][1]["text"] == "Modbus einschalten"


@pytest.mark.parametrize("product,p30,p40", [(304011, True, False), (4212311, False, True), (7, False, False)])
async def test_discovery_separates_models(product, p30, p40):
    from ems.discovery import Discovery
    conn = Keba(r1016=product)
    for pid, want in (("keba_p30", p30), ("keba_p40", p40)):
        probe = load_profile(find_profile(pid))["discovery"][0]
        assert await Discovery._profile_probe(conn, 255, probe) is want


def test_driver_from_catalog():
    assert create_driver(DeviceConfig(id="k", driver="keba_p40", host="192.0.2.5"), type("P", (), {"get": lambda *a, **k: None})()).unit_id == 255
