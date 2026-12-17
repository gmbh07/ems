"""Solinteg MHT/MHS/Integ ONE (GEN3) – Registerkarte gegen simuliertes Gerät."""
import asyncio

import pytest

from ems.config import DeviceConfig
from ems.drivers import create_driver
from ems.modbus import ConnectionPool, decode
from sim.simulator import ModbusTcpServer, RegisterBank, put, s16, u32

PORT = 5331


def bank():
    b = RegisterBank()
    hr = b.hr
    put(hr, 10008, [(30 << 8) | 3])                       # MHT-Modell
    put(hr, 10105, [2])                                    # Netzbetrieb
    put(hr, 10994, u32(500) + u32(600) + u32(400) + u32(1500))   # Zähler (+ = Einspeisung): 1500 W
    put(hr, 11009, [2301, 52, 2312, 61, 2295, 48, 5001])  # U/I je Phase, Frequenz
    put(hr, 11016, u32(4200) + [0, 0] + u32(123456) + [0] * 6 + u32(6100) + [0, 0] + [s16(385)])
    put(hr, 30258, u32(-1800))                             # Batterie lädt mit 1800 W
    put(hr, 31102, u32(5000) + u32(2500))                  # 500 kWh eingespeist, 250 kWh bezogen
    put(hr, 33000, [6750])
    return b


@pytest.fixture
async def solinteg():
    b = bank()
    srv = await asyncio.start_server(ModbusTcpServer({255: b}).handle, "127.0.0.1", PORT)
    yield b
    srv.close()


async def test_solinteg_values_and_battery_control(solinteg):
    hr = solinteg.hr
    pool = ConnectionPool()
    try:
        d = create_driver(DeviceConfig(id="wr", driver="solinteg_hybrid", host="127.0.0.1", port=PORT), pool)
        await d.setup()
        assert d.kind == "hybrid" and "battery_power" in d.capabilities
        v = await d.read()
        assert v["grid_power"] == pytest.approx(-1500)       # Einspeisung negativ
        assert v["power_l2"] == pytest.approx(-600)
        assert v["battery_power"] == pytest.approx(1800)     # Laden positiv
        assert v["battery_soc"] == pytest.approx(67.5)
        assert v["pv_power"] == pytest.approx(6100)
        assert v["ac_power"] == pytest.approx(4200)
        assert v["temperature"] == pytest.approx(38.5)
        assert v["energy_total_wh"] == pytest.approx(12_345_600)
        assert v["energy_export_wh"] == pytest.approx(500_000)
        assert v["energy_import_wh"] == pytest.approx(250_000)
        assert v["voltage_l1"] == pytest.approx(230.1) and v["current_l2"] == pytest.approx(6.1)
        assert v["frequency"] == pytest.approx(50.01)
        assert v["status"] == 2

        await d.control("battery_power", {"watts": 2500})    # laden
        assert decode([hr[50207]], "i16") == -250
        assert decode([hr[50208]], "i16") == 3000 and decode([hr[50209]], "i16") == -3000
        assert hr[50000] == 771
        await d.control("battery_power", {"watts": -1200})   # entladen
        assert decode([hr[50207]], "i16") == 120
        await d.control("battery_power", None)               # freigeben
        assert hr[50000] == 257
    finally:
        await pool.close_all()
