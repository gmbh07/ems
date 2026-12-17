"""Device = Treiber + Konfiguration + Zustand + Schreiblogik (Totband, zyklisches Auffrischen)."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .config import DeviceConfig
from .drivers.base import Driver

log = logging.getLogger(__name__)


def _min_nonzero(*vals: float) -> float:
    nz = [v for v in vals if v]
    return min(nz) if nz else 0.0


@dataclass
class _Setpoint:
    value: float | None = None       # zuletzt geschriebener Wert (None = freigegeben)
    written_at: float = 0.0
    active: bool = False             # wurde jemals gesteuert (-> beim Beenden freigeben)


@dataclass
class DeviceState:
    online: bool = False
    values: dict = field(default_factory=dict)
    error: str | None = None
    last_update: float = 0.0
    fail_count: int = 0


class Device:
    def __init__(self, cfg: DeviceConfig, driver: Driver):
        self.cfg = cfg
        self.driver = driver
        self.state = DeviceState()
        self._ready = False
        self._next_setup = 0.0
        self.pv_sp = _Setpoint()
        self.batt_sp = _Setpoint()

    # ---------- Eigenschaften ----------
    @property
    def id(self) -> str:
        return self.cfg.id

    @property
    def kind(self) -> str:
        return self.cfg.kind or self.driver.kind

    def v(self, key: str) -> float | None:
        return self.state.values.get(key)

    @property
    def rated_power(self) -> float | None:
        r = self.cfg.rated_power_w or self.v("rated_power")
        if self.cfg.max_power_w:
            r = min(r, self.cfg.max_power_w) if r else self.cfg.max_power_w
        return r

    @property
    def can_limit_pv(self) -> bool:
        return self.state.online and self.cfg.control.pv_limit and "pv_limit" in self.driver.capabilities

    @property
    def can_control_battery(self) -> bool:
        return self.state.online and self.cfg.control.battery and "battery_power" in self.driver.capabilities

    @property
    def max_charge(self) -> float:
        return float(self.cfg.battery.max_charge_w or self.v("max_charge_w") or self.rated_power or 0)

    @property
    def max_discharge(self) -> float:
        return float(self.cfg.battery.max_discharge_w or self.v("max_discharge_w") or self.rated_power or 0)

    @property
    def pv_basis(self) -> float:
        """Aktuelle Leistung, auf die sich die PV-Begrenzung bezieht."""
        if self.kind == "hybrid":
            return float(self.v("pv_power") or self.v("ac_power") or 0)
        return float(self.v("ac_power") or self.v("pv_power") or 0)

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
            if "grid_power" in vals and vals["grid_power"] is not None and self.cfg.invert_grid:
                vals["grid_power"] = -vals["grid_power"]
            self.state.values = vals
            self.state.online = True
            self.state.error = None
            self.state.fail_count = 0
            self.state.last_update = time.time()
        except Exception as exc:
            self.state.fail_count += 1
            self.state.error = str(exc)
            if self.state.fail_count >= 3 or not self._ready:
                if self.state.online:
                    log.warning("Gerät %s offline: %s", self.id, exc)
                self.state.online = False
            if not self._ready:
                self._next_setup = now + 30  # Discovery später erneut versuchen
            log.debug("Lesefehler %s: %s", self.id, exc)

    # ---------- Schreiben ----------
    def _needs_write(self, sp: _Setpoint, value: float | None, deadband: float, refresh: float) -> bool:
        if value is None:
            return sp.active and sp.value is not None
        if sp.value is None:
            return True
        if abs(value - sp.value) > deadband:
            return True
        return refresh > 0 and time.monotonic() - sp.written_at >= refresh

    async def apply_pv_limit(self, watts: float | None, deadband: float, refresh: float) -> None:
        if "pv_limit" not in self.driver.capabilities or not self.cfg.control.pv_limit:
            return
        drv_refresh = getattr(self.driver, "control_refresh_s", lambda n: 0)("pv_limit")
        refresh = _min_nonzero(refresh, drv_refresh)
        if not self._needs_write(self.pv_sp, watts, deadband, refresh):
            return
        try:
            await self.driver.set_pv_limit(watts, self.rated_power)
            self.pv_sp.value, self.pv_sp.written_at = watts, time.monotonic()
            self.pv_sp.active = self.pv_sp.active or watts is not None
            log.debug("%s: PV-Grenze -> %s W", self.id, None if watts is None else round(watts))
        except Exception as exc:
            log.warning("%s: PV-Grenze schreiben fehlgeschlagen: %s", self.id, exc)

    async def apply_battery(self, watts: float | None, deadband: float, refresh: float) -> None:
        if "battery_power" not in self.driver.capabilities or not self.cfg.control.battery:
            return
        drv_refresh = getattr(self.driver, "control_refresh_s", lambda n: 0)("battery_power")
        refresh = _min_nonzero(refresh, drv_refresh)
        if not self._needs_write(self.batt_sp, watts, deadband, refresh):
            return
        try:
            await self.driver.set_battery_power(watts)
            self.batt_sp.value, self.batt_sp.written_at = watts, time.monotonic()
            self.batt_sp.active = self.batt_sp.active or watts is not None
            log.debug("%s: Batterie -> %s W", self.id, None if watts is None else round(watts))
        except Exception as exc:
            log.warning("%s: Batterievorgabe schreiben fehlgeschlagen: %s", self.id, exc)

    async def release_all(self) -> None:
        if self.pv_sp.active:
            await self.apply_pv_limit(None, 0, 0)
        if self.batt_sp.active:
            await self.apply_battery(None, 0, 0)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.cfg.name or self.id,
            "driver": self.cfg.driver,
            "vendor": self.driver.vendor,
            "model": self.driver.model,
            "kind": self.kind,
            "verified_profile": self.driver.verified,
            "online": self.state.online,
            "error": self.state.error,
            "last_update": self.state.last_update,
            "grid_meter": self.cfg.grid_meter,
            "capabilities": sorted(self.driver.capabilities),
            "rated_power": self.rated_power,
            "values": self.state.values,
            "setpoints": {"pv_limit_w": self.pv_sp.value, "battery_power_w": self.batt_sp.value},
        }
