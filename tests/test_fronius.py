"""Fronius Symo GEN24 Plus mit SunSpec-Modelltyp "float" (113 + 213; 120/123/124/160 bleiben int+SF)."""
import asyncio

import pytest

from ems.config import DeviceConfig
from ems.discovery import Discovery
from ems.drivers import catalog, create_driver
from ems.modbus import ConnectionPool, decode
from sim.simulator import ModbusTcpServer, RegisterBank, f32, put, s16, text

PORT = 5321


def gen24_banks():
    inv, meter = RegisterBank(), RegisterBank()
    # --- Wechselrichter, Unit 1
    hr, a = inv.hr, 40000
    put(hr, a, [0x5375, 0x6E53]); a += 2
    put(hr, a, [1, 65] + text("Fronius", 16) + text("Symo GEN24 10.0 Plus", 16)); a += 67
    m113 = a + 2
    put(hr, a, [113, 60]); a += 62
    put(hr, m113 + 0, f32(14.5) + f32(4.8) + f32(4.9) + f32(4.8))        # A, AphA-C
    put(hr, m113 + 14, f32(231.0) + f32(230.5) + f32(232.1))              # PhVphA-C
    put(hr, m113 + 20, f32(3350.0) + f32(50.01))                          # W, Hz
    put(hr, m113 + 26, f32(-1100.0) + f32(95.0))                          # VAr, PF (Prozent)
    put(hr, m113 + 30, f32(1_234_567.0))                                  # WH
    put(hr, m113 + 36, f32(5200.0) + f32(float("nan")))                   # DCW, TmpCab (Gen24: NaN)
    put(hr, m113 + 46, [4])                                               # St = MPPT
    m120 = a + 2
    put(hr, a, [120, 26]); a += 28
    put(hr, m120 + 1, [1000, 1])                                          # WRtg 1000 * 10^1 = 10 kW
    m123 = a + 2
    put(hr, a, [123, 24]); a += 26
    put(hr, m123 + 21, [s16(-2)])                                         # WMaxLimPct_SF = -2
    m124 = a + 2
    put(hr, a, [124, 24]); a += 26
    put(hr, m124 + 0, [10240])                                            # WChaMax (SF 0)
    put(hr, m124 + 6, [6450])                                             # ChaState 64.50 % (SF -2)
    put(hr, m124 + 8, [4990])                                             # InBatV 499,0 V
    put(hr, m124 + 16, [0, 0, 0, 0, s16(-2), 0, s16(-1), s16(-2)])        # SF: WChaMax, …, ChaState, StorAval, InBatV, InOutWRte
    m160 = a + 2
    n = 4
    put(hr, a, [160, 8 + 20 * n]); a += 10 + 20 * n
    put(hr, m160, [s16(-2), s16(-1), 0, 0, 0, 0, n])                      # DCA_SF=-2, DCV_SF=-1, DCW_SF=0, DCWH_SF=0, N
    for i, (label, w) in enumerate((("String 1", 3000), ("String 2", 2200), ("StCha 3", 1800), ("StDisCha 4", 0))):
        off = m160 + 8 + 20 * i
        put(hr, off, [i + 1] + text(label, 8))
        put(hr, off + 11, [w])
        if label.startswith("St"):                                        # Speichermodule: A, V, Wh, °C
            put(hr, off + 9, [3600 if w else 0, 5000])
            put(hr, off + 12, [1, 57920] if w else [0, 54321])            # acc32: 123456 bzw. 54321 Wh
            put(hr, off + 16, [25])
    put(hr, a, [0xFFFF, 0])
    # --- Smart Meter, Unit 200 (Modell 213 float)
    hr, a = meter.hr, 40000
    put(hr, a, [0x5375, 0x6E53]); a += 2
    put(hr, a, [1, 65] + text("Fronius", 16) + text("Smart Meter TS 65A-3", 16)); a += 67
    m213 = a + 2
    put(hr, a, [213, 124]); a += 126
    put(hr, m213 + 2, f32(-3.1) + f32(-2.9) + f32(-3.0))                  # AphA-C
    put(hr, m213 + 10, f32(230.0) + f32(231.0) + f32(229.0))              # PhVphA-C
    put(hr, m213 + 24, f32(50.0) + f32(-2100.0) + f32(-700.0) + f32(-650.0) + f32(-750.0))  # Hz, W, WphA-C
    put(hr, m213 + 42, f32(700.0))                                        # VAR
    put(hr, m213 + 50, f32(-0.95))                                        # PF
    put(hr, m213 + 58, f32(5_000_000.0))                                  # TotWhExp
    put(hr, m213 + 66, f32(3_000_000.0))                                  # TotWhImp
    put(hr, a, [0xFFFF, 0])
    return inv, meter, m123, m124


@pytest.fixture
async def gen24():
    inv, meter, m123, m124 = gen24_banks()
    srv = await asyncio.start_server(ModbusTcpServer({1: inv, 200: meter}).handle, "127.0.0.1", PORT)
    yield inv, m123, m124
    srv.close()


def test_catalog_has_fronius_entries():
    ids = {e["id"]: e for e in catalog()}
    assert ids["fronius_gen24"]["kind"] == "hybrid" and ids["fronius_gen24"]["unit_id"] == 1
    assert ids["fronius_symo"]["kind"] == "inverter"
    assert ids["fronius_smart_meter"]["unit_id"] == 200


async def test_gen24_float_inverter_and_meter(gen24):
    inv, m123, m124 = gen24
    pool = ConnectionPool()
    try:
        d = create_driver(DeviceConfig(id="wr", driver="fronius_gen24", host="127.0.0.1", port=PORT), pool)
        await d.setup()
        assert d.kind == "hybrid" and d.vendor == "Fronius" and "GEN24" in d.model
        assert {"pv_limit", "battery_power"} <= d.capabilities
        v = await d.read()
        assert v["ac_power"] == pytest.approx(3350)
        assert v["pv_power"] == pytest.approx(5200)              # aus Modell 160: nur PV-Strings
        assert v["battery_power"] == pytest.approx(1800)         # StCha - StDisCha
        assert v["battery_voltage"] == pytest.approx(500.0) and v["battery_current"] == pytest.approx(36.0)
        assert v["battery_charge_wh"] == 123456 and v["battery_discharge_wh"] == 54321
        assert v["battery_temperature"] == 25
        assert v["battery_soc"] == pytest.approx(64.5)
        assert v["rated_power"] == pytest.approx(10000)
        assert v["energy_total_wh"] == pytest.approx(1_234_567)
        assert v["frequency"] == pytest.approx(50.01, abs=1e-3)
        assert v["voltage_l2"] == pytest.approx(230.5) and v["current_l1"] == pytest.approx(4.8)
        assert v["reactive_power"] == pytest.approx(-1100) and v["power_factor"] == pytest.approx(95)
        assert v["temperature"] is None                          # NaN wird ignoriert

        await d.control("pv_limit", {"watts": 6000, "rated": 10000})
        assert inv.hr[m123 + 3] == 6000                          # 60.00 % bei SF -2
        assert inv.hr[m123 + 7] == 1
        await d.control("battery_power", {"watts": -5120})       # 50 % entladen
        assert decode([inv.hr[m124 + 11]], "i16") == -5000       # InWRte -50.00 %
        assert decode([inv.hr[m124 + 10]], "i16") == 5000        # OutWRte 50.00 %
        assert inv.hr[m124 + 3] == 3
        assert inv.hr.get(m124 + 15, 0) == 0                     # Netzladung nicht ungefragt freigeben

        m = create_driver(DeviceConfig(id="sm", driver="fronius_smart_meter", host="127.0.0.1", port=PORT), pool)
        await m.setup()
        assert m.kind == "meter"
        mv = await m.read()
        assert mv["power"] == pytest.approx(-2100)               # Einspeisung
        assert mv["reactive_power"] == pytest.approx(700) and mv["power_factor"] == pytest.approx(-0.95)
        assert mv["power_l3"] == pytest.approx(-750) and mv["voltage_l1"] == pytest.approx(230)
        assert mv["energy_import_wh"] == pytest.approx(3_000_000)
        assert mv["energy_export_wh"] == pytest.approx(5_000_000)
    finally:
        await pool.close_all()


async def test_discovery_maps_fronius(gen24):
    d = Discovery()
    d.start("127.0.0.1/32", [PORT])
    for _ in range(150):
        await asyncio.sleep(0.1)
        if not d.running:
            break
    found = {(r["unit_id"], r["driver"]) for r in d.results}
    assert (1, "fronius_gen24") in found
    assert (200, "fronius_smart_meter") in found


def submeter_bank(serial: str, watts: float):
    bank = RegisterBank()
    hr, a = bank.hr, 40000
    put(hr, a, [0x5375, 0x6E53]); a += 2
    put(hr, a, [1, 65] + text("Fronius", 16) + text("Smart Meter TS 65A-3", 16) + text("", 8) + text("1.0", 8)
        + text(serial, 16) + [1]); a += 67
    m213 = a + 2
    put(hr, a, [213, 124]); a += 126
    put(hr, m213 + 26, f32(watts))
    put(hr, a, [0xFFFF, 0])
    return bank


async def test_discovery_finds_fronius_submeters(monkeypatch):
    """Weitere Smart Meter am RS485-Bus des Wechselrichters (Unit 201 ff.) werden mit Einbauort gefunden."""
    import ems.discovery as disc

    async def locations(host):
        return {"SM-0201": 256, "SM-0202": 257}

    monkeypatch.setattr(disc, "fronius_meter_locations", locations)
    inv, meter, _, _ = gen24_banks()
    units = {1: inv, 200: meter, 201: submeter_bank("SM-0201", 850.0), 202: submeter_bank("SM-0202", 120.0)}
    srv = await asyncio.start_server(ModbusTcpServer(units).handle, "127.0.0.1", PORT + 1)
    try:
        d = Discovery()
        d.start("127.0.0.1/32", [PORT + 1])
        for _ in range(150):
            await asyncio.sleep(0.1)
            if not d.running:
                break
        by_unit = {r["unit_id"]: r for r in d.results}
        assert by_unit[1]["driver"] == "fronius_gen24"
        assert by_unit[200]["driver"] == "fronius_smart_meter"
        for u in (201, 202):
            assert by_unit[u]["driver"] == "fronius_smart_meter" and by_unit[u]["kind"] == "meter"
            assert "Unterzähler (Verbraucher)" in by_unit[u]["name"]
            assert f"SM-0{u}" in by_unit[u]["detail"]
        assert not any(r["unit_id"] in (203, 241) for r in d.results)

        pool = ConnectionPool()
        try:
            m = create_driver(DeviceConfig(id="eg", driver="fronius_smart_meter", host="127.0.0.1", port=PORT + 1,
                                           unit_id=201), pool)
            await m.setup()
            assert (await m.read())["power"] == pytest.approx(850)
        finally:
            await pool.close_all()
    finally:
        srv.close()


def test_solar_api_meter_locations():
    from ems.discovery import meter_locations
    data = {"0": {"Details": {"Serial": "A1", "Model": "Smart Meter TS 65A-3"}, "Meter_Location_Current": 0},
            "1": {"Details": {"Serial": "B2"}, "SMARTMETER_VALUE_LOCATION_U16": 258.0},
            "2": {"Details": {}, "Meter_Location_Current": 256}, "x": "kaputt"}
    assert meter_locations(data) == {"A1": 0, "B2": 258}
    assert meter_locations(None) == {}


async def test_submeter_reporting_consumption_as_negative_is_turned_once(tmp_path, monkeypatch):
    from ems.app import EmsApp
    from ems.config import Config
    raw = {"database": str(tmp_path / "ems.db")}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    try:
        ids = {}
        for name, role in (("Verbrauch", "sub"), ("Erzeuger", "sub"), ("Neu", "consumer"), ("Netz", "grid")):
            ids[name] = await app.add_device({"name": name, "driver": "fronius_smart_meter", "host": "127.0.0.1", "port": 9,
                                              "meter": {"role": role}})
        sid = {d.id: d.series_id for d in app.devices}
        wh = {f"dev:{sid[ids['Verbrauch']]}:export": 500.0, f"dev:{sid[ids['Verbrauch']]}:import": 1.0,
              f"dev:{sid[ids['Erzeuger']]}:import": 900.0, f"dev:{sid[ids['Netz']]}:export": 900.0}
        monkeypatch.setattr(app.recorder, "totals", lambda: wh)
        inv = lambda n: next(d for d in app.devices if d.id == ids[n]).cfg.invert_grid       # noqa: E731
        await app.fix_submeter_sign()
        assert [inv(n) for n in ids] == [True, False, False, False]
        assert app.db.get_device(ids["Verbrauch"])["config"]["invert_grid"] is True
        assert app.db.get_device(ids["Verbrauch"])["name"] == "Verbrauch"
        await app.update_device(ids["Verbrauch"], {**app.db.get_device(ids["Verbrauch"])["config"], "invert_grid": False})
        await app.fix_submeter_sign()                       # Entscheidung des Benutzers bleibt
        assert inv("Verbrauch") is False
        wh[f"dev:{sid[ids['Neu']]}:export"] = 30.0          # sobald genug gemessen ist
        await app.fix_submeter_sign()
        assert inv("Neu") is True
    finally:
        await app.stop()
