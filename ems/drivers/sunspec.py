"""SunSpec-Treiber mit automatischer Modellerkennung.

Unterstützt (sofern vom Gerät angeboten):
  1        Common (Hersteller, Modell, Seriennummer)
  101-103  Wechselrichter (Integer + Scale Factor)
  111-113  Wechselrichter (Float)
  120      Typenschild (Nennleistung)
  123      Immediate Controls (Wirkleistungsbegrenzung WMaxLimPct mit Revert-Timeout)
  124      Storage (SOC, Lade-/Entladesteuerung, Fronius-kompatibel)
  160      Multiple MPPT (PV-Strings; bei Fronius Gen24 auch Batterie-Lade-/Entlade-Module)
  201-204  Zähler (Integer + SF), 211-214 Zähler (Float)

Bei Fronius (Symo/Primo mit Datamanager, Symo/Primo GEN24 Plus) ist im Float-Modus nur das Wechselrichter-
und Zählermodell float; 120-124 und 160 bleiben int+SF – beides wird hier passend gelesen.

Typische Geräte: Fronius (Symo, Primo, Gen24, Smart Meter an Unit 200), SolarEdge,
SMA (Unit 126), Kostal Plenticore (Port 1502, Unit 71), KACO, ABB/FIMER, Huawei-SunSpec-Firmware.
"""
from __future__ import annotations

import logging
import time

from ..modbus import decode, encode
from .base import Driver

log = logging.getLogger(__name__)

SUNS = (0x5375, 0x6E53)
INVERTER_INT = (101, 102, 103)
INVERTER_FLOAT = (111, 112, 113)
METER_INT = (201, 202, 203, 204)
METER_FLOAT = (211, 212, 213, 214)


def _sf(v):
    if v is None:
        return None
    if v > 0x7FFF:   # vorzeichenbehaftet
        v -= 0x10000
    return v if -10 <= v <= 10 else None      # laut SunSpec nur −10…10; -0x8000 = nicht vorhanden


def _scaled(regs, off, sf_off, dtype="i16"):
    raw = decode(regs[off:off + (2 if dtype in ("u32", "i32", "acc32") else 1)], dtype)
    sf = _sf(regs[sf_off]) if sf_off is not None else 0
    if raw is None or sf is None:
        return None
    return raw * (10 ** sf)


class SunSpecDriver(Driver):
    vendor = "SunSpec"
    limit_is_ac = True          # WMaxLimPct begrenzt die Wirkleistung am AC-Ausgang

    def __init__(self, conn, unit_id, options=None):
        super().__init__(options)
        self.conn = conn
        self.unit_id = unit_id
        self.models: dict[int, tuple[int, int]] = {}  # id -> (Startadresse der Daten, Länge)
        self.base: int | None = None
        rv = self.options.get("revert_timeout_s")
        # Gerät hebt Vorgabe nach x s selbst auf; 0 = Vorgabe bleibt bis zur nächsten (ausfallsicher)
        self.revert_s = 300 if rv in (None, "") else max(0, min(65535, int(rv)))
        self.storage_wcha_max: float | None = None
        self._storage_sf: dict[str, int] = {}
        self._limit_sf: int = 0

    def limit_revert_s(self) -> int | None:
        return self.revert_s

    async def read_gridcode(self) -> dict | None:
        from ..gridcode import read_sunspec
        return await read_sunspec(self)

    async def setup(self):
        bases = [self.options["base"]] if "base" in self.options else [40000, 0, 50000]
        for base in bases:
            try:
                regs = await self.conn.read(base, 2, self.unit_id)
            except Exception:
                continue
            if tuple(regs) == SUNS:
                self.base = base
                break
        if self.base is None:
            raise RuntimeError("Kein SunSpec-Header ('SunS') gefunden")
        addr = self.base + 2
        for _ in range(64):
            mid, length = await self.conn.read(addr, 2, self.unit_id)
            if mid == 0xFFFF or length == 0:
                break
            self.models[mid] = (addr + 2, length)
            addr += 2 + length
        log.info("SunSpec %s unit %s: Modelle %s", self.conn.name, self.unit_id, sorted(self.models))

        if 1 in self.models:
            start, _ = self.models[1]
            regs = await self.conn.read(start, 32, self.unit_id)
            self.vendor = _string(regs[0:16]) or "SunSpec"
            self.model = _string(regs[16:32])

        has_inv = any(m in self.models for m in INVERTER_INT + INVERTER_FLOAT)
        has_meter = any(m in self.models for m in METER_INT + METER_FLOAT)
        if has_inv:
            self.kind = "hybrid" if 124 in self.models else "inverter"
        elif has_meter:
            self.kind = "meter"
        if 123 in self.models and self.options.get("pv_limit", True):
            start, length = self.models[123]
            regs = await self.conn.read(start, length, self.unit_id)
            self._limit_sf = _sf(regs[21]) or 0
            self.capabilities.add("pv_limit")
        if 124 in self.models and self.options.get("battery_control", True):
            self.capabilities.add("battery_power")

    async def read(self):
        out: dict[str, float | None] = {}
        inv = next((m for m in INVERTER_INT + INVERTER_FLOAT if m in self.models), None)
        if inv:
            start, length = self.models[inv]
            regs = await self.conn.read(start, min(length, 50), self.unit_id)
            if inv in INVERTER_INT:
                out["ac_power"] = _scaled(regs, 12, 13)
                wh = _scaled(regs, 22, 24, "acc32")
                out["energy_total_wh"] = wh
                out["pv_power"] = _scaled(regs, 29, 30)
                out["temperature"] = _scaled(regs, 31, 35) if len(regs) > 35 else None
                out["frequency"] = _scaled(regs, 14, 15, "u16")
                for i, ph in enumerate(("l1", "l2", "l3")):
                    out[f"current_{ph}"] = _scaled(regs, 1 + i, 4, "u16")
                    out[f"voltage_{ph}"] = _scaled(regs, 8 + i, 11, "u16")
                out["reactive_power"] = _scaled(regs, 18, 19)
                out["power_factor"] = _scaled(regs, 20, 21)
                out["status"] = None if len(regs) <= 36 or regs[36] == 0xFFFF else regs[36]
            else:
                out["ac_power"] = decode(regs[20:22], "f32")
                out["energy_total_wh"] = decode(regs[30:32], "f32")
                out["pv_power"] = decode(regs[36:38], "f32")
                out["temperature"] = decode(regs[38:40], "f32") if len(regs) >= 40 else None
                out["frequency"] = decode(regs[22:24], "f32")
                for i, ph in enumerate(("l1", "l2", "l3")):
                    out[f"current_{ph}"] = decode(regs[2 + 2 * i:4 + 2 * i], "f32")
                    out[f"voltage_{ph}"] = decode(regs[14 + 2 * i:16 + 2 * i], "f32")
                out["reactive_power"] = decode(regs[26:28], "f32")
                out["power_factor"] = decode(regs[28:30], "f32")
                out["status"] = None if len(regs) <= 46 or regs[46] == 0xFFFF else regs[46]

        if 120 in self.models:
            start, _ = self.models[120]
            regs = await self.conn.read(start, 3, self.unit_id)
            out["rated_power"] = _scaled(regs, 1, 2, "u16")

        if 160 in self.models:
            pv, batt, bdet = await self._read_mppt()
            if pv is not None:
                out["pv_power"] = pv
            if batt is not None:
                out["battery_power"] = batt
            out.update({k: v for k, v in bdet.items() if v is not None})

        if 124 in self.models:
            start, length = self.models[124]
            regs = await self.conn.read(start, length, self.unit_id)
            self._storage_sf = {"w": _sf(regs[16]) or 0, "soc": _sf(regs[20]) or 0, "rte": _sf(regs[23]) or 0}
            wmax = _scaled(regs, 0, 16, "u16")
            self.storage_wcha_max = wmax
            out["max_charge_w"] = wmax
            out["max_discharge_w"] = wmax
            out["battery_soc"] = _scaled(regs, 6, 20, "u16")
            # InBatV (8, SF 22): Batteriespannung, sofern der Hersteller sie füllt (Fronius GEN24: ja)
            v = _scaled(regs, 8, 22, "u16") if len(regs) > 22 else None
            if v and "battery_voltage" not in out:
                out["battery_voltage"] = v

        meter = next((m for m in METER_INT + METER_FLOAT if m in self.models), None)
        if meter:
            start, length = self.models[meter]
            regs = await self.conn.read(start, min(length, 53 if meter in METER_INT else 68), self.unit_id)
            if meter in METER_INT:
                w = _scaled(regs, 16, 20)
                out["frequency"] = _scaled(regs, 14, 15)
                q, pf = _scaled(regs, 26, 30), _scaled(regs, 31, 35)
                for i, ph in enumerate(("l1", "l2", "l3")):
                    out[f"current_{ph}"] = _scaled(regs, 1 + i, 4)
                    out[f"voltage_{ph}"] = _scaled(regs, 6 + i, 13)
                    out[f"power_{ph}"] = _scaled(regs, 17 + i, 20)
                if len(regs) >= 53:
                    out["energy_export_wh"] = _scaled(regs, 36, 52, "acc32")
                    out["energy_import_wh"] = _scaled(regs, 44, 52, "acc32")
            else:
                # Modelle 211-213: A(0) AphA-C(2,4,6) PhV(8) PhVphA-C(10,12,14) ... Hz(24) W(26) WphA-C(28,30,32)
                # ... TotWhExp(58) ... TotWhImp(66), jeweils float32
                w = decode(regs[26:28], "f32")
                out["frequency"] = decode(regs[24:26], "f32")
                q, pf = decode(regs[42:44], "f32"), decode(regs[50:52], "f32")
                for i, ph in enumerate(("l1", "l2", "l3")):
                    out[f"current_{ph}"] = decode(regs[2 + 2 * i:4 + 2 * i], "f32")
                    out[f"voltage_{ph}"] = decode(regs[10 + 2 * i:12 + 2 * i], "f32")
                    out[f"power_{ph}"] = decode(regs[28 + 2 * i:30 + 2 * i], "f32")
                if len(regs) >= 68:
                    out["energy_export_wh"] = decode(regs[58:60], "f32")
                    out["energy_import_wh"] = decode(regs[66:68], "f32")
            if not inv:                              # Wechselrichter mit eigenem Zähler: dessen Werte gehen vor
                out["reactive_power"], out["power_factor"] = q, pf
            # SunSpec-Zähler: + = Bezug (Zähler am Einspeisepunkt). Sonst Vorzeichen umkehren.
            out["power"] = w
            out["grid_power"] = w
        self.last = dict(out)
        return out

    async def _read_mppt(self):
        start, length = self.models[160]
        regs = await self.conn.read(start, min(length, 8 + 20 * 6), self.unit_id)
        dcw_sf = _sf(regs[2])
        n = regs[6]
        det: dict = {}
        if dcw_sf is None or n in (0, 0xFFFF):
            return None, None, det
        dca_sf, dcv_sf, dcwh_sf = _sf(regs[0]), _sf(regs[1]), _sf(regs[3])
        pv, cha, dis, have_storage = 0.0, 0.0, 0.0, False
        for i in range(min(n, 6)):
            off = 8 + i * 20
            if off + 20 > len(regs):
                break
            label = _string(regs[off + 1:off + 9])
            w = regs[off + 11]
            w = 0 if w == 0xFFFF else w * (10 ** dcw_sf)
            if "StDisCha" in label or "StCha" in label:
                have_storage = True
                # Speichermodule (Fronius GEN24): Spannung, Strom, Temperatur und Energiezähler
                a = _scaled(regs, off + 9, None, "u16")
                v = _scaled(regs, off + 10, None, "u16")
                wh = decode(regs[off + 12:off + 14], "acc32")
                if v is not None and dcv_sf is not None and v * 10 ** dcv_sf > 0:
                    det["battery_voltage"] = round(v * 10 ** dcv_sf, 2)
                tmp = decode(regs[off + 16:off + 17], "i16")
                if tmp is not None and -40 < tmp < 100:
                    det["battery_temperature"] = float(tmp)
                if "StDisCha" in label:
                    dis += w
                    if wh is not None and dcwh_sf is not None:
                        det["battery_discharge_wh"] = wh * 10 ** dcwh_sf
                    if a and dca_sf is not None:
                        det["battery_current"] = det.get("battery_current", 0.0) - a * 10 ** dca_sf
                else:
                    cha += w
                    if wh is not None and dcwh_sf is not None:
                        det["battery_charge_wh"] = wh * 10 ** dcwh_sf
                    if a and dca_sf is not None:
                        det["battery_current"] = det.get("battery_current", 0.0) + a * 10 ** dca_sf
            else:
                pv += w
        if have_storage and "battery_current" not in det:
            det["battery_current"] = 0.0
        return pv, (cha - dis) if have_storage else None, det

    async def control(self, name, params):
        if name == "pv_limit":
            await self._pv_limit(None if params is None else params["watts"], (params or {}).get("rated"))
        elif name == "battery_power":
            await self._battery(None if params is None else params["watts"])
        else:
            raise NotImplementedError(name)

    async def _pv_limit(self, watts, rated):
        start, _ = self.models[123]
        if watts is None:
            await self.conn.write(start + 7, [0], self.unit_id)  # WMaxLim_Ena = 0
            return
        # Skalierungsfaktoren sind nicht fest (Fronius: Änderung bei Firmware-Updates und im Betrieb möglich)
        sf = _sf((await self.conn.read(start + 21, 1, self.unit_id))[0])
        if sf is not None:
            self._limit_sf = sf
        rated = rated or self.last.get("rated_power")
        pct = 100.0 if not rated else max(0.0, min(100.0, watts / rated * 100.0))
        raw = pct / (10 ** self._limit_sf)
        # WMaxLimPct, WinTms=0, RvrtTms (Rückfall bei Kommunikationsverlust), dann Enable
        await self.conn.write(start + 3, encode(raw, "u16") + [0, self.revert_s], self.unit_id)
        await self.conn.write(start + 7, [1], self.unit_id)

    async def _battery(self, watts):
        """Batteriesteuerung über Modell 124 (Fronius-Semantik): InWRte/OutWRte in % von WChaMax.
        Negative Raten erzwingen die Gegenrichtung (z. B. OutWRte < 0 = Zwangsladung)."""
        start, _ = self.models[124]
        if watts is None:
            await self.conn.write(start + 3, [0], self.unit_id)  # StorCtl_Mod = 0 (keine Begrenzung)
            return
        wmax = self.storage_wcha_max or 0
        if wmax <= 0:
            raise RuntimeError("WChaMax unbekannt")
        pct = max(-100.0, min(100.0, watts / wmax * 100.0))
        sf = 10 ** self._storage_sf.get("rte", 0)
        # Laden (pct > 0):    OutWRte = -pct erzwingt Laden, InWRte = pct begrenzt darauf
        # Entladen (pct < 0): OutWRte = |pct| begrenzt, InWRte = -|pct| erzwingt Entladen
        out_rte, in_rte = -pct, pct
        # OutWRte(10), InWRte(11), WinTms(12), RvrtTms(13)
        await self.conn.write(start + 10, encode(out_rte / sf, "i16") + encode(in_rte / sf, "i16")
                              + [0, self.revert_s], self.unit_id)
        if pct > 0 and self.options.get("allow_grid_charge"):
            await self.conn.write(start + 15, [1], self.unit_id)  # ChaGriSet = GRID (Laden aus dem Netz erlaubt)
        await self.conn.write(start + 3, [3], self.unit_id)  # StorCtl_Mod: Lade- und Entladegrenze aktiv


class OpenDTUSunSpec(SunSpecDriver):
    """OpenDTU mit Modbus-Server (Unit 125, Summe aller Wechselrichter).

    Begrenzen kann nur eine Firmware, die bei erlaubtem Schreibzugriff zusätzlich die Modelle 120 (Nennleistung),
    123 (Begrenzung) und 64900 anbietet. Mindestabstand, Kontrolle und Wiederholung über Funk erledigt die Firmware.
    Modell 64900: erreichbare Wechselrichter, davon ohne Bestätigung, davon ohne Befehlsfreigabe, Restzeit bis Rückfall.
    """
    STATUS_MODEL = 64900
    CONFIRM_S = 60.0       # so lange darf die Bestätigung über Funk dauern
    RESCAN_S = 60.0        # Schreibzugriff kann in der OpenDTU später ein- oder ausgeschaltet werden

    def __init__(self, conn, unit_id, options=None):
        super().__init__(conn, unit_id, options)
        self._scan_next = 0.0
        self._open_since: float | None = None

    async def setup(self):
        self.models.clear()
        self.capabilities.discard("pv_limit")
        await super().setup()
        self._scan_next = time.monotonic() + self.RESCAN_S

    async def read(self):
        now = time.monotonic()
        if 113 not in self.models:
            await self.setup()                     # vorige Neuerkennung wurde unterbrochen
        elif now >= self._scan_next:
            self._scan_next = now + self.RESCAN_S
            # Nach dem Wechselrichtermodell folgt 120 (Schreiben erlaubt) oder das Ende
            start, length = self.models[113]
            if ((await self.conn.read(start + length, 1, self.unit_id))[0] == 120) != (123 in self.models):
                await self.setup()
        out = await super().read()
        msgs = []
        if 123 not in self.models:
            msgs.append({"level": "info", "text": "Nur Anzeige: Zum Begrenzen in der OpenDTU unter Einstellungen → Modbus die "
                                                  "Leistungsbegrenzung erlauben (nur mit passender Firmware) oder die Variante „Web-API“ verwenden."})
        elif not out.get("rated_power"):
            msgs.append({"level": "info", "text": "Leistungsbegrenzung noch nicht möglich: Die OpenDTU kennt die Nennleistung der "
                                                  "Wechselrichter noch nicht (nach einem Neustart erst bei Tageslicht)."})
        if self.STATUS_MODEL in self.models:
            start, _ = self.models[self.STATUS_MODEL]
            reachable, unconfirmed, disabled, _rest = await self.conn.read(start, 4, self.unit_id)
            out["inverters_online"] = float(reachable)
            # In der Dämmerung schalten sich die Wechselrichter ab und bestätigen nichts mehr. Ohne Leistung gibt es nichts zu begrenzen
            idle = (out.get("ac_power") or 0) < max(20.0, 0.01 * (out.get("rated_power") or 0))
            self._open_since = (self._open_since or now) if unconfirmed and not idle else None
            if disabled:
                msgs.append({"level": "warn", "text": f"{disabled} Wechselrichter nicht regelbar: In der OpenDTU beim Wechselrichter "
                                                      "das Senden von Befehlen erlauben."})
            if self._open_since is not None and now - self._open_since >= self.CONFIRM_S:
                msgs.append({"level": "warn", "text": f"{unconfirmed} Wechselrichter bestätigen die Leistungsbegrenzung nicht – "
                                                      "Funkverbindung prüfen."})
        self.messages = msgs
        self.last = dict(out)
        return out


def _string(regs) -> str:
    b = b"".join(int(r).to_bytes(2, "big") for r in regs)
    return b.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
