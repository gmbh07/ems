"""Anlagen-Simulator zum Testen des EMS ohne echte Hardware.

Ein Modbus-TCP-Server (eigene Minimal-Implementierung FC3/4/6/16) mit diesen Geräten:
  Unit 1: SunSpec-PV-Wechselrichter 10 kW (Modelle 1, 103, 120, 123) – Treiber "sunspec"
  Unit 2: Hybrid-WR 8 kW mit 10-kWh-Batterie                       – Profil  "sim_hybrid"
  Unit 3: Netzzähler (SDM630-Registerlayout, Float32)                – Profil  "eastron_sdm630"
  Unit 4: Wallbox 11 kW mit 1p/3p-Umschaltung, Auto angesteckt       – Profil  "sim_wallbox"
  Unit 5: Heizstab 3,5 kW (Registerlayout Fronius Ohmpilot)          – Profil  "fronius_ohmpilot"
  Unit 6: Unterzähler Garage (Registerlayout Siemens PAC2200)        – Profil  "siemens_pac2200"

Physik (vereinfacht): Netz = Verbrauch + Wallbox + Heizstab - WR1 - Hybrid-AC;
Hybrid-AC = PV2 - Batterie(+laden). Der Unterzähler misst Wallbox + Heizstab.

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


def u32(v):
    v = int(v) & 0xFFFFFFFF
    return [v >> 16, v & 0xFFFF]


def i32(regs):
    v = (regs[0] << 16) | regs[1]
    return v - 0x100000000 if v & 0x80000000 else v


def u64(v):
    v = int(v) & 0xFFFFFFFFFFFFFFFF
    return [(v >> 48) & 0xFFFF, (v >> 32) & 0xFFFF, (v >> 16) & 0xFFFF, v & 0xFFFF]


def f64(v):
    raw = struct.pack(">d", float(v))
    return [int.from_bytes(raw[i:i + 2], "big") for i in range(0, 8, 2)]


def text(s, n):
    b = s.encode().ljust(n * 2, b"\0")
    return [int.from_bytes(b[i:i + 2], "big") for i in range(0, n * 2, 2)]


# --------------------------------------------------------------------------- Anlage
class Plant:
    SS = 40000  # SunSpec-Basis

    def __init__(self, pv1_peak=9500, pv2_peak=7000, load_base=1500, soc=50.0, speed=1.0, car=True):
        self.inv = RegisterBank()      # Unit 1 SunSpec
        self.hyb = RegisterBank()      # Unit 2
        self.meter = RegisterBank()    # Unit 3
        self.wb = RegisterBank()       # Unit 4
        self.heater = RegisterBank()   # Unit 5
        self.sub = RegisterBank()      # Unit 6
        self.pv1_peak, self.pv2_peak, self.load_base = pv1_peak, pv2_peak, load_base
        self.soc = soc
        self.capacity_wh = 10000
        self.speed = speed
        self.car = car                 # Fahrzeug an der Wallbox angesteckt
        self.car_max_a = 16.0          # so viel nimmt das Auto höchstens (weniger als die Wallbox freigibt)
        self.t0 = time.monotonic()
        self.inv1_out = 0.0
        self.hyb_batt = 0.0
        self.grid = 0.0
        self.load = load_base
        self.wb_power = 0.0
        self.wb_energy = 0.0
        self.car_soc = 35.0
        self.heater_power = 0.0
        self.heater_energy = 0.0
        self.water_temp = 45.0
        self.imp_wh = 0.0
        self.exp_wh = 0.0
        self._build_sunspec()
        put(self.wb.hr, 0, [1, 0, 3, 160, 1, 3])          # verbunden, 0 W, 3 Phasen, 16 A, frei
        put(self.heater.hr, 40009, text("Ohmpilot", 10))
        put(self.heater.hr, 40408, u32(3500))
        put(self.heater.hr, 40446, [800])                 # Tmax 80 °C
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

        # Wallbox: Auto lädt, solange freigegeben und nicht voll
        wb = self.wb.hr
        phases = 1 if wb.get(5, 3) == 1 else 3
        amps = wb.get(3, 160) / 10
        enabled = self.car and wb.get(4, 1) == 1 and amps >= 6 and self.car_soc < 100
        target = 230 * phases * min(amps, 16, self.car_max_a) if enabled else 0.0
        self.wb_power += (target - self.wb_power) * min(1, dt * 2)
        if self.wb_power < 50 and not enabled:
            self.wb_power = 0.0
        self.car_soc = min(100.0, self.car_soc + self.wb_power * dt * self.speed / 3600 / 60000 * 100)
        self.wb_energy += self.wb_power * dt * self.speed / 3600
        cur = self.wb_power / 230 / phases
        put(wb, 0, [(2 if self.wb_power > 100 else 1) if self.car else 0, s16(self.wb_power), phases])
        put(wb, 6, u32(self.wb_energy) + [s16(cur * 10), s16(cur * 10 if phases == 3 else 0),
                                          s16(cur * 10 if phases == 3 else 0)])

        # Heizstab (Ohmpilot-Layout): Vorgabe in 40599 (W), stufenlos bis 3,5 kW, Abschaltung bei Tmax
        sp_h = max(0, min(3500, i32([self.heater.hr.get(40599, 0), self.heater.hr.get(40600, 0)])))
        if self.water_temp >= 80:
            sp_h = 0
        self.heater_power += (sp_h - self.heater_power) * min(1, dt * 3)
        self.heater_energy += self.heater_power * dt * self.speed / 3600
        # 300-l-Speicher: ~0,35 Wh pro Liter und Kelvin, Wärmeverlust ~ 0,02 K/min
        self.water_temp += (self.heater_power * dt * self.speed / 3600) / (300 * 1.16) \
            - 0.02 / 60 * dt * self.speed
        h = self.heater.hr
        put(h, 40799, [4 if self.heater_power > 50 else 1])
        put(h, 40800, u32(self.heater_power) + [0, 0] + u64(self.heater_energy) + [s16(self.water_temp * 10)])

        self.grid = load + self.wb_power + self.heater_power - self.inv1_out - hyb_ac
        if self.grid > 0:
            self.imp_wh += self.grid * dt * self.speed / 3600
        else:
            self.exp_wh -= self.grid * dt * self.speed / 3600

        # Unterzähler Garage (PAC2200: Input-Register Float32/Float64)
        sub_p = self.wb_power + self.heater_power
        si = self.sub.ir
        put(si, 1, f32(230.1) + f32(229.4) + f32(231.0))
        i_heat = self.heater_power / 230
        put(si, 13, f32(cur + i_heat) + f32(cur if phases == 3 else 0) + f32(cur if phases == 3 else 0))
        put(si, 25, f32(cur * 230 + self.heater_power) + f32(cur * 230 if phases == 3 else 0)
            + f32(cur * 230 if phases == 3 else 0))
        put(si, 65, f32(sub_p))
        put(si, 801, f64(self.wb_energy + self.heater_energy))
        put(si, 809, f64(0))

        # Register aktualisieren
        m = self.m103
        put(self.inv.hr, m + 12, [s16(self.inv1_out), 0])     # W, W_SF=0
        put(self.inv.hr, m + 31, [s16(30 + self.inv1_out / 400)])   # Kühlkörpertemperatur
        put(self.inv.hr, m + 35, [0])                               # Tmp_SF
        put(self.inv.hr, m + 29, [s16(pv1_avail if ena != 1 else self.inv1_out * 1.03), 0])  # DCW
        put(self.hyb.hr, 0, [s16(pv2), s16(hyb_ac), s16(self.hyb_batt), s16(self.soc * 10)])
        # Speicherdetails (Register 20-25): Spannung 0,1 V, Strom 0,1 A (+ = Laden), Temperatur 0,1 °C, SOH %, Zähler Wh/100
        volt = 480 + self.soc * 0.4
        self.batt_e_chg = getattr(self, "batt_e_chg", 2_500_000.0) + max(self.hyb_batt, 0) * dt * self.speed / 3600
        self.batt_e_dis = getattr(self, "batt_e_dis", 2_300_000.0) + max(-self.hyb_batt, 0) * dt * self.speed / 3600
        put(self.hyb.hr, 20, [s16(volt * 10), s16(self.hyb_batt / volt * 10), s16(220 + abs(self.hyb_batt) / 500),
                              97, int(self.batt_e_chg / 100) & 0xFFFF, int(self.batt_e_dis / 100) & 0xFFFF])
        put(self.meter.ir, 52, f32(self.grid))
        put(self.meter.ir, 72, f32(self.imp_wh / 1000) + f32(self.exp_wh / 1000))
        self.load = load


async def serve(port: int, plant: Plant, host="0.0.0.0", quiet: bool = False):
    server = ModbusTcpServer({1: plant.inv, 2: plant.hyb, 3: plant.meter, 4: plant.wb, 5: plant.heater,
                              6: plant.sub})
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
            if n % 25 == 0 and not quiet:
                log.info("Last %5.0f W | WR1 %5.0f W | Batt %+6.0f W SOC %5.1f %% | WB %5.0f W | "
                         "Heizstab %5.0f W | Netz %+6.0f W", plant.load, plant.inv1_out, plant.hyb_batt,
                         plant.soc, plant.wb_power, plant.heater_power, plant.grid)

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
