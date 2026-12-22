"""Device = Treiber + Konfiguration + Zustand + Schreiblogik (Totband, zyklisches Auffrischen)."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .assign import apply_points
from .config import DeviceConfig
from .drivers.base import Driver

log = logging.getLogger(__name__)

# Hauptwert je Steuerbefehl für den Totband-Vergleich
_MAIN = {"pv_limit": "watts", "battery_power": "watts", "power": "watts", "charge": "amps", "switch": "on",
         "battery_mode": "mode", "sg_ready": "state"}


def _min_nonzero(*vals: float) -> float:
    nz = [v for v in vals if v]
    return min(nz) if nz else 0.0


@dataclass
class _Setpoint:
    params: dict | None = None       # zuletzt geschriebene Werte (None = freigegeben)
    written_at: float = 0.0
    active: bool = False             # wurde jemals gesteuert (-> beim Beenden freigeben)
    error: str | None = None

    @property
    def value(self):
        if self.params is None:
            return None
        return next((self.params[k] for k in ("watts", "amps", "on") if k in self.params), None)


@dataclass
class DeviceState:
    online: bool = False
    values: dict = field(default_factory=dict)
    error: str | None = None
    last_update: float = 0.0
    fail_count: int = 0
    offline_since: float | None = None


class Device:
    def __init__(self, cfg: DeviceConfig, driver: Driver, series_id: str | None = None):
        self.cfg = cfg
        self.driver = driver
        self.series_id = series_id or cfg.id
        self.state = DeviceState(offline_since=time.time())
        self.auto_values: dict = {}      # Werte des Treibers vor der Zuordnung eigener Datenpunkte
        self._ready = False
        self._next_setup = 0.0
        self.sp: dict[str, _Setpoint] = {}
        self.flex: dict = {}             # Status der Überschuss-/Lastregelung (für die Anzeige)

    # ---------- Eigenschaften ----------
    @property
    def id(self) -> str:
        return self.cfg.id

    @property
    def name(self) -> str:
        return self.cfg.name or self.cfg.id

    @property
    def kind(self) -> str:
        return self.cfg.kind or self.driver.kind

    def v(self, key: str):
        return self.state.values.get(key)

    def setpoint(self, name: str) -> _Setpoint:
        return self.sp.setdefault(name, _Setpoint())

    @property
    def pv_sp(self) -> _Setpoint:
        return self.setpoint("pv_limit")

    @property
    def batt_sp(self) -> _Setpoint:
        return self.setpoint("battery_power")

    @property
    def rated_power(self) -> float | None:
        r = self.cfg.rated_power_w or self.v("rated_power")
        if self.cfg.max_power_w:
            r = min(r, self.cfg.max_power_w) if r else self.cfg.max_power_w
        return r

    def can(self, control: str) -> bool:
        return control in self.driver.capabilities

    @property
    def controllable(self) -> bool:
        """Hat das Gerät überhaupt etwas, das das EMS regeln kann?"""
        return bool(self.driver.capabilities & {"pv_limit", "battery_power", "battery_mode", "charge", "power",
                                                 "switch", "sg_ready"})

    @property
    def in_flow(self) -> bool:
        """Zählt das Gerät im Energiefluss? Nur-Monitoring-Geräte liefern Messwerte, werden aber weder
        summiert noch geregelt."""
        return self.cfg.function != "monitor"

    @property
    def flow_pv(self) -> bool:
        return self.in_flow and self.cfg.flow_pv

    @property
    def flow_battery(self) -> bool:
        return self.in_flow and self.cfg.flow_battery

    @property
    def can_limit_pv(self) -> bool:
        return (self.in_flow and self.state.online and self.cfg.control.active and self.cfg.control.pv_limit
                and self.can("pv_limit"))

    @property
    def can_control_battery(self) -> bool:
        return (self.in_flow and self.state.online and self.cfg.control.active and self.cfg.control.battery
                and self.can("battery_power"))

    @property
    def battery_mode_only(self) -> bool:
        """Speicher, der nur Betriebsarten kennt statt Leistungsvorgaben in Watt."""
        return self.can("battery_mode") and not self.can("battery_power")

    @property
    def max_charge(self) -> float:
        return float(self.cfg.battery.max_charge_w or self.v("max_charge_w") or self.rated_power or 0)

    @property
    def max_discharge(self) -> float:
        return float(self.cfg.battery.max_discharge_w or self.v("max_discharge_w") or self.rated_power or 0)

    @property
    def pv_basis(self) -> float:
        """Aktuelle Leistung, auf die sich die PV-Begrenzung bezieht."""
        if self.kind in ("hybrid", "ems"):
            return float(self.v("pv_power") or self.v("ac_power") or 0)
        return float(self.v("ac_power") or self.v("pv_power") or 0)

    @property
    def meter_power(self) -> float | None:
        """Leistung durch einen Zähler (+ Bezug) bzw. Netzleistung eines Geräts mit eingebautem Zähler."""
        p = self.v("power") if self.kind == "meter" else None
        return p if p is not None else self.v("grid_power")

    @property
    def load_power(self) -> float:
        """Aktuelle Leistungsaufnahme steuerbarer Verbraucher (Wallbox, Heizstab, Schalter)."""
        p = self.v("power")
        if p is None and self.kind == "switch":
            p = self.cfg.switch.power_w if self.v("enabled") else 0.0
        if p is None and self.kind == "heatpump":
            p = self.cfg.heatpump.power_w if (self.v("sg_state") or 2) >= 3 else 0.0
        return max(0.0, float(p or 0))

    # ---------- Lesen ----------
    async def poll(self) -> None:
        now = time.monotonic()
        try:
            if not self._ready:
                if now < self._next_setup:
                    return
                await self.driver.setup()
                self._ready = True
            vals = await self.driver.read()
            if self.kind == "meter" and vals.get("power") is None and vals.get("grid_power") is not None:
                vals["power"] = vals["grid_power"]
            self.auto_values = vals
            if self.cfg.points:
                vals = apply_points(self.kind, self.cfg.points, vals, self.driver.last,
                                    getattr(self.driver, "point_meta", None) or {})
            if self.cfg.invert_grid:
                vals = dict(vals)
                for k in ("power", "grid_power", "power_l1", "power_l2", "power_l3"):
                    if vals.get(k) is not None and (k != "power" or self.kind == "meter"):
                        vals[k] = -vals[k]
                if self.kind == "meter":
                    vals["energy_import_wh"], vals["energy_export_wh"] = (
                        vals.get("energy_export_wh"), vals.get("energy_import_wh"))
            self.state.values = vals
            if not self.state.online:
                log.info("Gerät %s online", self.id)
            self.state.online = True
            self.state.error = None
            self.state.fail_count = 0
            self.state.offline_since = None
            self.state.last_update = time.time()
        except Exception as exc:
            self.state.fail_count += 1
            self.state.error = str(exc) or type(exc).__name__
            if self.state.fail_count >= 3 or not self._ready:
                if self.state.online:
                    log.warning("Gerät %s offline: %s", self.id, exc)
                    self.state.offline_since = time.time()
                self.state.online = False
            if not self._ready:
                self._next_setup = now + 30  # Erkennung später erneut versuchen
            log.debug("Lesefehler %s: %s", self.id, exc)

    # ---------- Schreiben ----------
    def _needs_write(self, sp: _Setpoint, params: dict | None, deadband: float, refresh: float, main: str) -> bool:
        if params is None:
            return sp.active and sp.params is not None
        if sp.params is None:
            return True
        for k, v in params.items():
            old = sp.params.get(k)
            if k == main and isinstance(v, (int, float)) and isinstance(old, (int, float)):
                if abs(v - old) > deadband:
                    return True
            elif v != old:
                return True
        return refresh > 0 and time.monotonic() - sp.written_at >= refresh

    async def apply(self, name: str, params: dict | None, deadband: float = 0.0, refresh: float = 0.0) -> None:
        if not self.can(name):
            return
        sp = self.setpoint(name)
        if params is not None and not self.cfg.control.active:
            # Regelung nicht freigegeben: nichts vorgeben, eine noch aktive Vorgabe freigeben
            if not sp.active:
                return
            params = None
        refresh = _min_nonzero(refresh, self.driver.control_refresh_s(name))
        if not self._needs_write(sp, params, deadband, refresh, _MAIN.get(name, "")):
            return
        try:
            await self.driver.control(name, params)
            sp.params, sp.written_at = (dict(params) if params is not None else None), time.monotonic()
            sp.active = sp.active or params is not None
            sp.error = None
            log.debug("%s: %s -> %s", self.id, name, params)
        except Exception as exc:
            sp.error = str(exc)
            log.warning("%s: %s schreiben fehlgeschlagen: %s", self.id, name, exc)

    async def apply_pv_limit(self, watts: float | None, deadband: float, refresh: float) -> None:
        if not self.cfg.control.pv_limit:
            return
        await self.apply("pv_limit", None if watts is None else {"watts": watts, "rated": self.rated_power},
                         deadband, refresh)

    async def apply_battery(self, watts: float | None, deadband: float, refresh: float) -> None:
        if not self.cfg.control.battery:
            return
        await self.apply("battery_power", None if watts is None else {"watts": watts}, deadband, refresh)

    async def apply_battery_mode(self, mode: int | None, refresh: float) -> None:
        if not self.cfg.control.battery:
            return
        await self.apply("battery_mode", None if mode is None else {"mode": int(mode)}, 0.0, refresh)

    async def release_all(self) -> None:
        for name, sp in list(self.sp.items()):
            if sp.active:
                await self.apply(name, None)

    async def close(self) -> None:
        try:
            await self.driver.close()
        except Exception:
            pass

    def to_dict(self) -> dict:
        raw = {k: v for k, v in self.driver.last.items()
               if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in self.state.values}
        return {
            "id": self.id,
            "series_id": self.series_id,
            "name": self.name,
            "driver": self.cfg.driver,
            "vendor": self.driver.vendor,
            "model": self.driver.model,
            "kind": self.kind,
            "verified_profile": self.driver.verified,
            "values_confirmed": self.cfg.values_confirmed,
            "control_active": self.cfg.control.active,
            "controllable": self.controllable,
            "online": self.state.online,
            "error": self.state.error,
            "last_update": self.state.last_update,
            "grid_meter": self.cfg.grid_meter,
            "function": self.cfg.function,
            "flow_pv": self.cfg.flow_pv,
            "flow_battery": self.cfg.flow_battery,
            "pv_excludes": self.cfg.pv_excludes,
            "points": {k: v.model_dump() for k, v in self.cfg.points.items()},
            "role": self.cfg.meter.role if self.kind == "meter" or self.cfg.grid_meter else None,
            "parent_meter": self.cfg.parent_meter,
            "capabilities": sorted(self.driver.capabilities),
            "phase_switch": self.driver.supports_phase_switch,
            "rated_power": self.rated_power,
            "values": self.state.values,
            # Leistungsaufnahme wie in den Anlagenwerten (Schalter/Wärmepumpe ohne Messung: eingestellte Leistung)
            "load_power": self.load_power if self.kind in ("wallbox", "heater", "heatpump", "switch") else None,
            "raw": raw,
            "raw_meta": getattr(self.driver, "point_meta", {}),
            "info": getattr(self.driver, "info", {}) or {},
            "messages": getattr(self.driver, "messages", []) or [],
            "flex": self.flex,
            "sensors": {k: v.model_dump() for k, v in self.cfg.sensors.items()},
            "setpoints": {
                "pv_limit_w": self.pv_sp.value,
                "battery_power_w": self.batt_sp.value,
                **{n: s.params for n, s in self.sp.items() if n not in ("pv_limit", "battery_power")},
            },
        }
