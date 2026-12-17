"""Anlagen-Simulator zum Testen des EMS ohne echte Hardware.

Ein Modbus-TCP-Server (eigene Minimal-Implementierung FC3/4/6/16) mit drei Geräten:
  Unit 1: SunSpec-PV-Wechselrichter 10 kW (Modelle 1, 103, 120, 123) – Treiber "sunspec"
  Unit 2: Hybrid-WR 8 kW mit 10-kWh-Batterie                       – Profil  "sim_hybrid"
  Unit 3: Netzzähler (SDM630-Registerlayout, Float32)                – Profil  "eastron_sdm630"

Physik (vereinfacht): Netz = Verbrauch - WR1 - Hybrid-AC; Hybrid-AC = PV2 - Batterie(+laden).

Start:  python -m sim.simulator --port 5020
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import math
import struct
import time

log = logging.getLogger("sim")


# --------------------------------------------------------------------------- Modbus-TCP-Server
class RegisterBank:
    def __init__(self):
        self.hr: dict[int, int] = {}
        self.ir: dict[int, int] = {}

    def get(self, table: dict, addr: int, count: int) -> list[int]:
        return [table.get(a, 0) & 0xFFFF for a in range(addr, addr + count)]


class ModbusTcpServer:
    def __init__(self, units: dict[int, RegisterBank], on_write=None):
        self.units = units
        self.on_write = on_write

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while True:
                hdr = await reader.readexactly(7)
                tid, pid, length, unit = struct.unpack(">HHHB", hdr)
                pdu = await reader.readexactly(length - 1)
                resp = self.process(unit, pdu)
                writer.write(struct.pack(">HHHB", tid, pid, len(resp) + 1, unit) + resp)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def process(self, unit: int, pdu: bytes) -> bytes:
        fc = pdu[0]
        bank = self.units.get(unit)
        if bank is None:
            return bytes([fc | 0x80, 0x0B])  # Gateway target failed
        try:
            if fc in (3, 4):
                addr, count = struct.unpack(">HH", pdu[1:5])
                table = bank.hr if fc == 3 else bank.ir
                regs = bank.get(table, addr, count)
                return bytes([fc, count * 2]) + struct.pack(f">{count}H", *regs)
            if fc == 6:
                addr, val = struct.unpack(">HH", pdu[1:5])
                bank.hr[addr] = val
                self._written(unit, addr, 1)
                return pdu[:5]
            if fc == 16:
                addr, count, _ = struct.unpack(">HHB", pdu[1:6])
                vals = struct.unpack(f">{count}H", pdu[6:6 + count * 2])
                for i, v in enumerate(vals):
                    bank.hr[addr + i] = v
                self._written(unit, addr, count)
                return pdu[:5]
        except Exception:
            return bytes([fc | 0x80, 0x03])
        return bytes([fc | 0x80, 0x01])

    def _written(self, unit, addr, count):
        if self.on_write:
            self.on_write(unit, addr, count)


# --------------------------------------------------------------------------- Hilfen
def put(table: dict, addr: int, regs: list[int]):
    for i, r in enumerate(regs):
        table[addr + i] = r & 0xFFFF


def s16(v):
    return int(round(v)) & 0xFFFF


def f32(v):
    raw = struct.pack(">f", float(v))
    return [int.from_bytes(raw[0:2], "big"), int.from_bytes(raw[2:4], "big")]


def to_signed(v):
    return v - 0x10000 if v > 0x7FFF else v


def text(s, n):
    b = s.encode().ljust(n * 2, b"\0")
    return [int.from_bytes(b[i:i + 2], "big") for i in range(0, n * 2, 2)]


# --------------------------------------------------------------------------- Anlage
class Plant:
    SS = 40000  # SunSpec-Basis

    def __init__(self, pv1_peak=9500, pv2_peak=7000, load_base=1500, soc=50.0, speed=1.0):
        self.inv = RegisterBank()      # Unit 1 SunSpec
        self.hyb = RegisterBank()      # Unit 2
        self.meter = RegisterBank()    # Unit 3
        self.pv1_peak, self.pv2_peak, self.load_base = pv1_peak, pv2_peak, load_base
        self.soc = soc
        self.capacity_wh = 10000
        self.speed = speed
        self.t0 = time.monotonic()
        self.inv1_out = 0.0
        self.hyb_batt = 0.0
        self.grid = 0.0
        self._build_sunspec()
        put(self.hyb.hr, 4, [8000, 5000])   # Nennleistung, max. Batterieleistung
        put(self.hyb.hr, 10, [1000, 0, 0])  # PV-Grenze 100 %, Batteriemodus auto, Sollwert 0

    def _build_sunspec(self):
        hr, a = self.inv.hr, self.SS
        put(hr, a, [0x5375, 0x6E53]); a += 2
        put(hr, a, [1, 65]); put(hr, a + 2, text("EMS-Sim", 16) + text("SunSpec-PV-10k", 16)); a += 67
        self.m103 = a + 2
        put(hr, a, [103, 50]); a += 52
        self.m120 = a + 2
        put(hr, a, [120, 26]); put(hr, a + 2, [4, 10000, 0]); a += 28
        self.m123 = a + 2
        put(hr, a, [123, 24]); a += 26
        put(hr, self.m123 + 3, [100])         # WMaxLimPct = 100 %
        put(hr, self.m123 + 21, [0])          # WMaxLimPct_SF = 0
        put(hr, a, [0xFFFF, 0])

    def step(self, dt: float):
        t = (time.monotonic() - self.t0) * self.speed
        sun = 0.85 + 0.15 * math.sin(t / 40)
        pv1_avail = self.pv1_peak * sun
        pv2_avail = self.pv2_peak * (0.8 + 0.2 * math.sin(t / 25 + 1))
        load = self.load_base + 800 * (1 + math.sin(t / 15)) / 2

        # WR1 (SunSpec): WMaxLim_Ena / WMaxLimPct
        ena = self.inv.hr.get(self.m123 + 7, 0)
        pct = self.inv.hr.get(self.m123 + 3, 100)
        limit = 10000 * pct / 100 if ena == 1 else 10000
        self.inv1_out += (min(pv1_avail, limit) - self.inv1_out) * min(1, dt * 3)  # träge Reaktion

        # Hybrid
        pct2 = self.hyb.hr.get(10, 1000) / 1000
        pv2 = min(pv2_avail, 8000 * pct2)
        mode = self.hyb.hr.get(11, 0)
        sp = to_signed(self.hyb.hr.get(12, 0)) if mode == 1 else 0
        sp = max(-5000, min(5000, sp))
        if (sp > 0 and self.soc >= 100) or (sp < 0 and self.soc <= 0):
            sp = 0
        self.hyb_batt += (sp - self.hyb_batt) * min(1, dt * 3)
        self.soc = max(0, min(100, self.soc + self.hyb_batt * dt * self.speed / 3600 / self.capacity_wh * 100))
        hyb_ac = pv2 - self.hyb_batt

        self.grid = load - self.inv1_out - hyb_ac

        # Register aktualisieren
        m = self.m103
        put(self.inv.hr, m + 12, [s16(self.inv1_out), 0])     # W, W_SF=0
        put(self.inv.hr, m + 29, [s16(pv1_avail if ena != 1 else self.inv1_out * 1.03), 0])  # DCW
        put(self.hyb.hr, 0, [s16(pv2), s16(hyb_ac), s16(self.hyb_batt), s16(self.soc * 10)])
        put(self.meter.ir, 52, f32(self.grid))
        self.load = load


async def serve(port: int, plant: Plant, host="0.0.0.0"):
    server = ModbusTcpServer({1: plant.inv, 2: plant.hyb, 3: plant.meter})
    srv = await asyncio.start_server(server.handle, host, port)
    log.info("Simulator lauscht auf %s:%s", host, port)

    async def physics():
        last = time.monotonic()
        n = 0
        while True:
            await asyncio.sleep(0.2)
            now = time.monotonic()
            plant.step(now - last)
            last = now
            n += 1
            if n % 25 == 0:
                log.info("Last %5.0f W | WR1 %5.0f W | Hybrid-Batt %+6.0f W SOC %5.1f %% | Netz %+6.0f W",
                         plant.load, plant.inv1_out, plant.hyb_batt, plant.soc, plant.grid)

    task = asyncio.create_task(physics())
    return srv, task


def main():
    ap = argparse.ArgumentParser(description="EMS-Anlagensimulator")
    ap.add_argument("--port", type=int, default=5020)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")

    async def run():
        srv, task = await serve(args.port, Plant(), args.host)
        async with srv:
            await srv.serve_forever()

    asyncio.run(run())


if __name__ == "__main__":
    main()
