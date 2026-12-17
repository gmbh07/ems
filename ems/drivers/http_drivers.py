"""HTTP-basierte Geräte: go-e Charger, Shelly (Gen1/Gen2+), Fronius Ohmpilot (Solar API)."""
from __future__ import annotations

import logging

import httpx

from .base import Driver

log = logging.getLogger(__name__)


class HttpDriver(Driver):
    def __init__(self, host: str, port: int = 80, options: dict | None = None, timeout: float = 4.0):
        super().__init__(options)
        self.base = f"http://{host}" if port in (80, None) else f"http://{host}:{port}"
        self.client = httpx.AsyncClient(timeout=timeout)

    async def get(self, path: str, **params) -> dict:
        r = await self.client.get(self.base + path, params=params or None)
        r.raise_for_status()
        return r.json()

    async def close(self) -> None:
        await self.client.aclose()


# ----------------------------------------------------------------------------- go-e
class GoeCharger(HttpDriver):
    """go-e Charger (HOMEfix/Gemini/V3/V4) über die lokale HTTP-API v2.

    car: 1 bereit/kein Fahrzeug, 2 lädt, 3 wartet auf Fahrzeug, 4 Ladung beendet, 5 Fehler
    frc: 0 neutral, 1 aus, 2 ein   |  amx: Ladestrom ohne Flash-Schreibzugriff
    psm: 1 = 1-phasig, 2 = 3-phasig
    """
    vendor = "go-e"
    model = "go-e Charger"
    kind = "wallbox"
    verified = False

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"charge"}
        self.supports_phase_switch = True

    async def read(self):
        d = await self.get("/api/status", filter="car,nrg,amp,amx,frc,psm,eto,wh,tma,alw")
        nrg = d.get("nrg") or []
        car = int(d.get("car") or 0)
        status = {1: 0, 2: 2, 3: 1, 4: 1, 5: 3}.get(car, 0)
        cur = [nrg[i] if len(nrg) > i else None for i in (4, 5, 6)]
        phases_active = sum(1 for c in cur if c and c > 0.5) or None
        tma = d.get("tma") or []
        out = {
            "status": status,
            "power": float(nrg[11]) if len(nrg) > 11 else None,
            "current_l1": cur[0], "current_l2": cur[1], "current_l3": cur[2],
            "voltage_l1": nrg[0] if nrg else None, "voltage_l2": nrg[1] if len(nrg) > 1 else None,
            "voltage_l3": nrg[2] if len(nrg) > 2 else None,
            "energy_total_wh": d.get("eto"),
            "session_energy_wh": d.get("wh"),
            "max_current": d.get("amx") or d.get("amp"),
            "enabled": 1 if d.get("alw") else 0,
            "phases": {1: 1, 2: 3}.get(d.get("psm"), phases_active),
            "temperature": max(tma) if tma else None,
        }
        self.last = dict(out)
        return out

    async def control(self, name, params):
        if name != "charge":
            raise NotImplementedError(name)
        if params is None:
            await self.get("/api/set", frc=0)
            return
        q = {"frc": 2 if params.get("enabled") else 1}
        if params.get("enabled"):
            q["amx"] = int(round(params.get("amps", 6)))
        if params.get("phases") in (1, 3):
            q["psm"] = 1 if params["phases"] == 1 else 2
        await self.get("/api/set", **q)

    def control_refresh_s(self, name):
        return 60.0


# ----------------------------------------------------------------------------- Shelly
class ShellyBase(HttpDriver):
    vendor = "Shelly"
    verified = False

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.gen: int | None = None
        self.channel = int(self.options.get("channel", 0))

    async def setup(self):
        info = await self.get("/shelly")
        self.gen = int(info.get("gen") or 1)
        self.model = info.get("model") or info.get("type") or "Shelly"


class ShellySwitch(ShellyBase):
    """Shelly Relais (Plus/Pro/Gen3 über RPC, Gen1 über /relay)."""
    kind = "switch"

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"switch"}

    async def read(self):
        if self.gen and self.gen >= 2:
            d = await self.get("/rpc/Switch.GetStatus", id=self.channel)
            out = {"enabled": 1 if d.get("output") else 0, "power": d.get("apower"),
                   "energy_total_wh": (d.get("aenergy") or {}).get("total"),
                   "temperature": (d.get("temperature") or {}).get("tC")}
        else:
            d = await self.get("/status")
            relay = (d.get("relays") or [{}])[self.channel]
            meter = (d.get("meters") or [{}])
            m = meter[self.channel] if len(meter) > self.channel else {}
            out = {"enabled": 1 if relay.get("ison") else 0, "power": m.get("power"),
                   "energy_total_wh": (m.get("total") or 0) / 60 if m.get("total") is not None else None,
                   "temperature": d.get("temperature")}
        self.last = dict(out)
        return out

    async def control(self, name, params):
        if name != "switch":
            raise NotImplementedError(name)
        on = bool(params and params.get("on"))
        if params is None:
            return  # Schaltzustand beim Freigeben beibehalten
        if self.gen and self.gen >= 2:
            await self.get("/rpc/Switch.Set", id=self.channel, on="true" if on else "false")
        else:
            await self.get(f"/relay/{self.channel}", turn="on" if on else "off")


class ShellyEM(ShellyBase):
    """Shelly Pro 3EM / 3EM als Zähler (Gen2: EM.GetStatus, Gen1: /status emeters)."""
    kind = "meter"

    async def read(self):
        out: dict = {}
        if self.gen and self.gen >= 2:
            d = await self.get("/rpc/EM.GetStatus", id=0)
            out["power"] = d.get("total_act_power")
            for ph, key in (("l1", "a"), ("l2", "b"), ("l3", "c")):
                out[f"power_{ph}"] = d.get(f"{key}_act_power")
                out[f"current_{ph}"] = d.get(f"{key}_current")
                out[f"voltage_{ph}"] = d.get(f"{key}_voltage")
            try:
                e = await self.get("/rpc/EMData.GetStatus", id=0)
                out["energy_import_wh"] = e.get("total_act")
                out["energy_export_wh"] = e.get("total_act_ret")
            except Exception:
                pass
        else:
            d = await self.get("/status")
            em = d.get("emeters") or []
            out["power"] = sum(m.get("power") or 0 for m in em)
            for i, ph in enumerate(("l1", "l2", "l3")):
                if i < len(em):
                    out[f"power_{ph}"] = em[i].get("power")
                    out[f"current_{ph}"] = em[i].get("current")
                    out[f"voltage_{ph}"] = em[i].get("voltage")
            out["energy_import_wh"] = sum(m.get("total") or 0 for m in em)
            out["energy_export_wh"] = sum(m.get("total_returned") or 0 for m in em)
        out["grid_power"] = out.get("power")
        self.last = dict(out)
        return out


# ----------------------------------------------------------------------------- Fronius Ohmpilot
class FroniusOhmpilot(HttpDriver):
    """Fronius Ohmpilot über die Solar API des Wechselrichters bzw. Datamanagers (nur lesend).

    Der Ohmpilot wird vom Fronius-System selbst auf Überschuss geregelt; eine dokumentierte
    Schnittstelle zur Leistungsvorgabe durch fremde Energiemanager gibt es nicht.
    """
    vendor = "Fronius"
    model = "Ohmpilot (Solar API)"
    kind = "heater"
    verified = False

    async def read(self):
        d = await self.get("/solar_api/v1/GetOhmPilotRealtimeData.cgi", Scope="System")
        data = ((d.get("Body") or {}).get("Data") or {})
        dev = next(iter(data.values()), {}) if isinstance(data, dict) else {}
        out = {
            "power": dev.get("PowerReal_PAC_Sum"),
            "temperature": dev.get("Temperature_Channel_1"),
            "energy_total_wh": dev.get("EnergyReal_WAC_Sum_Consumed"),
            "status": dev.get("CodeOfState"),
        }
        self.last = dict(out)
        return out


HTTP_DRIVERS = {
    "goe_http": {"cls": GoeCharger, "name": "go-e Charger (HTTP-API v2)", "vendor": "go-e", "kind": "wallbox",
                 "port": 80, "verified": False, "source": "go-e API v2 Dokumentation / evcc",
                 "phase_switch": True, "controls": ["charge"]},
    "shelly_switch": {"cls": ShellySwitch, "name": "Shelly Relais (Plus/Pro/Gen1)", "vendor": "Shelly",
                      "kind": "switch", "port": 80, "verified": False, "source": "Shelly API",
                      "params": {"channel": {"label": "Kanal", "default": 0, "type": "int"}},
                      "controls": ["switch"]},
    "shelly_em": {"cls": ShellyEM, "name": "Shelly Pro 3EM / 3EM", "vendor": "Shelly", "kind": "meter",
                  "port": 80, "verified": False, "source": "Shelly API"},
    "fronius_ohmpilot_solarapi": {"cls": FroniusOhmpilot, "name": "Fronius Ohmpilot (nur Anzeige über Solar API des Wechselrichters)",
                         "vendor": "Fronius", "kind": "heater", "port": 80, "verified": False,
                         "source": "Fronius Solar API v1"},
}
