"""Device = Treiber + Konfiguration + Zustand + Schreiblogik (Totband, zyklisches Auffrischen)."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field

from . import required
from .assign import apply_points
from .config import DeviceConfig
from .drivers.base import Driver

log = logging.getLogger(__name__)

OFFLINE_AFTER = 3                # Fehlversuche hintereinander bis „offline“
RETRY_MAX_S = 15.0               # ausgefallene Geräte: längste Pause zwischen zwei Leseversuchen
ORPHAN_S = 30.0                  # Reste eines früheren Laufs: so lange auf eine neue Vorgabe warten, dann freigeben
WRITE_RETRY_S = 10.0             # nach drei Schreibfehlern hintereinander: Pause bis zum nächsten Versuch

# Hauptwert je Steuerbefehl für den Totband-Vergleich
_MAIN = {"pv_limit": "watts", "battery_power": "watts", "power": "watts", "charge": "amps", "switch": "on",
         "battery_mode": "mode", "sg_ready": "state"}


# Mindestabstand zwischen zwei Befehlen, wenn weder Gerät noch Profil etwas anderes sagen. Ladestrom: Das Auto braucht
# selbst einige Sekunden, bis es folgt, und Hersteller empfehlen das (KEBA: über 5 s).
_MIN_WRITE_S = {"charge": 5.0}


def _charge_level(new: dict, old: dict) -> float:
    """Mehr (> 0) oder weniger (< 0) Ladeleistung als bisher; ohne Phasenangabe zählt nur der Strom."""
    a, b = new.get("phases"), old.get("phases")
    return new["amps"] * a - old["amps"] * b if a and b else new["amps"] - old["amps"]


def _min_nonzero(*vals: float) -> float:
    nz = [v for v in vals if v]
    return min(nz) if nz else 0.0


MAX_POWER_W = 2e6              # mehr hat keine Anlage, für die das EMS gedacht ist
POWER_KEYS = ("power", "ac_power", "pv_power", "battery_power", "grid_power", "load_power")


def _finite(vals: dict) -> dict:
    """NaN, unendlich und sinnlos große Zahlen als „kein Wert“ (Register mit Unsinn, kurz nach dem Einschalten häufig)."""
    for k, v in vals.items():
        if isinstance(v, (int, float)) and not (abs(v) < 1e15):          # auch NaN: jeder Vergleich ist falsch
            vals[k] = None
    return vals


ISLAND_HZ = (52.0, 57.0)       # Netzfrequenz, die es nur im Inselbetrieb gibt


@dataclass
class _Setpoint:
    params: dict | None = None       # zuletzt geschriebene Werte (None = freigegeben)
    written_at: float = 0.0
    tried_at: float | None = None    # letzter Schreibversuch (für den Mindestabstand)
    active: bool = False             # wurde jemals gesteuert (-> beim Beenden freigeben)
    error: str | None = None
    fails: int = 0                   # Schreibfehler hintereinander
    retry_at: float = 0.0
    rewrite: bool = False            # Gerät war weg (evtl. Neustart): aktuelle Vorgabe erneut schreiben
    orphan: bool = False             # Vorgabe stammt aus einem früheren Lauf (Absturz, Stromausfall): Wert unbekannt

    @property
    def value(self):
        if self.params is None:
            return None
        return next((self.params[k] for k in ("watts", "amps", "on") if k in self.params), None)


def power_factor(kind: str, v: dict) -> float | None:
    """Leistungsfaktor 0…1 (die Richtung zeigt das Vorzeichen der Blindleistung). Aus Wirk- und Blindleistung; sonst
    der Wert des Geräts (manche melden Prozent); bei Zählern zuletzt aus Spannung und Strom je Phase."""
    p = next((v[k] for k in {"meter": ("power",), "ems": ("grid_power",)}.get(kind, ("ac_power", "power"))
              if v.get(k) is not None), None)
    if p is None and kind == "inverter":
        p = v.get("pv_power")
    q, pf = v.get("reactive_power"), v.get("power_factor")
    if p is not None and q is not None:
        s = math.hypot(p, q)
        return abs(p) / s if s >= 1 else None
    if pf is not None:
        pf = abs(pf)
        pf = pf / 100 if pf > 1.01 else min(1.0, pf)
        return pf if pf <= 1 else None
    if kind == "meter" and p is not None:
        ph = [(v.get(f"voltage_l{i}"), v.get(f"current_l{i}"), v.get(f"power_l{i}")) for i in (1, 2, 3)]
        ph = [x for x in ph if x[0] is not None and x[1] is not None]
        s = sum(abs(u * i) for u, i, _ in ph)
        if s >= 50 and (len(ph) == 1 or all(x[2] is not None for x in ph)):
            return min(1.0, (sum(abs(x[2]) for x in ph) if len(ph) > 1 else abs(p)) / s)
    return None


@dataclass
class DeviceState:
    online: bool = False
    values: dict = field(default_factory=dict)
    error: str | None = None
    last_update: float = 0.0
    fail_count: int = 0
    offline_since: float | None = None
    online_since: float = 0.0        # monotonic


class Device:
    def __init__(self, cfg: DeviceConfig, driver: Driver, series_id: str | None = None):
        self.cfg = cfg
        self.driver = driver
        self.series_id = series_id or cfg.id
        self.state = DeviceState(offline_since=time.time())
        self.auto_values: dict = {}      # Werte des Treibers vor der Zuordnung eigener Datenpunkte
        self._ready = False
        self._next_setup = 0.0
        self._task: asyncio.Task | None = None       # laufende Abfrage (kann über mehrere Zyklen dauern)
        self._task_since = 0.0
        self._next_poll = 0.0
        self.sp: dict[str, _Setpoint] = {}
        self.reserve_advice: float | None = None     # empfohlene Notstromreserve (automatischer Betrieb), % SoC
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
    def island(self) -> bool:
        """Inselbetrieb (Notstrom): vom Gerät gemeldet oder an der erhöhten Frequenz erkannt (z. B. 53 Hz). Am
        öffentlichen Netz trennen Wechselrichter schon bei 51,5 Hz. Ein Gerät im Inselbetrieb kann nicht einspeisen."""
        if self.kind not in ("inverter", "hybrid") or not self.state.online:
            return False
        if self.driver.last.get("island"):
            return True
        f = self.v("frequency")
        return f is not None and ISLAND_HZ[0] <= f <= ISLAND_HZ[1]

    @property
    def backup_reserve(self) -> float | None:
        """Geltende Notstromreserve in % (None = keine)."""
        return self.cfg.battery.backup_reserve(self.reserve_advice)

    @property
    def reserve_soc(self) -> float:
        """Entladegrenze bei vorhandenem Netz: Mindest-SOC bzw. Notstromreserve."""
        return max(self.cfg.battery.min_soc, self.backup_reserve or 0.0)

    @property
    def battery_mode_only(self) -> bool:
        """Speicher, der nur Betriebsarten kennt statt Leistungsvorgaben in Watt."""
        return self.can("battery_mode") and not self.can("battery_power")

    @property
    def missing(self) -> list[dict]:
        """Pflichtangaben, ohne die die Regelung nicht freigegeben wird."""
        return required.missing(self.cfg, self.driver, {**self.driver.last, **self.state.values})

    @property
    def max_charge(self) -> float:
        return float(self.cfg.battery.max_charge_w or self.v("max_charge_w") or self.rated_power or 0)

    @property
    def max_discharge(self) -> float:
        return float(self.cfg.battery.max_discharge_w or self.v("max_discharge_w") or self.rated_power or 0)

    @property
    def pv_basis(self) -> float:
        """Aktuelle Leistung, auf die sich die PV-Begrenzung bezieht."""
        if self.kind == "hybrid" and self.driver.limit_is_ac and self.v("ac_power") is not None:
            return max(0.0, float(self.v("ac_power")))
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
    def start_poll(self) -> asyncio.Task | None:
        """Abfrage für diesen Zyklus starten bzw. die noch laufende liefern, wenn die Regelung darauf warten soll.

        Ausgefallene Geräte werden im Hintergrund weiter versucht (None): Sie dürfen die übrige Anlage – Einspeisegrenze,
        Lastmanagement, Netzbetreibervorgaben – nicht aufhalten."""
        now = time.monotonic()
        down = not self.state.online and self.state.fail_count > 0
        if self._task is None or self._task.done():
            if down and now < self._next_poll:
                return None
            self._task, self._task_since = asyncio.create_task(self.poll(), name=f"poll-{self.id}"), now
        return None if down else self._task

    def check_overdue(self) -> None:
        """Abfrage läuft schon zu lange: als offline melden, damit nicht mit alten Werten weitergeregelt wird."""
        if self._task is None or self._task.done():
            return
        limit = OFFLINE_AFTER * (self.cfg.timeout_s + 1)
        if time.monotonic() - self._task_since >= limit and self.state.online:
            self.state.fail_count = max(self.state.fail_count, OFFLINE_AFTER)
            self._set_offline(f"keine vollständige Antwort seit {limit:.0f} s")

    def _set_offline(self, error: str) -> None:
        self.state.error = error
        if self.state.online:
            log.warning("Gerät %s offline: %s", self.id, error)
            self.state.offline_since = time.time()
        self.state.online = False

    def _check_plausible(self, vals: dict) -> None:
        """Übertragungsfehler oder falsch gelesene Register: Mit unmöglichen Leistungen wird weder geregelt noch
        gerechnet. Das zählt wie eine fehlende Antwort (nach drei hintereinander gilt das Gerät als offline)."""
        rated = self.cfg.rated_power_w or vals.get("rated_power")
        own = 3 * rated + 5000 if rated and self.kind in ("inverter", "hybrid") else MAX_POWER_W
        for k in POWER_KEYS:
            v = vals.get(k)
            if isinstance(v, (int, float)) and abs(v) > (own if k in ("ac_power", "pv_power", "battery_power") else MAX_POWER_W):
                raise ValueError(f"unmöglicher Messwert {k} = {v:.4g} W")

    async def poll(self) -> None:
        now = time.monotonic()
        try:
            if not self._ready:
                if now < self._next_setup:
                    return
                await self.driver.setup()
                self._ready = True
            vals = _finite(await self.driver.read())
            _finite(self.driver.last)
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
                if self.kind in ("meter", "ems") and vals.get("reactive_power") is not None:
                    vals["reactive_power"] = -vals["reactive_power"]
            pf = power_factor(self.kind, vals)
            if pf is not None or "power_factor" in vals:
                vals = {**vals, "power_factor": pf}
            self._check_plausible(vals)
            self.state.values = vals
            if not self.state.online:
                log.info("Gerät %s online", self.id)
                self.state.online_since = time.monotonic()
                for sp in self.sp.values():
                    sp.rewrite = sp.params is not None
            self.state.online = True
            self.state.error = None
            self.state.fail_count = 0
            self.state.offline_since = None
            self.state.last_update = time.time()
        except Exception as exc:
            self.state.fail_count += 1
            self.state.error = str(exc) or type(exc).__name__
            if self.state.fail_count >= OFFLINE_AFTER or not self._ready:
                self._set_offline(self.state.error)
                self._next_poll = time.monotonic() + min(RETRY_MAX_S, 5.0 * max(1, self.state.fail_count - 2))
            if not self._ready:
                self._next_setup = now + 30  # Erkennung später erneut versuchen
            log.debug("Lesefehler %s: %s", self.id, exc)

    # ---------- Schreiben ----------
    def _needs_write(self, sp: _Setpoint, params: dict | None, deadband: float, refresh: float, main: str) -> bool:
        if params is None:
            return sp.active and (sp.params is not None or sp.orphan)
        if sp.params is None or sp.rewrite:
            return True
        for k, v in params.items():
            old = sp.params.get(k)
            if k == main and isinstance(v, (int, float)) and isinstance(old, (int, float)):
                # Totband nur für Leistungen: Ampere, Ein/Aus und Betriebsarten zählen immer
                if (abs(v - old) > deadband) if k == "watts" else v != old:
                    return True
            elif v != old:
                return True
        return refresh > 0 and time.monotonic() - sp.written_at >= refresh

    def min_write_s(self, name: str) -> float:
        """Mindestabstand zwischen zwei Befehlen an dieses Gerät (s)."""
        gap = self.cfg.min_write_s
        if gap is None:
            gap = self.driver.control_min_write_s(name)
        if gap is None:
            gap = _MIN_WRITE_S.get(name, 0.0)
        watchdog = self.driver.control_refresh_s(name)       # Zeitüberwachung im Gerät geht vor
        return min(gap, watchdog) if watchdog else gap

    @staticmethod
    def _stops(name: str, sp: _Setpoint, params: dict | None) -> bool:
        """Freigeben, Ausschalten und Absenken einer Leistung warten nicht auf den Mindestabstand."""
        if params is None or params.get("enabled") is False or params.get("on") is False:
            return True
        old, new = (sp.params or {}).get("watts"), params.get("watts")
        return old is not None and new is not None and new < old

    async def apply(self, name: str, params: dict | None, deadband: float = 0.0, refresh: float = 0.0,
                    urgent: bool = False) -> None:
        """Vorgabe schreiben, wenn sie sich geändert hat oder wiederholt werden muss. urgent = Schutzfunktion (z. B.
        Lastmanagement): nicht auf den Mindestabstand warten."""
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
        if sp.fails >= 3 and time.monotonic() < sp.retry_at:
            return
        if name == "charge" and params and (sp.params or {}).get("enabled") and _charge_level(params, sp.params) > 0:
            urgent = False                                   # mehr Ladestrom ist nie eilig
        if (sp.tried_at is not None and not urgent and not self._stops(name, sp, params)
                and time.monotonic() - sp.tried_at < self.min_write_s(name)):
            return                                           # kommt in einem der nächsten Zyklen mit dem dann gültigen Wert
        sp.tried_at = time.monotonic()
        try:
            await self.driver.control(name, params)
            sp.params, sp.written_at = (dict(params) if params is not None else None), time.monotonic()
            sp.active = sp.active or params is not None
            sp.error = None
            sp.fails, sp.rewrite, sp.orphan = 0, False, False
            log.debug("%s: %s -> %s", self.id, name, params)
        except Exception as exc:
            sp.error = str(exc)
            sp.fails += 1
            sp.retry_at = time.monotonic() + WRITE_RETRY_S
            log.warning("%s: %s schreiben fehlgeschlagen: %s", self.id, name, exc)

    async def apply_pv_limit(self, watts: float | None, deadband: float, refresh: float, urgent: bool = False) -> None:
        if not self.cfg.control.pv_limit:
            return
        await self.apply("pv_limit", None if watts is None else {"watts": watts, "rated": self.rated_power},
                         deadband, refresh, urgent)

    async def apply_battery(self, watts: float | None, deadband: float, refresh: float) -> None:
        if not self.cfg.control.battery:
            return
        await self.apply("battery_power", None if watts is None else {"watts": watts}, deadband, refresh)

    async def apply_battery_mode(self, mode: int | None, refresh: float) -> None:
        if not self.cfg.control.battery:
            return
        await self.apply("battery_mode", None if mode is None else {"mode": int(mode)}, 0.0, refresh)

    @property
    def active_setpoints(self) -> list[str]:
        """Befehle, deren Vorgabe derzeit im Gerät steht – merkt sich das EMS über einen Absturz hinweg."""
        return sorted(n for n, sp in self.sp.items() if sp.active and (sp.params is not None or sp.orphan))

    def adopt_setpoints(self, names) -> None:
        """Vorgaben eines früheren Laufs übernehmen, der sie nicht mehr freigeben konnte (Stromausfall, Absturz)."""
        for n in names:                      # ob das Gerät den Befehl kennt, zeigt sich oft erst nach dem Verbinden
            sp = self.setpoint(n)
            sp.active = sp.orphan = True

    async def release_orphans(self) -> None:
        """Reste eines früheren Laufs freigeben, die seither keine Funktion übernommen hat."""
        if self.state.online and time.monotonic() - self.state.online_since >= ORPHAN_S:
            for name, sp in list(self.sp.items()):
                if sp.orphan and self.can(name) and time.monotonic() >= sp.retry_at:
                    log.info("%s: Vorgabe „%s“ aus dem früheren Lauf wird freigegeben", self.id, name)
                    await self.apply(name, None)

    async def release_all(self) -> None:
        for name, sp in list(self.sp.items()):
            if sp.active:
                sp.retry_at = 0.0                    # Freigabe nicht wegen früherer Schreibfehler auslassen
                await self.apply(name, None)

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.wait([self._task], timeout=2)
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
            "missing": self.missing,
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
            "backup_reserve": self.backup_reserve,
            "values": self.state.values,
            # Leistungsaufnahme wie in den Anlagenwerten (Schalter/Wärmepumpe ohne Messung: eingestellte Leistung)
            "load_power": self.load_power if self.kind in ("wallbox", "heater", "heatpump", "switch") else None,
            "raw": raw,
            "raw_meta": getattr(self.driver, "point_meta", {}),
            "info": getattr(self.driver, "info", {}) or {},
            "messages": getattr(self.driver, "messages", []) or [],
            "flex": self.flex,
            "mode": {"wallbox": self.cfg.loadpoint, "heater": self.cfg.heater, "switch": self.cfg.switch,
                     "heatpump": self.cfg.heatpump}[self.kind].mode
            if self.kind in ("wallbox", "heater", "switch", "heatpump") else None,      # eingestellte Betriebsart
            "sensors": {k: v.model_dump() for k, v in self.cfg.sensors.items()},
            "setpoints": {
                "pv_limit_w": self.pv_sp.value,
                "battery_power_w": self.batt_sp.value,
                **{n: s.params for n, s in self.sp.items() if n not in ("pv_limit", "battery_power")},
            },
        }
