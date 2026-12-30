"""Modbus-Scanner und eigene Profile."""
import asyncio

import pytest
import yaml

from ems.modbus import ModbusConnection, ModbusError, ModbusUnreachable
from ems.modbus_scan import (ModbusScanner, _illegal, build_profile, delete_profile, get_profile, list_custom,
                             parse_units, save_profile)
from sim.simulator import ModbusTcpServer, RegisterBank, f32, put

PORT = 5338


class StrictBank(RegisterBank):
    """Nur belegte Register sind lesbar, sonst Modbus-Ausnahme (wie bei echten Geräten)."""

    def get(self, table, addr, count):
        if any(a not in table for a in range(addr, addr + count)):
            raise KeyError(addr)
        return super().get(table, addr, count)


def test_parse_units():
    assert parse_units("1, 3-5 247") == [1, 3, 4, 5, 247]
    with pytest.raises(ValueError):
        parse_units("1-x")
    with pytest.raises(ValueError):
        parse_units("0-200")


async def test_illegal_uses_the_exception_code():
    """Der Ausnahmecode kommt aus der Antwort, nicht aus ihrem Text: den ändert pymodbus von Version zu Version."""
    srv = await asyncio.start_server(ModbusTcpServer({1: StrictBank()}).handle, "127.0.0.1", PORT)
    conn = ModbusConnection("127.0.0.1", PORT, timeout=1)
    try:
        with pytest.raises(ModbusError) as e:
            await conn.read(5, 2, 1)
        assert isinstance(e.value.code, int) and _illegal(e.value)
    finally:
        await conn.close()
        srv.close()
        await srv.wait_closed()
    for code, illegal in ((1, True), (2, True), (10, False), (11, False), (None, False)):
        exc = ModbusError("x")
        exc.code = code
        assert _illegal(exc) is illegal
    assert not _illegal(ModbusUnreachable("keine Antwort"))


async def _wait(sc):
    for _ in range(400):
        if not sc.running:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Scan endet nicht")


async def test_scan_finds_registers_and_changes():
    bank = StrictBank()
    put(bank.hr, 100, [1, 2, 3])
    put(bank.hr, 117, [0x5348, 0x454C, 0x4C59])      # "SHELLY" – Text
    put(bank.ir, 5, [0x1111, 0x1337])                 # smart1-Kennung → wird erkannt
    put(bank.ir, 20000, f32(1234.5))
    srv = await asyncio.start_server(ModbusTcpServer({1: bank}).handle, "127.0.0.1", PORT)
    try:
        sc = ModbusScanner()
        sc.start({"host": "127.0.0.1", "port": PORT, "units": "1, 9",
                  "ranges": [{"fc": "holding", "start": 90, "end": 130}, {"fc": "input", "start": 0, "end": 10},
                             {"fc": "input", "start": 20000, "end": 20003}],
                  "block": 32, "thorough": True, "identify": True, "timeout_s": 1})
        await _wait(sc)
        assert sc.error is None
        got = {(r["unit"], r["fc"], r["addr"]): r["value"] for r in sc.results()}
        assert got[(1, "holding", 100)] == 1 and got[(1, "holding", 102)] == 3
        assert (1, "holding", 103) not in got and got[(1, "holding", 119)] == 0x4C59
        assert got[(1, "input", 6)] == 0x1337 and (1, "input", 20000) in got
        assert not any(k[0] == 9 for k in got)                       # Unit 9 antwortet nicht
        assert any("Unit 9" in line and "keine Antwort" in line for line in sc.log), sc.log
        assert any(r["driver"] == "smart1_local" for r in sc.identified)
        bank.hr[101] = 42                                            # Messwert ändert sich
        sc.refresh()
        await _wait(sc)
        r101 = next(r for r in sc.results() if r["addr"] == 101 and r["fc"] == "holding")
        assert r101["value"] == 42 and r101["first"] == 2 and r101["changes"] == 1
        with pytest.raises(ValueError):
            sc.start({"host": "127.0.0.1", "units": "1", "ranges": [{"fc": "holding", "start": 5, "end": 1}]})
    finally:
        srv.close()
        await srv.wait_closed()


def test_build_save_and_load_custom_profile(tmp_path):
    body = {"name": "Mein Zähler", "vendor": "Test", "kind": "meter", "unit_id": 3, "port": 502,
            "word_order": "big",
            "points": [{"key": "p_total", "addr": 20000, "fc": "input", "type": "f32", "label": "Leistung",
                        "uom": "W"},
                       {"key": "e_imp", "addr": 100, "type": "u32", "scale": "0,1", "word_order": "little"},
                       {"key": "name", "addr": 117, "type": "str", "count": 3}],
            "values": {"power": "-p_total", "energy_import_wh": "e_imp", "grid_power": ""}}
    pid, prof = build_profile(body)
    assert pid == "eigen_mein_zaehler"
    assert prof["points"]["e_imp"] == {"addr": 100, "type": "u32", "scale": 0.1, "word_order": "little",
                                       "optional": True}
    assert prof["points"]["p_total"]["fc"] == "input" and prof["values"] == {"power": "-p_total",
                                                                             "energy_import_wh": "e_imp"}
    path = save_profile(tmp_path, pid, prof)
    assert yaml.safe_load(path.read_text())["defaults"]["unit_id"] == 3
    assert [p["id"] for p in list_custom(tmp_path)] == [pid]
    assert get_profile(pid, [str(tmp_path)])["custom"] is True
    for bad in ({**body, "values": {"power": "unbekannt * 2"}}, {**body, "kind": "x"},
                {**body, "points": [{"key": "Max", "addr": 1}]}, {**body, "points": [{"key": "a", "addr": 70000}]},
                {**body, "values": {"power": "__import__('os')"}}):
        with pytest.raises(ValueError):
            build_profile(bad)
    delete_profile(tmp_path, pid)
    assert list_custom(tmp_path) == []
    with pytest.raises(FileNotFoundError):
        delete_profile(tmp_path, "smart1_local")


async def test_custom_profile_reads_device(tmp_path):
    from ems.drivers.profile_driver import ProfileDriver, find_profile, load_profile
    from ems.modbus import ModbusConnection
    bank = StrictBank()
    put(bank.ir, 20000, f32(-500.0))
    pid, prof = build_profile({"name": "Scan Test", "kind": "meter", "unit_id": 1,
                               "points": [{"key": "p", "addr": 20000, "fc": "input", "type": "f32"}],
                               "values": {"power": "-p"}})
    save_profile(tmp_path, pid, prof)
    srv = await asyncio.start_server(ModbusTcpServer({1: bank}).handle, "127.0.0.1", PORT + 1)
    conn = ModbusConnection("127.0.0.1", PORT + 1, timeout=2)
    try:
        drv = ProfileDriver(conn, 1, {}, load_profile(find_profile(pid, [str(tmp_path)])))
        assert (await drv.read())["power"] == pytest.approx(500)
    finally:
        await conn.close()
        srv.close()
        await srv.wait_closed()
