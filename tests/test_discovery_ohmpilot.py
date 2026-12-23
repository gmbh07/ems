"""Ohmpilot in der Gerätesuche: antwortet nur auf seine Unit-ID, nimmt nur eine Verbindung an und gibt sie verzögert frei."""
import asyncio
import struct
import time

import pytest

from ems import discovery as disc
from ems.discovery import Discovery
from ems.modbus import ModbusConnection


class FakeOhmpilot:
    """Modbus TCP: Unit 1 mit Kennung ab 40009; andere Unit-IDs und die ersten Anfragen bleiben ohne Antwort."""

    def __init__(self, silent=0, busy_s=0.0):
        self.silent, self.busy_s, self.busy_until, self.client = silent, busy_s, 0.0, False
        self.asked: list[tuple[int, int]] = []

    async def __call__(self, r, w):
        if self.client or time.monotonic() < self.busy_until:
            w.close()
            return
        self.client = True
        try:
            while True:
                tid, _, _ln, unit, fc, addr, n = struct.unpack(">HHHBBHH", await r.readexactly(12))
                self.asked.append((unit, addr))
                if unit != 1:
                    continue
                if self.silent:
                    self.silent -= 1
                    continue
                if fc == 3 and addr == 40009 and n == 10:
                    body = b"OhmPilot".ljust(20, b"\0")
                    pdu = bytes([1, 3, 20]) + body
                else:
                    pdu = bytes([1, fc | 0x80, 2])
                w.write(struct.pack(">HHH", tid, 0, len(pdu)) + pdu)
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.client, self.busy_until = False, time.monotonic() + self.busy_s
            w.close()


@pytest.mark.parametrize("silent,busy", [(0, 0.0), (1, 0.4)])
async def test_ohmpilot_found_quickly(silent, busy):
    dev = FakeOhmpilot(silent, busy)
    srv = await asyncio.start_server(dev, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    d, conn = Discovery(), ModbusConnection("127.0.0.1", port, timeout=1.5)
    t0 = time.monotonic()
    try:
        await d._modbus("127.0.0.1", port, conn=conn)
    finally:
        await conn.close()
        srv.close()
    assert [(r["driver"], r["unit_id"], r["kind"]) for r in d.results] == [("fronius_ohmpilot", 1, "heater")]
    assert {u for u, _ in dev.asked} == {1}                  # keine Anfragen an fremde Unit-IDs mehr
    assert time.monotonic() - t0 < 8


async def test_slow_modbus_port_gets_second_try(monkeypatch):
    """WLAN-Geräte antworten beim ersten Mal oft zu spät: Modbus-Ports ein zweites Mal mit längerer Wartezeit prüfen."""
    calls = []

    async def port_open(host, port, timeout):
        calls.append((port, timeout))
        return port == 502 and timeout > 1
    monkeypatch.setattr(disc, "_port_open", port_open)
    d = Discovery()
    seen = []

    async def modbus(host, port, conn=None):
        seen.append((host, port))
    monkeypatch.setattr(d, "_modbus", modbus)
    await d._run(["192.0.2.1"], [])
    assert seen == [("192.0.2.1", 502)] and d.error is None
    assert [p for p, t in calls if t > 1] == [502]
