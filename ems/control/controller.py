"""Regelkern: liest alle Geräte, berechnet Vorgaben und verteilt sie herstellerunabhängig.

Ablauf pro Zyklus:
  1. Alle Geräte parallel lesen (Geräte an einer gemeinsamen Verbindung werden serialisiert).
     Ausgefallene Geräte werden im Hintergrund weiter versucht und halten den Zyklus nicht auf
  2. Anlagenwerte bilden (Netz, PV, Batterie, Verbrauch)
  3. Batterie-Gesamtvorgabe nach Modus (off | self_consumption | fixed | external; storage_loop.py),
     plus Bezugsgrenze (Peak Shaving), dann Aufteilung auf alle steuerbaren Speicher
  4. PV-Gesamtgrenze nach Modus (off | fixed | external | export_limit). Die erwartete
     Batterieänderung wird berücksichtigt, damit Batterie und PV-Regelung nicht gegeneinander arbeiten.
     Dann Aufteilung auf alle steuerbaren Wechselrichter
  5. Schreiben (mit Totband und zyklischem Auffrischen)

Netzbetreibervorgaben (control/gridop.py, digitale Eingänge) haben, wenn eingeschaltet, immer die höchste
Priorität: Wirkleistungs- und Bezugsgrenze werden zuletzt angewendet und von nichts anderem gelockert,
die Verbrauchersperre überschreibt Überschussregelung, Lastmanagement und Logik.

Steuerbare Verbraucher (Wallboxen, Heizstäbe, Schalter) und das Lastmanagement je Zähler werden in
control/flex.py berechnet, bevor Batterie und PV geregelt werden. Ihre erwartete Leistungsänderung
fließt in beide Regelkreise ein.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time

from .. import envelope
from ..config import Config
from ..device import Device
from .allocator import BatteryUnit, PvUnit, allocate_battery, allocate_pv, pv_at_limit
from .flex import CONTROL_OF, FLEX_KINDS, FlexController, FlexResult
from .gridop import GridOperator
from .storage_loop import StorageLoop
from ..tariff import Tariff

log = logging.getLogger(__name__)

STOP_S = 15.0                    # so lange beim Beenden auf die Freigabe der Vorgaben warten
POLL_WAIT_S = 5.0                # so lange wartet ein Zyklus höchstens auf Messwerte

EXTERNAL_KEYS = ("pv_limit_w", "pv_limit_pct", "export_limit_w", "battery_power_w", "grid_target_w")


class ExternalSetpoints:
    """Externe Vorgaben (REST, MQTT, ...) mit Zeitstempel, damit sie verfallen können."""

    def __init__(self) -> None:
        self._v: dict[str, tuple[float, float]] = {}
        self._pinned: set[str] = set()      # Vorgaben ohne Ablaufzeit (z. B. Zahlenfelder in Home Assistant)

    def pin(self, key: str) -> None:
        if key in self._v:
            self._pinned.add(key)

    def set(self, key: str, value: float | None, source: str = "api") -> None:
        if key not in EXTERNAL_KEYS:
            raise KeyError(key)
        self._pinned.discard(key)
        if value is not None and not math.isfinite(float(value)):
            raise ValueError(f"{key}: keine gültige Zahl")
        if value is None:
            self._v.pop(key, None)
        else:
            self._v[key] = (float(value), time.monotonic())      # unabhängig von Sprüngen der Uhr
        log.info("Externe Vorgabe %s = %s (%s)", key, value, source)

    def clear(self) -> None:
        self._v.clear()
        self._pinned.clear()

    def get(self, key: str, timeout: float) -> float | None:
        item = self._v.get(key)
        if item is None:
            return None
        if timeout > 0 and key not in self._pinned and time.monotonic() - item[1] > timeout:
            return None
        return item[0]

    def to_dict(self, timeout: float) -> dict:
        now = time.monotonic()
        return {k: {"value": v, "age_s": round(now - ts, 1), "pinned": k in self._pinned,
                    "valid": timeout <= 0 or k in self._pinned or now - ts <= timeout}
                for k, (v, ts) in self._v.items()}


ISLAND_SUPPLY_W = 30.0       # ab dieser AC-Abgabe gilt ein Wechselrichter im Inselbetrieb als Versorger
ISLAND_REPORT_S = 30.0       # so lange auf den Versorger warten, bevor der Inselbetrieb ohne Namen gemeldet wird


def _kw(w: float) -> str:
    return f"{w / 1000:.1f}".replace(".", ",") + " kW"


BATT_LAG_S = 30.0       # so lange darf ein Speicher hinter seiner Vorgabe bleiben, bis das EMS mit dem Istwert rechnet
PV_BRAKED_S = 10.0      # so lange muss ein Wechselrichter an seiner Grenze anliegen, bis die Übersicht „PV begrenzt“ zeigt
PV_FREE_S = 30.0        # und so lange frei laufen, bis der Hinweis wieder verschwindet
BATT_RETRY_S = 600.0    # danach bekommt ein Speicher, der gar nicht reagiert, wieder die volle Vorgabe
SELF_CHARGE_S = 15.0    # so lange muss ein Speicher bei Netzbezug mehr laden als vorgegeben, bis er als „lädt von selbst“ gilt
SELF_CHARGE_W = 500.0


class Controller:
    def __init__(self, cfg: Config, devices: list[Device]):
        self.cfg = cfg
        self.devices = devices
        self.external = ExternalSetpoints()
        self.site: dict = {}
        self.targets: dict = {"pv_limit_total_w": None, "battery_total_w": None}
        self.cycle_count = 0
        self.last_cycle_ms = 0.0
        self._last_pv_total: float | None = None
        self._last_batt_total: float | None = None
        self._batt_ordered: dict[str, float] = {}   # letzte Vorgabe je Speicher
        self._batt_loop = StorageLoop()
        self._batt_lag: dict[str, dict] = {}    # Speicher, die ihre Vorgabe nicht erreichen
        self._batt_self: dict[str, dict] = {}   # Speicher, die von selbst aus dem Netz laden (Tiefentladeschutz)
        self._batt_told: dict[str, list[tuple[float, float]]] = {}  # Vorgaben der letzten SELF_CHARGE_S: (Zeit, W)
        self._batt_low: dict[str, bool] = {}    # Speicher knapp über ihrem Mindest-SOC: werden zuerst geladen
        self._last_mode_total: float | None = None
        self._batt_charge_reserve = 0.0   # freie Ladeleistung der Speicher (für die PV-Regelung)
        self._stop = asyncio.Event()
        self.lock = asyncio.Lock()        # Geräteliste nur zwischen zwei Zyklen ändern
        self.flex_ctl = FlexController()
        self.tariff = Tariff()
        self.battery_note: str | None = None
        self.pv_braked = False            # die PV-Grenze bremst wirklich (nicht nur eine rechnerische Obergrenze)
        self._pv_at_limit_since: float | None = None
        self._pv_at_limit_last = 0.0
        self._pv_gen_cap: float | None = None    # strengste Erzeugungsgrenze, die nicht vom Verbrauch abhängt
        self.flex = FlexResult()
        self.hooks: list = []             # Aufrufe nach jedem Zyklus: hook(ctrl, dt)
        self._last_cycle_ts: float | None = None
        self.forecast = None              # ForecastService (PV-Prognose), von der Anwendung gesetzt
        self.forecast_info: dict | None = None
        self._fc_plan: tuple[float, dict] | None = None
        self.logic = None                 # LogicEngine (frei verknüpfbare Bausteine), von der Anwendung gesetzt
        from .peak import QuarterMeter
        self.quarter = QuarterMeter(tz=cfg.site.timezone)   # Viertelstunden-Bezug (Netzentgelt, Peak Shaving)
        self.import_limit_w: float | None = None              # in diesem Zyklus erlaubter Bezug (Peak Shaving)
        self.peak_state: str | None = None                    # Vorlage „Netzspitze“: None/normal/hold/recharge
        self._dc_delta_w = 0.0                                # Speicheränderung hinter AC-begrenzten Wechselrichtern
        self._shaving_w = 0.0                                 # Entladung für Netzspitzen in diesem Zyklus
        self.peak_base_w: float | None = None                 # Grenze der Vorlage ohne Guthaben der Viertelstunde
        self.gridop = GridOperator()                          # Netzbetreibervorgaben (höchste Priorität)
        self.grid_limit: dict | None = None                   # aktive Netzbetreibervorgabe in diesem Zyklus
        self.envelope: dict | None = None                     # Hüllkurve: aktuelle Einspeisegrenze
        self.on_grid_violation = None                         # Meldung: Vorgabe wird nicht eingehalten
        self.island = False                                   # Stromausfall: Wechselrichter im Inselbetrieb, Netz weg
        self.island_names: list[str] = []
        self._island_ids: set[str] = set()
        self._island_since = 0.0
        self._island_reported = False
        self.on_island = None                                 # Meldung: Inselbetrieb beginnt/endet
        self.on_self_charge = None                            # Meldung: Speicher lädt von selbst aus dem Netz
        self.meter_loss: dict | None = None                   # Ausfall des Netzzählers: {since, pv, battery}
        self._hold_pv: float | None = None                    # letzte Werte mit gültiger Netzleistung
        self._hold_batt: float | None = None
        self._hold_loads = 0.0
        self.alive_at = time.monotonic()                      # Beginn des letzten Regelzyklus (Überwachung)
        self._reported: dict[str, float] = {}
        self._backup_held: set[str] = set()                   # Speicher (nur Betriebsarten) an der Notstromreserve

    # ------------------------------------------------------------------ Laufzeit
    async def run(self) -> None:
        log.info("Regelung gestartet: PV=%s, Batterie=%s, Intervall=%ss",
                 self.cfg.pv_control.mode, self.cfg.battery_control.mode, self.cfg.site.control_interval_s)
        while not self._stop.is_set():
            self.alive_at = t0 = time.monotonic()
            try:
                async with self.lock:
                    await self.cycle()
            except Exception as exc:
                self._report("Fehler im Regelzyklus", exc)
            self.last_cycle_ms = (time.monotonic() - t0) * 1000
            delay = max(0.05, self.cfg.site.control_interval_s - (time.monotonic() - t0))
            try:
                await asyncio.wait_for(self._stop.wait(), delay)
            except asyncio.TimeoutError:
                pass

    def _report(self, what: str, exc: Exception) -> None:
        """Fehler protokollieren; derselbe Fehler in jedem Zyklus (z. B. Datenträger voll) nur einmal je 10 Minuten."""
        key, now = f"{what}: {type(exc).__name__}: {exc}", time.monotonic()
        if now - self._reported.get(key, -1e9) >= 600:
            if len(self._reported) > 100:
                self._reported.clear()
            self._reported[key] = now
            log.error("%s", what, exc_info=exc)

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def failsafe_pv_w(self) -> float | None:
        """Sichere PV-Gesamtgrenze ohne Regelung (EMS beendet, Netzzähler ausgefallen): die Einspeisegrenze als
        Erzeugungsgrenze – so kann die Einspeisung sie auch ohne Verbrauch nicht überschreiten."""
        pc, site = self.cfg.pv_control, self.cfg.site
        limits = []
        lim = self.site_export_limit()
        if pc.mode == "export_limit" and lim is not None:
            limits.append(pc.failsafe_limit_w if pc.failsafe_limit_w is not None
                          else self.export_p_limit(lim, measured=False))
        gl = self.grid_limit
        if gl and gl.get("limit_w") is not None:
            limits.append(gl["limit_w"])
        return min(limits) if limits else None

    async def stop(self) -> None:
        self._stop.set()
        fs = self.failsafe_pv_w() if self.cfg.pv_control.stop_action == "failsafe" else None
        ctrl = [d for d in self.flow_devices if d.can_limit_pv] if fs is not None else []
        if ctrl:
            log.info("Setze sichere PV-Grenze %.0f W, gebe übrige Vorgaben frei ...", fs)
            units = [PvUnit(d.id, d.rated_power or 0, d.pv_basis, d.pv_sp.value) for d in ctrl]
            alloc = allocate_pv(fs, units)
        else:
            log.info("Gebe alle Vorgaben frei ...")
            alloc = {}

        async def finish(d):
            if d.id in alloc and alloc[d.id] is not None:
                await d.apply_pv_limit(alloc[d.id], 0.0, 0.0, urgent=True)
                for name, sp in list(d.sp.items()):
                    if name != "pv_limit" and sp.active:
                        await d.apply(name, None)
            else:
                await d.release_all()
        async def release():
            async with self.lock:
                await asyncio.gather(*(finish(d) for d in self.devices), return_exceptions=True)
        try:                                     # der Dienst muss in 30 s beendet sein, auch wenn Geräte nicht antworten
            await asyncio.wait_for(release(), STOP_S)
        except asyncio.TimeoutError:
            log.warning("Nicht alle Geräte haben die Freigabe angenommen – das holt das EMS beim nächsten Start nach")

    async def _poll(self) -> None:
        tasks = [t for d in self.devices if (t := d.start_poll()) is not None]
        if tasks:
            await asyncio.wait(tasks, timeout=POLL_WAIT_S)
        for d in self.devices:
            d.check_overdue()

    async def cycle(self) -> None:
        await self._poll()
        self.site = self._site_values()
        self._grid_state()
        self.quarter.tz = self.cfg.site.timezone
        self.quarter.update(self.site.get("grid_power"), self.site.get("load_power"))
        self.grid_limit = self._grid_operator()
        self.envelope = envelope.evaluate(self.cfg)
        if self.envelope and self.envelope.get("limit_w") is not None:
            self.targets["envelope_w"] = self.envelope["limit_w"]
        else:
            self.targets.pop("envelope_w", None)
        self.import_limit_w = self._import_limit()
        gl = self.grid_limit
        if gl and gl.get("import_w") is not None:
            own = self.import_limit_w
            self.import_limit_w = float(gl["import_w"]) if own is None else min(own, float(gl["import_w"]))
            self.targets["import_limit_w"] = round(self.import_limit_w)
        self.peak_state = self._peak_state()
        flex_limit = self.import_limit_w
        if self.cfg.peak.enabled:               # Verbraucher nicht mit dem Guthaben der Viertelstunde ein- und ausschalten
            flex_limit = self._min_none(flex_limit, self.peak_base_w)
        bc0 = self.cfg.battery_control
        if bc0.tariff != "none":
            self.tariff.maybe_refresh(bc0.tariff, bc0.tariff_manual, self.cfg.site.timezone)
        logic = self.logic if self.logic is not None and self.logic.enabled else None
        logic_targets: dict = {}

        def run_logic(res: FlexResult) -> dict:
            self.flex = res                             # Überschuss dieses Zyklus als Eingang der Bausteine
            try:
                logic_targets.update(self.logic.evaluate())
            except Exception:
                log.exception("Fehler in der Logik")
            return logic_targets

        self.flex = self.flex_ctl.compute(self.flow_devices, {**self.site, "grid_power": self._grid()}, self.cfg.site, self._curtailed(),
                                          own_charge_w=sum(d.v("battery_power") or 0.0 for d in self.flow_devices if self._charges_itself(d)),
                                          # ohne die Entladeleistung, die zieht flex schon selbst ab
                                          battery_headroom_w=max(0.0, self._batt_charge_reserve + min(0.0, self._last_batt_total or 0.0)),
                                          exclude=set(logic.controlled) if logic else None,
                                          import_limit_w=flex_limit, ev_no_discharge=self.cfg.peak.enabled,
                                          battery_discharge_w=self._discharge_headroom(),
                                          logic=run_logic if self.logic is not None else None)
        shed_logic = set()
        for p in self.flex.logic_plans:                 # Lastmanagement hat eine Vorgabe der Logik zurückgenommen
            if p.shed:
                shed_logic.add(p.device.id)
                logic_targets[p.device.id] = (p.control, p.params)
                self.logic.notes[logic.controlled[p.device.id]] = p.note
        if self.island and self.cfg.site.island_shed_loads:
            self._block_loads(logic_targets, "Inselbetrieb: abgeschaltet", lambda d: d.kind in ("wallbox", "heater"))
        self._grid_block(logic_targets)
        self.flex.delta_w = self.flex_ctl.expected_delta(self.flex.plans)
        batt_targets, batt_delta = self._battery_targets(self.flex.delta_w, self.flex.block_battery_discharge)
        mode_targets = self._battery_mode_targets(self.flex.block_battery_discharge)
        self._watch_pv_limit()
        pv_targets = self._pv_targets(batt_delta + self.flex.delta_w)
        pc, bc = self.cfg.pv_control, self.cfg.battery_control
        jobs = []
        for d in self.flow_devices:
            if not d.state.online:                  # nicht erreichbar: nach der Rückkehr wird wieder geschrieben
                continue
            if d.id in pv_targets:
                jobs.append(d.apply_pv_limit(pv_targets[d.id], pc.deadband_w, pc.refresh_s))
            if d.id in batt_targets:
                jobs.append(d.apply_battery(batt_targets[d.id], bc.deadband_w, bc.refresh_s))
            if d.id in mode_targets:
                jobs.append(d.apply_battery_mode(mode_targets[d.id], bc.refresh_s))
        ev_cap = bool(self.grid_limit) and self.grid_limit.get("ev_max_w") is not None      # Netzbetreiber: ohne Warten
        for p in self.flex.plans:
            if p.params is not None and p.device.state.online:
                db = 50.0                       # gilt nur für Leistungen (W)
                if p.device.kind == "heater" and p.device.cfg.heater and not p.device.cfg.heater.stages_w:
                    db = max(0.0, p.device.cfg.heater.deadband_w)
                jobs.append(p.device.apply(p.control, p.params, db, urgent=p.shed or ev_cap))
        by_id = {d.id: d for d in self.flow_devices}
        if logic:
            for dev_id, bid in logic.controlled.items():
                if dev_id in by_id:
                    by_id[dev_id].flex = {"mode": "logic", "block": bid, "note": logic.notes.get(bid, "")}
        for dev_id, (control, params) in logic_targets.items():
            d = by_id.get(dev_id)
            if d is not None and d.state.online:
                jobs.append(d.apply(control, params, 50.0, urgent=ev_cap or dev_id in shed_logic))
        if self.logic is not None:
            for dev_id in self.logic.pop_released():
                d = by_id.get(dev_id)
                if d is not None and d.state.online:
                    jobs.append(d.release_all())
                elif d is not None:
                    self.logic.released.add(dev_id)         # freigeben, sobald es wieder erreichbar ist
        await asyncio.gather(*jobs)
        await asyncio.gather(*(d.release_orphans() for d in self.devices))
        self._grid_check()
        self.cycle_count += 1
        now = time.monotonic()
        dt = 0.0 if self._last_cycle_ts is None else now - self._last_cycle_ts
        self._last_cycle_ts = now
        for hook in list(self.hooks):
            try:
                hook(self, dt)
            except Exception as exc:
                self._report(f"Fehler in {getattr(hook, '__qualname__', hook)}", exc)

    def _pv_at_limit(self) -> bool:
        """Liegt mindestens ein Wechselrichter an der Grenze an, die er gerade vom EMS hat?"""
        for d in self.flow_devices:
            lim, rated = d.pv_sp.value if d.can_limit_pv else None, d.rated_power or 0
            if lim is None or (rated and lim >= rated * 0.98):
                continue
            # bei kleinen Grenzen höchstens 10 % Toleranz, sonst gälte die PV nachts als gebremst
            if pv_at_limit(d.pv_basis, lim, rated) and d.pv_basis >= lim * 0.9:
                return True
        return False

    def _watch_pv_limit(self) -> None:
        """Hinweis „PV begrenzt“ nur, wenn die Grenze wirklich bremst; träge, damit er nicht flackert. Bei ungleich
        ausgelasteten Wechselrichtern liegt die Grenze nur in jedem zweiten Zyklus an, kurze Lücken zählen darum nicht."""
        now = time.monotonic()
        if self._pv_at_limit():
            self._pv_at_limit_last = now
            if self._pv_at_limit_since is None:
                self._pv_at_limit_since = now
        elif now - self._pv_at_limit_last >= (PV_FREE_S if self.pv_braked else PV_BRAKED_S):
            self._pv_at_limit_since = None
        self.pv_braked = self._pv_at_limit_since is not None and now - self._pv_at_limit_since >= PV_BRAKED_S

    def _pv_rising(self) -> float:
        """Leistung, um die die PV-Regelung abgeregelte Wechselrichter in diesem Zyklus hochfährt, damit der Speicher laden kann
        (siehe _export_cap). Der Speicher nimmt sie vorweg, sonst hinkt er der freigegebenen PV hinterher und sie geht ins Netz."""
        pc = self.cfg.pv_control
        if pc.mode != "export_limit" or not self._batt_charge_reserve:
            return 0.0
        for d in self.flow_devices:
            lim, rated = d.pv_sp.value if d.can_limit_pv and d.state.online else None, d.rated_power
            if lim is not None and rated and lim < rated * 0.98 and pv_at_limit(d.pv_basis, lim, rated):
                return pc.gain * min(self._batt_charge_reserve, pc.ramp_up_w)
        return 0.0

    def _curtailed(self) -> float:
        """Geschätzte abgeregelte PV-Leistung, die zusätzlicher Verbrauch freimachen würde (Wechselrichter an ihrer Vorgabe).
        Eine Grenze der Erzeugung (fest, extern, Netzbetreiber) gibt auch bei mehr Verbrauch nicht mehr her."""
        total = 0.0
        room = float("inf") if self._pv_gen_cap is None else \
            max(0.0, self._pv_gen_cap - sum(d.pv_basis for d in self.flow_devices if d.can_limit_pv))
        for d in self.flow_devices:
            lim = d.pv_sp.value if d.can_limit_pv else None
            rated = d.rated_power
            if lim is None or not rated or lim >= rated * 0.98:
                continue
            # Liefert er kaum etwas von einer kleinen Grenze, fehlt die Sonne: nachts ist kein Überschuss da
            if pv_at_limit(d.pv_basis, lim, rated) and d.pv_basis >= lim * 0.5:
                total += max(0.0, rated - d.pv_basis)
        return min(total, room)

    # ------------------------------------------------------------------ Anlagenwerte
    @property
    def flow_devices(self) -> list[Device]:
        """Geräte im Energiefluss (ohne Nur-Monitoring-Geräte): nur sie zählen in Anlagenwerten und Regelung."""
        return [d for d in self.devices if d.in_flow]

    def flow_warnings(self) -> list[str]:
        """Hinweise auf doppelt gezählte Werte (z. B. Gesamterzeugung eines Fremd-EMS und dieselben Wechselrichter)."""
        out = []
        fl = self.flow_devices
        for e in (d for d in fl if d.kind == "ems" and d.flow_pv):
            inv = [d for d in self.devices if d.kind in ("inverter", "hybrid")]
            dup = [d.name for d in inv if d.flow_pv and d.id not in e.cfg.pv_excludes]
            if dup:
                out.append(f"Erzeugung wird möglicherweise doppelt gezählt: {e.name} (Werte eines anderen EMS) "
                           f"und {', '.join(dup)}. Ein Gerät auf „Nur Monitoring“ stellen, dessen Erzeugung abwählen oder – "
                           f"wenn es in der PV-Summe fehlt – bei {e.name} „Nicht in dieser Summe enthalten“ ankreuzen (Geräte → Zuordnung).")
            miss = [d.name for d in inv if not d.flow_pv and d.id in e.cfg.pv_excludes]
            if miss:
                out.append(f"Erzeugung fehlt im Energiefluss: {', '.join(miss)} ist in der PV-Summe von {e.name} nicht "
                           "enthalten und zählt derzeit nicht mit – der Hausverbrauch wird zu niedrig angezeigt. "
                           "Nach Prüfung der Werte unter Geräte → Zuordnung anhaken.")
        ems_b = [d.name for d in fl if d.kind == "ems" and d.flow_battery and d.v("battery_power") is not None]
        oth_b = [d.name for d in fl if d.kind != "ems" and d.kind != "meter" and d.flow_battery
                 and d.v("battery_power") is not None]
        if ems_b and oth_b:
            out.append(f"Speicher wird möglicherweise doppelt gezählt: {', '.join(ems_b)} und {', '.join(oth_b)}.")
        if self.cfg.battery_control.mode != "off":
            for d in fl:
                if d.can_control_battery and not d.max_charge and not d.max_discharge:
                    out.append(f"Speicher {d.name} wird nicht geregelt: Das Gerät meldet keine Lade- und Entladeleistung. "
                               "Beides unter Geräte → Bearbeiten eintragen.")
        # Energiebilanz: Verbrauch = Netz + Erzeugung − Speicherladung kann nicht deutlich negativ sein
        st = self.site or {}
        load, pv, batt, grid = (st.get(k) for k in ("load_power", "pv_power", "battery_power", "grid_power"))
        if load is not None and load < -200 and grid is not None:
            if batt is not None and pv is not None and batt > pv + max(grid, 0) + 200:
                out.append(f"Energiebilanz geht nicht auf: Speicher lädt {_kw(batt)}, Erzeugung nur {_kw(pv)} bei "
                           f"{'Einspeisung' if grid < 0 else 'Netzbezug'} – es fehlt eine Erzeugung im Energiefluss "
                           "(z. B. ein Wechselrichter, der in der PV-Summe des anderen Energiemanagers nicht enthalten ist) "
                           "oder ein Speicherwert ist falsch.")
            else:
                out.append(f"Hausverbrauch rechnerisch negativ ({_kw(load)}): Netz + Erzeugung − Speicherladung ergibt weniger "
                           "als 0 – eine Erzeugung fehlt im Energiefluss oder das Vorzeichen des Netzzählers ist falsch.")
        return out

    # ------------------------------------------------------------------ Netzausfall und Ausfall des Netzzählers
    def _grid(self) -> float | None:
        """Netzleistung für die Regelung: None, wenn sie unbekannt ist oder das Netz fehlt (Inselbetrieb) – sonst würde
        die Regelung auf einen Zähler warten, der sich nicht mehr bewegt."""
        return None if self.island else self.site.get("grid_power")

    def _flex_loads(self) -> float:
        return sum(self.site.get(k) or 0.0 for k in ("ev_power", "heater_power", "switch_power"))

    def _grid_state(self) -> None:
        grid = self.site.get("grid_power")
        devs = [d for d in self.flow_devices if d.island]
        # Nur wer Leistung abgibt, versorgt das Haus: ein zweiter Wechselrichter im selben Notstromkreis misst die
        # erhöhte Frequenz mit, schaltet sich aber nicht zu
        names = [d.name for d in devs if d.v("ac_power") is None or d.v("ac_power") > ISLAND_SUPPLY_W]
        if self.island and not devs and any(d.id in self._island_ids and not d.state.online for d in self.flow_devices):
            # Wechselrichter antwortet gerade nicht: Insel gilt weiter, bis er oder der Netzzähler das Netz meldet
            devs, names = [d for d in self.flow_devices if d.id in self._island_ids], self.island_names
        # Zeigt der Netzzähler Leistung, ist das Netz da: dann gilt nur das einzelne Gerät als Insel
        island = bool(devs) and (grid is None or abs(grid) <= 100)
        self.island_names, self._island_ids = (names, {d.id for d in devs}) if island else ([], set())
        if island != self.island:
            self.island = island
            log.warning("Inselbetrieb %s", f"erkannt ({', '.join(d.name for d in devs)})" if island else "beendet")
            if island:
                self._island_since = time.monotonic()
        # Beginn erst melden, wenn der Versorger feststeht (Umschaltung dauert rund 10 s)
        report = island and (bool(names) or time.monotonic() - self._island_since > ISLAND_REPORT_S)
        if report != self._island_reported and (report or not island):
            self._island_reported = report
            if self.on_island:
                try:
                    self.on_island(names if island else None)
                except Exception:                            # noqa: BLE001
                    log.exception("Meldung Inselbetrieb")
        if island or not any(d.cfg.grid_meter for d in self.flow_devices):
            self._hold_pv = self._hold_batt = None           # nach einem Netzausfall gelten alte Werte nicht mehr
            self.meter_loss = None
        elif grid is not None:
            if self.meter_loss:
                log.info("Netzzähler liefert wieder Werte")
            self.meter_loss = None
            self._hold_loads = self._flex_loads()
        elif self.meter_loss is None:
            self.meter_loss = {"since": time.monotonic(), "pv": None, "battery": None}
            log.warning("Netzzähler ausgefallen – Netzleistung unbekannt")

    def _held(self, cfg, value: float | None) -> tuple[bool, str]:
        """Gilt bei ausgefallenem Netzzähler noch der letzte Wert? (Wartezeit oder „letzten Wert halten“)"""
        if self.meter_loss is None or value is None:
            return False, ""
        left = cfg.meter_loss_wait_s - (time.monotonic() - self.meter_loss["since"])
        if left > 0:
            return True, f"noch {left:.0f} s letzter Wert"
        return cfg.meter_loss_action == "hold", "letzter Wert wird gehalten"

    def _loads_dropped(self) -> float:
        """So viel weniger nehmen Wallboxen, Heizstäbe und Schalter seit dem Ausfall ab (Überschuss unbekannt → aus)."""
        return max(0.0, self._hold_loads - self._flex_loads())

    def _site_values(self) -> dict:
        online = [d for d in self.flow_devices if d.state.online]
        meters = [d for d in online if d.cfg.grid_meter and d.meter_power is not None]
        configured_meters = [d for d in self.flow_devices if d.cfg.grid_meter]
        grid = sum(d.meter_power for d in meters) if meters and len(meters) == len(configured_meters) else None
        # Hybridwechselrichter als Netzzähler: dort ist es die Blindleistung des Geräts, nicht die am Netzanschluss
        qs = [d.v("reactive_power") if d.kind in ("meter", "ems") else None for d in meters]
        grid_q = sum(qs) if grid is not None and qs and all(q is not None for q in qs) else None
        gens = [d for d in online if d.kind in ("inverter", "hybrid", "ems") and d.flow_pv]   # ems: Fremd-EMS
        # Werte ohne passendes Gerät bleiben None (keine Nullreihen in Anzeige und Aufzeichnung)
        loads = {k: sum(d.load_power for d in online if d.kind == k) if any(d.kind == k for d in online) else None
                 for k in ("wallbox", "heater", "switch", "heatpump")}
        heat = None if loads["heater"] is None and loads["heatpump"] is None else \
            (loads["heater"] or 0.0) + (loads["heatpump"] or 0.0)
        pv = sum(d.v("pv_power") if d.v("pv_power") is not None
                 else (d.v("ac_power") or 0) if d.kind == "inverter" else 0 for d in gens)
        ac = sum(d.v("ac_power") or 0 for d in gens)
        batts = [d for d in online if d.v("battery_power") is not None and d.kind != "meter" and d.flow_battery]
        batt = sum(d.v("battery_power") for d in batts)
        socs = [(d.v("battery_soc"), d.cfg.battery.capacity_wh or d.max_charge or 1)
                for d in online if d.v("battery_soc") is not None and d.flow_battery]
        soc = sum(s * w for s, w in socs) / sum(w for _, w in socs) if socs else None
        return {
            "grid_power": grid,
            "grid_reactive_power": grid_q,
            "pv_power": pv if gens else None,
            "inverter_ac_power": ac if gens else None,
            "battery_power": batt if batts else None,
            "battery_soc": soc,
            "load_power": (grid + ac) if grid is not None else None,
            "ev_power": loads["wallbox"],
            "heater_power": heat,                                   # Heizung gesamt (Heizstab + Wärmepumpe)
            "heatpump_power": loads["heatpump"],
            "switch_power": loads["switch"],
            "devices_online": sum(1 for d in self.devices if d.state.online),
            "devices_total": len(self.devices),
            "timestamp": time.time(),
        }

    # ------------------------------------------------------------------ Netzbetreibervorgaben
    def read_source(self, src: str):
        """EMS-Wert für einen digitalen Eingang: dev:<messreihe>:<wert>|online, site:<wert>, blk:<id>[.<ausgang>],
        logic:<id>. None = nicht lesbar (Gerät offline, Wert fehlt)."""
        if src.startswith("dev:"):
            parts = src.split(":", 2)
            if len(parts) != 3:
                return None
            d = next((x for x in self.devices if x.series_id == parts[1]), None)
            if d is None:
                return None
            if parts[2] == "online":
                return 1 if d.state.online else 0
            if not d.state.online:
                return None
            v = d.v(parts[2])           # sonst Rohpunkt des Geräts (z. B. digitaler Eingang eines Energiemanagers)
            return v if v is not None else d.driver.last.get(parts[2])
        if src.startswith("site:"):
            return self.site.get(src[5:])
        if self.logic is not None and src.startswith(("blk:", "logic:")):
            key = "blk:" + src.split(":", 1)[1]
            return self.logic.values.get(key if "." in key else key + ".out")
        return None

    def grid_rated_w(self) -> float | None:
        """Bezugsgröße für %-Vorgaben: eingestellte Anlagenleistung oder Summe der Wechselrichter."""
        go = self.cfg.grid_operator
        if go.rated_w:
            return float(go.rated_w)
        total = sum(d.rated_power or 0 for d in self.devices if d.kind in ("inverter", "hybrid"))   # auch Monitoring-Geräte
        return float(total) or None

    def _grid_operator(self) -> dict | None:
        go = self.cfg.grid_operator
        active = self.gridop.evaluate(go, self.read_source, self.grid_rated_w())
        if active is None or active.get("free"):
            self.targets.pop("grid_operator_w", None)
            return None
        self.targets["grid_operator_w"] = None if active["limit_w"] is None else round(active["limit_w"])
        return active

    def _grid_export_limit(self) -> float | None:
        gl = self.grid_limit
        if gl and gl.get("limit_w") is not None and gl.get("target") == "feed_in":
            return float(gl["limit_w"])
        return None

    def _grid_block(self, logic_targets: dict) -> None:
        """Verbrauchersperre: überschreibt Überschussverteilung, Lastmanagement und Logik-Bausteine."""
        gl = self.grid_limit
        if gl and not gl.get("block_loads") and gl.get("ev_max_w") is not None:
            self._grid_ev_cap(float(gl["ev_max_w"]), gl["label"], logic_targets)
        if not gl or not gl.get("block_loads"):
            return
        only = set(self.cfg.grid_operator.block_devices)
        self._block_loads(logic_targets, f"Netzbetreiber: gesperrt ({gl['label']})", lambda d: not only or d.id in only)

    def _block_loads(self, logic_targets: dict, label: str, match) -> None:
        """Steuerbare Verbraucher abschalten, für die match(Gerät) gilt – auch von der Logik gesteuerte."""
        def params(d):
            c = CONTROL_OF[d.kind]
            if c == "charge":
                return c, {"enabled": False, "amps": d.cfg.loadpoint.min_current, "phases": 0}
            if c == "power":
                return c, {"watts": 0, "stage": 0}
            if c == "switch":
                return c, {"on": False}
            return c, {"state": 1}

        planned = set()
        for p in self.flex.plans:
            if not match(p.device):
                continue
            planned.add(p.device.id)
            c, prm = params(p.device)
            if c == "charge" and p.params:
                prm["phases"] = p.params.get("phases", 0)
            p.control, p.params, p.note = c, prm, label
            p.planned_w = 0.0 if c != "sg_ready" else min(p.current_w, p.planned_w)
            p.device.flex = {**(p.device.flex or {}), "planned_w": round(p.planned_w), "note": label}
        for d in self.flow_devices:
            if (d.kind not in FLEX_KINDS or d.id in planned or not match(d)
                    or not d.state.online or not d.cfg.control.active or not d.can(CONTROL_OF[d.kind])):
                continue
            logic_targets[d.id] = params(d)          # auch von der Logik gesteuerte Geräte sperren
            d.flex = {**(d.flex or {}), "note": label}

    def _grid_ev_cap(self, cap_w: float, stage: str, logic_targets: dict) -> None:
        """Reduzierte Ladeleistung (S_red): alle ladenden Wallboxen zusammen höchstens cap_w; die Leistung wird
        gleichmäßig aufgeteilt, reicht sie nicht für den Mindeststrom, wird auf 1 Phase umgeschaltet oder pausiert."""
        label = f"Netzbetreiber: Laden reduziert ({stage})"
        plans = {p.device.id: p for p in self.flex.plans if CONTROL_OF.get(p.device.kind) == "charge"}
        wbs = [d for d in self.flow_devices if d.kind == "wallbox" and d.state.online and d.cfg.control.active and d.can("charge")]
        if not wbs:
            return
        share = cap_w / len(wbs)
        for d in wbs:
            lp = d.cfg.loadpoint
            p = plans.get(d.id)
            cur = (p.params if p and p.params is not None else None) or (logic_targets.get(d.id) or (None, None))[1]
            if p is None and cur is None:
                continue                                   # nicht vom EMS gesteuert
            want = dict(cur or {"enabled": True, "amps": lp.max_current, "phases": lp.phases})
            if not want.get("enabled", True):
                continue
            ph = want.get("phases") or lp.phases
            amps = min(float(want.get("amps") or lp.max_current), share / (ph * lp.voltage))
            if amps < lp.min_current and ph == 3 and lp.phase_switching and share / lp.voltage >= lp.min_current:
                ph, amps = 1, min(lp.max_current, share / lp.voltage)
            new = {**want, "phases": ph, "amps": round(amps, 1)} if amps >= lp.min_current else \
                {"enabled": False, "amps": lp.min_current, "phases": 0}
            planned = 0.0 if not new.get("enabled", True) else new["amps"] * new["phases"] * lp.voltage
            if p is None and new == want:
                continue
            if p is not None:
                if p.params is not None and new == want:
                    continue                                # liegt schon darunter
                p.control, p.params, p.note = "charge", new, label
                p.planned_w = planned
            else:
                logic_targets[d.id] = ("charge", new)
            d.flex = {**(d.flex or {}), "planned_w": round(planned), "note": label}

    def _grid_check(self) -> None:
        """Wird die Vorgabe eingehalten? Einspeisung bzw. Erzeugung gegen die Grenze prüfen."""
        gl = self.grid_limit
        if not gl or gl.get("limit_w") is None:
            self.gridop.check(None, None, None, 0)
            return
        if gl["target"] == "feed_in":
            grid = self.site.get("grid_power")
            measured = None if grid is None else -grid
        else:
            measured = self.site.get("inverter_ac_power")
        rated = self.grid_rated_w()
        if self.gridop.check(measured, gl["limit_w"], rated, self.cfg.grid_operator.check_s) and self.on_grid_violation:
            try:
                self.on_grid_violation(gl, measured)
            except Exception:                            # noqa: BLE001
                log.exception("Meldung Netzbetreibervorgabe")

    def grid_status(self) -> dict:
        st = self.gridop.status(self.cfg.grid_operator)
        st["rated_w"] = self.grid_rated_w()
        st["controllable"] = [d.name for d in self.flow_devices if d.can_limit_pv]
        st["pv_limit_w"] = self.targets.get("pv_limit_total_w")
        gl = self.grid_limit
        warn = []
        if gl and gl.get("limit_w") is not None and not st["controllable"]:
            warn.append("Kein steuerbarer Wechselrichter – die Wirkleistungsgrenze kann nicht umgesetzt werden "
                        "(Gerät: Regelung und PV-Begrenzung freigeben)")
        if gl and gl.get("limit_w") is not None and gl["target"] == "feed_in" and self.site.get("grid_power") is None:
            warn.append("Netzleistung unbekannt – Erzeugung wird auf die Einspeisegrenze begrenzt")
        if gl and gl.get("no_rated"):
            warn.append("Anlagenleistung unbekannt – die %-Vorgabe kann nicht umgerechnet werden. Bitte die "
                        "Anlagenleistung eintragen oder die Nennleistung der Wechselrichter angeben.")
        st["warnings"] = warn
        return st

    # ------------------------------------------------------------------ Peak Shaving
    def _import_limit(self) -> float | None:
        """Erlaubter Netzbezug in diesem Augenblick. Mit Viertelstunden-Bewertung darf kurz mehr bezogen werden,
        solange der 15-Minuten-Mittelwert unter der Grenze bleibt. Mit „anheben“ zählt die bisherige Monatsspitze
        (eine niedrigere Viertelstunde spart dann kein Netzentgelt mehr)."""
        site, peak = self.cfg.site, getattr(self.cfg, "peak", None)
        self.peak_base_w = None
        found: list[tuple[float, float]] = []           # (Grenze, in diesem Augenblick erlaubt)
        if site.max_import_w is not None:
            limit = float(site.max_import_w)
            if site.peak_auto_raise and self.quarter.month_peak_kw:
                limit = max(limit, self.quarter.month_peak_kw * 1000.0)
            found.append((limit, self.quarter.allowed_w(limit) if site.peak_quarter else limit))
        if peak is not None and peak.enabled:           # Vorlage „Netzspitze 2027“: immer Viertelstundenmittel
            limit = float(peak.limit_w)
            if peak.auto_raise and self.quarter.month_peak_kw:
                limit = max(limit, self.quarter.month_peak_kw * 1000.0)
            self.peak_base_w = limit
            found.append((limit, self.quarter.allowed_w(limit)))
        if not found:
            self.targets.pop("import_limit_base_w", None)
            self.targets.pop("import_limit_w", None)
            return None
        base, limit = min(b for b, _ in found), min(a for _, a in found)
        self.targets["import_limit_base_w"] = round(base)
        self.targets["import_limit_w"] = round(limit)
        return limit

    # ------------------------------------------------------------------ Vorlage „Netzspitze 2027“
    def _min_soc(self, d) -> float:
        """Entladegrenze eines Speichers: Mindest-SOC bzw. Notstromreserve; mit der Vorlage „Netzspitze“ mindestens
        deren Entladegrenze."""
        p, low = self.cfg.peak, d.reserve_soc
        return max(low, p.floor_soc) if p.enabled else low

    def _backup_hold(self, d) -> bool:
        """Notstromreserve erreicht (Speicher, die nur Betriebsarten kennen)? Freigabe erst 2 % darüber."""
        soc = d.v("battery_soc")
        hold = (d.backup_reserve is not None and soc is not None
                and soc <= d.reserve_soc + (2.0 if d.id in self._backup_held else 0.0))
        (self._backup_held.add if hold else self._backup_held.discard)(d.id)
        return hold

    def _peak_state(self) -> str | None:
        """normal: Eigenverbrauch · hold: Speicher deckt nur Spitzen über der Grenze · recharge: zusätzlich langsam
        nachladen. Hold gilt ab der Reserve, Nachladen ab recharge_soc bis wieder zur Reserve."""
        p, soc = self.cfg.peak, self.site.get("battery_soc")
        if not p.enabled or self.cfg.battery_control.mode != "self_consumption":
            return None
        if soc is None:
            return "hold" if self.peak_state in ("hold", "recharge") else "normal"
        if soc <= p.recharge_soc or (self.peak_state == "recharge" and soc < p.reserve_soc):
            return "recharge"
        if soc <= p.reserve_soc or (self.peak_state in ("hold", "recharge") and soc <= p.reserve_soc + 0.5):
            return "hold"
        return "normal"

    def _peak_reserve(self, total: float) -> float:
        """Reserve halten bzw. nachladen: Das Haus wird bis zur Grenze aus dem Netz versorgt, der Speicher bekommt beim
        Nachladen höchstens Grenze − Verbrauch. Spitzen darüber zieht danach die Bezugsgrenze ab."""
        if self.peak_state not in ("hold", "recharge"):
            return total
        p = self.cfg.peak
        if self.peak_state == "hold":
            if total <= 0:
                self.battery_note = f"Reserve für Netzspitzen ({p.reserve_soc:g} %) – Verbrauch aus dem Netz"
            return max(0.0, total)
        limit = self._min_none(p.limit_w, self.import_limit_w)
        fill = max(0.0, self._batt_loop.steer(limit, self.cfg.battery_control.gain))
        if fill > total:
            self.battery_note = f"Nachladen für Netzspitzen bis {p.reserve_soc:g} % (höchstens {p.limit_w:.0f} W Netzbezug)"
        return max(total, fill)

    def peak_status(self) -> dict | None:
        p = self.cfg.peak
        if not p.enabled:
            return None
        return {"state": self.peak_state, "limit_w": p.limit_w, "base_w": self.peak_base_w,
                "allowed_w": self.import_limit_w, "soc": self.site.get("battery_soc"), "shaving_w": round(self._shaving_w)}

    def _discharge_headroom(self) -> float:
        """Wie viel der Speicher den Netzbezug noch senken kann (Laden stoppen + maximal entladen)."""
        if self.cfg.battery_control.mode == "off":
            return 0.0
        out = 0.0
        for d in self.flow_devices:
            if not d.can_control_battery:
                continue
            soc = d.v("battery_soc")
            out += max(0.0, d.v("battery_power") or 0.0)
            if soc is None or soc > self._min_soc(d):
                out += d.max_discharge
        return out

    # ------------------------------------------------------------------ Batterie
    def battery_idle(self) -> list[str]:
        """Freigegebene Speicher, denen das EMS nichts vorgibt, weil die Speicher-Regelung auf „Aus“ steht."""
        if self.cfg.battery_control.mode != "off":
            return []
        return [d.name for d in self.flow_devices if (d.can_control_battery or d.battery_mode_only)
                and d.state.online and d.cfg.control.active and d.cfg.control.battery and not d.island]

    def _battery_mode_targets(self, block_discharge: bool = False) -> dict[str, int | None]:
        """Betriebsart für Speicher, die nur Modi kennen (1 Normal, 2 Entladen sperren,
        3 Laden aus dem Netz, 5 Entladen). None = Freigabe (Normalbetrieb des Geräts).

        Eigenverbrauch regelt das Gerät selbst; das EMS sperrt nur das Entladen, wenn ein Elektroauto
        nicht aus dem Hausspeicher geladen werden soll. Feste/externe Vorgaben: > 0 laden, < 0 entladen
        (falls vom Gerät unterstützt), 0 halten.
        """
        bc, ext_to = self.cfg.battery_control, self.cfg.external.timeout_s
        devs = [d for d in self.flow_devices if d.cfg.control.active and d.cfg.control.battery and d.battery_mode_only]
        if not devs:
            return {}
        total: float | None = None
        if bc.mode == "fixed":
            total = bc.fixed_power_w
        elif bc.mode == "external":
            total = self.external.get("battery_power_w", ext_to)
            if total is None:
                fb = self.cfg.external.fallback
                total = self._last_mode_total if fb == "hold" else (bc.fixed_power_w if fb == "fixed" else None)
            self._last_mode_total = total
        out: dict[str, int | None] = {}
        for d in devs:
            mode: int | None = None
            if not d.state.online or bc.mode == "off" or d.island:
                mode = None
            elif bc.mode == "self_consumption":
                mode = 2 if block_discharge or self._backup_hold(d) else None
                if self.peak_state in ("hold", "recharge"):
                    # Reserve: nur entladen, wenn der Bezug ohne Speicher über der Grenze läge
                    need = (self.site.get("grid_power") or 0.0) - (d.v("battery_power") or 0.0)
                    soc = d.v("battery_soc")
                    over = self.import_limit_w is not None and need > self.import_limit_w
                    mode = None if over and (soc is None or soc > self._min_soc(d)) and not self._backup_hold(d) else 2
            elif total is not None:
                soc = d.v("battery_soc")
                if total > bc.deadband_w:
                    mode = 2 if soc is not None and soc >= d.cfg.battery.max_soc else 3
                elif total < -bc.deadband_w:
                    full_stop = soc is not None and soc <= d.reserve_soc
                    mode = 2 if full_stop else (5 if 5 in d.driver.battery_modes else None)
                else:
                    mode = 2
            if mode is not None and mode not in d.driver.battery_modes:
                mode = None
            out[d.id] = mode
        return out

    def _charge_delayed(self, soc: float | None) -> bool:
        """Netzdienliches Laden: vor der eingestellten Uhrzeit (morgens) nicht aus PV laden."""
        bc = self.cfg.battery_control
        if not bc.charge_delay_until or soc is None or soc < bc.charge_delay_min_soc:
            return False
        try:
            hh, mm = (int(x) for x in bc.charge_delay_until.split(":")[:2])
        except ValueError:
            return False
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(self.cfg.site.timezone))
        return (now.hour, now.minute) < (hh, mm)

    # ------------------------------------------------------------------ PV-Prognose
    def _battery_energy(self) -> dict | None:
        """Kapazität, Energie bis max_soc und über min_soc der steuerbaren Speicher (Wh)."""
        cap = free = usable = 0.0
        p = self.cfg.peak

        def keep(d):                            # Reserve für Netzspitzen zählt nicht als nutzbar
            low = d.reserve_soc
            return max(low, p.reserve_soc) if p.enabled else low
        for d in self.flow_devices:
            if not d.can_control_battery:
                continue
            c, soc = d.cfg.battery.capacity_wh or 0.0, d.v("battery_soc")
            if c <= 0 or soc is None:
                continue
            cap += c
            free += max(0.0, d.cfg.battery.max_soc - soc) / 100 * c
            usable += max(0.0, soc - keep(d)) / 100 * c
        if cap <= 0:
            return None
        min_soc = sum(keep(d) * (d.cfg.battery.capacity_wh or 0) for d in self.flow_devices
                      if d.can_control_battery) / cap
        max_soc = sum(d.cfg.battery.max_soc * (d.cfg.battery.capacity_wh or 0) for d in self.flow_devices
                      if d.can_control_battery) / cap
        return {"capacity_wh": cap, "free_wh": free, "usable_wh": usable, "min_soc": min_soc, "max_soc": max_soc}

    def _forecast_plan(self) -> dict | None:
        fc = self.forecast
        if fc is None or not fc.active:
            return None
        now = time.time()
        if self._fc_plan is None or now - self._fc_plan[0] > 60:
            self._fc_plan = (now, fc.plan(now))
        return self._fc_plan[1]

    def _grid_charge_target(self, configured: float, plan: dict | None, energy: dict | None) -> float:
        """Netzladeziel mit Prognose: nur so weit laden, dass der Bedarf bis zum nächsten PV-Überschuss
        gedeckt ist, und Platz für den erwarteten Überschuss freihalten (höchstens das eingestellte Ziel)."""
        fcfg = self.cfg.forecast
        if not plan or not energy or not fcfg.adapt_grid_charge:
            return configured
        cap = energy["capacity_wh"]
        need = energy["min_soc"] + plan["bridge_need"] / cap * 100
        room = energy["max_soc"] - plan["next_surplus"] / cap * 100
        return round(max(0.0, min(configured, max(need, room))), 1)

    def _forecast_delay(self, soc: float | None, plan: dict | None, energy: dict | None) -> str | None:
        """Laden verzögern, solange der restliche PV-Überschuss des Tages den Speicher sicher füllt."""
        fcfg, bc = self.cfg.forecast, self.cfg.battery_control
        if not plan or not energy or not fcfg.adapt_charge_delay or soc is None or soc < bc.charge_delay_min_soc:
            return None
        free = energy["free_wh"]
        if free <= 0 or plan["remaining_surplus"] < free * (1 + fcfg.delay_margin_pct / 100):
            return None
        return (f"Laden verzögert: Prognose {plan['remaining_surplus'] / 1000:.1f} kWh Überschuss, "
                f"Speicher braucht {free / 1000:.1f} kWh")

    def _tariff_and_delay(self, total: float) -> float:
        """Eigenverbrauch ergänzen: Netzladen in günstigen Stunden, verzögertes Laden am Morgen."""
        bc = self.cfg.battery_control
        soc = self.site.get("battery_soc")
        self._delay_active = False
        plan = self._forecast_plan()
        energy = self._battery_energy() if plan else None
        target = self._grid_charge_target(bc.grid_charge_target_soc, plan, energy)
        fc_delay = self._forecast_delay(soc, plan, energy) if total > 0 else None
        self.forecast_info = {"plan": plan, "grid_charge_target_soc": target,
                              "delay": fc_delay is not None,
                              "capacity_missing": energy is None} if plan else None
        cheap = False
        if bc.tariff == "manual":
            cheap = self.tariff.price_now() == 0.0          # innerhalb der Niedertarifzeit
        elif bc.tariff != "none" and (bc.grid_charge_hours > 0 or bc.grid_charge_max_price_ct is not None):
            cheap = self.tariff.cheapest_now(bc.grid_charge_hours, max_price=bc.grid_charge_max_price_ct)
        self.tariff.cheap = cheap
        if cheap and soc is not None and soc < target and bc.grid_charge_power_w > 0:
            price = self.tariff.price_now()
            self.battery_note = (f"Netzladen bis {target:.0f} % (günstiger Tarif"
                                 + (f", {price:.1f} ct/kWh" if price is not None else "")
                                 + (", Prognose" if target < bc.grid_charge_target_soc else "") + ")")
            return max(total, bc.grid_charge_power_w)
        if cheap and plan and target < bc.grid_charge_target_soc and soc is not None and soc < bc.grid_charge_target_soc:
            self.battery_note = (f"Netzladen nur bis {target:.0f} %: Prognose füllt den Speicher "
                                 f"({plan['next_surplus'] / 1000:.1f} kWh Überschuss erwartet)")
        if total > 0 and (self._charge_delayed(soc) or fc_delay):
            self._delay_active = True
            limit = bc.charge_delay_export_w if bc.charge_delay_export_w is not None else self.export_p_limit(self.site_export_limit())
            allowed = max(0.0, self._batt_loop.steer(-limit)) if limit is not None else 0.0    # nur, was über limit ins Netz ginge
            note = fc_delay if fc_delay and not self._charge_delayed(soc) else f"Laden verzögert bis {bc.charge_delay_until}"
            self.battery_note = note + (f" (lädt nur Einspeisung über {limit:.0f} W)" if limit is not None else "")
            return min(total, allowed)
        return total

    def _battery_targets(self, flex_delta: float = 0.0, block_discharge: bool = False
                         ) -> tuple[dict[str, float | None], float]:
        bc, ext_to = self.cfg.battery_control, self.cfg.external.timeout_s
        ctrl = [d for d in self.flow_devices if d.can_control_battery and not d.island]   # Insel: regelt selbst
        all_batt = [d for d in self.flow_devices if "battery_power" in d.driver.capabilities and d.cfg.control.battery]
        release = {d.id: None for d in all_batt}
        rising = self._pv_rising()
        self._batt_charge_reserve = 0.0
        self.battery_note = None
        self.forecast_info = None
        self._delay_active = False
        self._shaving_w = 0.0
        self._dc_delta_w = 0.0
        if bc.mode == "off" or not ctrl:
            self._batt_self = {}
            self.targets["battery_total_w"] = None
            self._last_batt_total = self._hold_batt = None
            self._batt_ordered = {}
            self._batt_loop.reset()
            if self.island and bc.mode != "off":
                self.battery_note = "Inselbetrieb: Wechselrichter regelt den Speicher selbst"
            return release, 0.0

        grid = self._grid()
        self._watch_self_charge(ctrl, grid)
        own = [d for d in ctrl if self._charges_itself(d)]    # hört gerade nicht auf das EMS: zählt wie ein Verbraucher
        ctrl = [d for d in ctrl if d not in own]
        self._battery_follow(ctrl)
        actual = sum(d.v("battery_power") or 0 for d in ctrl)
        if grid is not None:
            grid += flex_delta          # gleich wegfallende Last von Wallboxen/Heizstäben/Schaltern
            grid -= rising
            self._batt_loop.update(self._batt_ordered, {d.id: d.v("battery_power") or 0.0 for d in ctrl}, grid,
                                   self.cfg.site.control_interval_s, max(bc.track_w, 0.0), self.site.get("pv_power"))
        else:
            self._batt_loop.reset()
        steer = self._batt_loop.steer   # Vorgabe, die am Zähler den Zielwert ergibt (nur mit gültigem Netzwert)
        total: float | None

        if bc.mode == "fixed":
            total = bc.fixed_power_w
        elif bc.mode == "external":
            total = self.external.get("battery_power_w", ext_to)
            if total is None:
                fb = self.cfg.external.fallback
                total = self._last_batt_total if fb == "hold" else (bc.fixed_power_w if fb == "fixed" else None)
        else:  # self_consumption
            target = self.external.get("grid_target_w", ext_to)
            if target is None:
                # Regelpunkt: leichte Einspeisung halten (Netz + = Bezug)
                target = bc.grid_target_w - max(0.0, self.cfg.site.control_point_w or 0.0)
            if grid is None:
                total = self._battery_without_meter()
            else:
                total = steer(target, bc.gain)
                # Regel-Offset: beim Laden aus Überschuss die Mindesteinspeisung nicht in den Speicher laden
                offset = 0.0 if self.flex.battery_first else max(0.0, self.cfg.site.surplus_offset_w or 0.0)
                if offset and total > 0:
                    total = min(total, max(0.0, steer(target - offset, bc.gain)))
                total = self._tariff_and_delay(total)
                total = self._peak_reserve(total)

        if total is None:
            self.targets["battery_total_w"] = None
            self._last_batt_total = None
            self._batt_ordered = {}
            return release, 0.0

        # Bezugsgrenze (Peak Shaving): bei zu hohem Netzbezug Batterie entladen bzw. weniger laden
        # (auch Netzladen des Speichers wird so begrenzt)
        if self.import_limit_w is not None and grid is not None:
            most = steer(self.import_limit_w)
            if total > most:
                total = most
                if self.peak_state in ("hold", "recharge") and total < 0:
                    self._shaving_w = -total
                    self.battery_note = f"Netzspitze: Speicher deckt {-total:.0f} W über der Bezugsgrenze"
        # Einspeisegrenze: übernimmt die Batterie nur, wenn keine PV-Abregelung die Grenze halten kann
        pv_handles_export = (self.cfg.pv_control.mode == "export_limit"
                             and any(d.can_limit_pv for d in self.flow_devices))
        if (self.site_export_limit() is not None and grid is not None
                and bc.mode != "self_consumption" and not pv_handles_export):
            total = max(total, steer(-self.export_p_limit(self.site_export_limit())))

        if block_discharge and total < 0:
            total = 0.0                 # Hausspeicher nicht in das Elektroauto entladen (buffer_soc)
            if self.peak_base_w is not None and self.import_limit_w is not None and grid is not None:
                # Vorlage „Netzspitze“: was nach dem Drosseln der Verbraucher über der Grenze bleibt, deckt der Speicher
                total = min(0.0, steer(self.import_limit_w))

        # Netzbetreibervorgabe (Einspeisung): Speicher darf nicht über die Grenze ins Netz entladen;
        # ohne steuerbare Wechselrichter nimmt er zusätzlich Überschuss auf
        go_export = self._grid_export_limit()
        if go_export is not None and grid is not None:
            over = steer(-go_export) - total
            if over > 0:
                total += over if not any(d.can_limit_pv for d in self.flow_devices) else min(over, max(0.0, -total))

        units = [BatteryUnit(d.id, d.v("battery_soc"), self._min_soc(d), d.cfg.battery.max_soc,
                             self._battery_cap(d, 1), self._battery_cap(d, -1), d.cfg.battery.backup, d.max_charge,
                             self._is_low(d)) for d in ctrl]
        alloc = allocate_battery(total, units, bc.balance_soc, bc.backup_share_pct / 100,
                                 bc.backup_charge_pct / 100, bc.backup_charge_soc)
        held = [d for d in ctrl if d.backup_reserve is not None
                and d.v("battery_soc") is not None and d.v("battery_soc") <= self._min_soc(d)]
        if total < 0 and held and self.battery_note is None:
            self.battery_note = f"Notstromreserve {self._min_soc(held[0]):g} % in {held[0].name} wird gehalten"
        for d in ctrl:
            lag = self._batt_lag.get(d.id)
            if self.battery_note is None and lag and lag["cap"] is not None and lag["dir"] * alloc[d.id] > 100 \
                    and lag["act"] < 0.2 * lag["want"]:
                self.battery_note = (f"{d.name} {'lädt' if lag['dir'] > 0 else 'entlädt'} nur mit {max(0.0, lag['act']):.0f} W statt "
                                     f"{lag['want']:.0f} W" + (" – der Rest geht an die anderen Speicher" if len(ctrl) > 1 else ""))
        for d in own:
            alloc[d.id] = 0.0
            self.battery_note = (f"{d.name} lädt von selbst mit {_kw(d.v('battery_power') or 0)} aus dem Netz"
                                 + (" – die anderen Speicher helfen aus" if ctrl else ""))
        alloc_total = sum(alloc.values())
        if bc.mode == "self_consumption":
            chargeable = sum(u.max_charge for u in units if (u.soc if u.soc is not None else 50) < u.max_soc)
            # verzögertes Laden: Spielraum nicht für Verbraucher sperren (Phase 1)
            self._batt_charge_reserve = 0.0 if self._delay_active else max(0.0, chargeable - alloc_total)
        self.targets["battery_total_w"] = round(alloc_total, 1)
        self._last_batt_total = alloc_total
        self._batt_ordered = alloc
        if grid is not None:
            self._hold_batt = alloc_total if bc.mode == "self_consumption" else None
        # DC-gekoppelte Speicher ändern die AC-Abgabe ihres Wechselrichters selbst (für die PV-Grenze herausrechnen)
        self._dc_delta_w = sum(alloc[d.id] - (d.v("battery_power") or 0) for d in ctrl if d.driver.limit_is_ac)
        targets: dict[str, float | None] = {**release, **alloc}
        return targets, alloc_total - actual

    def _is_low(self, d: Device) -> bool:
        """Fast leer? Dann wird der Speicher zuerst geladen. Beginnt auf halber Höhe, damit er nicht ständig umschaltet."""
        lift, soc = self.cfg.battery_control.low_first_pct, d.v("battery_soc")
        low = lift > 0 and soc is not None and soc < self._min_soc(d) + (lift if self._batt_low.get(d.id, True) else lift / 2)
        self._batt_low[d.id] = low
        return low

    def _charges_itself(self, d: Device) -> bool:
        return bool(self._batt_self.get(d.id, {}).get("on"))

    def _watch_self_charge(self, ctrl: list[Device], grid: float | None) -> None:
        """Erkennt Speicher, die bei Netzbezug deutlich mehr laden als vorgegeben (Tiefentladeschutz des Wechselrichters, Eingriff
        über die Hersteller-App). Das EMS kann sie gerade nicht führen; ihre Ladung darf den Regler nicht mitziehen, sonst
        verlangt er von den anderen Speichern ebenfalls Laden. Verglichen wird mit der höchsten Vorgabe der letzten SELF_CHARGE_S:
        Zieht eine Wolke auf, sinkt die Vorgabe laufend, und ein träger Speicher liegt die ganze Zeit darüber."""
        now, ids = time.monotonic(), {d.id for d in ctrl}
        self._batt_self = {k: v for k, v in self._batt_self.items() if k in ids}
        for d in ctrl:
            sp, power, s = d.batt_sp.value, d.v("battery_power"), self._batt_self.get(d.id)
            told = self._batt_told[d.id] = [(t, w) for t, w in self._batt_told.get(d.id, ()) if now - t <= SELF_CHARGE_S]
            told.append((now, sp or 0.0))
            if sp is None or power is None or power <= max(0.0, *(w for _, w in told)) + SELF_CHARGE_W:
                self._batt_self.pop(d.id, None)
            elif s is None or (not s["on"] and (grid is None or grid < 300)):
                self._batt_self[d.id] = {"on": False, "since": now, "export": None}
            elif not s["on"]:
                if now - s["since"] >= SELF_CHARGE_S:
                    s["on"] = True
                    log.warning("%s lädt von selbst mit %.0f W aus dem Netz (SOC %s)", d.name, power, d.v("battery_soc"))
                    if self.on_self_charge:
                        self.on_self_charge(d, power)
            elif grid is None or grid > -500:
                s["export"] = None
            else:                                             # es wird eingespeist: Überschuss ist da, wieder normal regeln
                s["export"] = s["export"] or now
                if now - s["export"] >= SELF_CHARGE_S:
                    del self._batt_self[d.id]

    def _battery_follow(self, ctrl: list[Device]) -> None:
        """Merkt sich Speicher, die ihre Vorgabe dauerhaft nicht erreichen (eigene Grenze, fast voll, kalt, gesperrt).

        Sie werden mit dem gerechnet, was sie wirklich leisten, damit der Rest an die anderen Speicher geht statt ins Netz.
        Etwas Spielraum bleibt: nimmt der Speicher wieder mehr, wächst die Grenze mit. Wer gar nichts leistet, bekommt nach
        BATT_RETRY_S einen neuen Versuch mit voller Vorgabe. Bleibt das Verhältnis auch bei kleinerer Vorgabe gleich, ist es
        keine Grenze, sondern ein Verlust oder Messfehler (loss): Dann wird nicht gebremst, das gleicht der Regler aus.
        """
        now = time.monotonic()
        self._batt_lag = {d.id: self._batt_lag[d.id] for d in ctrl if d.id in self._batt_lag}
        for d in ctrl:
            sp, power = d.batt_sp.value, d.v("battery_power")
            if not sp or power is None:
                continue
            sign, want = (1 if sp > 0 else -1), abs(sp)
            lag = self._batt_lag.get(d.id)
            if lag is None or lag["dir"] != sign:
                lag = self._batt_lag[d.id] = {"dir": sign, "since": None, "cap": None, "want": 0.0, "act": 0.0, "at": now,
                                               "at_want": 0.0, "ratio": 0.0, "loss": None}
            act = lag["act"] = power * sign
            reach = max(0.0, act) + max(150.0, 0.05 * act)
            if want * (lag["loss"] or 1.0) - act > max(200.0, 0.08 * want):
                lag["since"] = now if lag["since"] is None else lag["since"]
                if now - lag["since"] >= BATT_LAG_S:
                    ratio = act / want
                    if (lag["loss"] is None and lag["cap"] is not None and ratio >= 0.8 and abs(ratio - lag["ratio"]) < 0.03
                            and want < 0.97 * lag["at_want"]):
                        lag.update(loss=ratio, cap=None, since=None)
                    else:
                        lag.update(cap=reach, want=want, at=now, at_want=want, ratio=ratio, loss=None)
                        self._batt_loop.forget()              # die Abweichung ist jetzt erklärt
                    continue
            else:
                lag["since"] = None
                if act >= 150:
                    lag["want"] = want                        # kommt wieder mit: keine Meldung mit der alten Vorgabe
                if lag["cap"] is not None:
                    lag["cap"] = max(lag["cap"], reach)
            if lag["cap"] is not None and act < 150 and now - lag["at"] >= BATT_RETRY_S:
                lag.update(cap=None, since=None)

    def _battery_cap(self, d: Device, sign: int) -> float:
        """Lade- (1) bzw. Entladeleistung (-1), mit der das EMS bei diesem Speicher gerade rechnen kann."""
        rated, lag = (d.max_charge if sign > 0 else d.max_discharge), self._batt_lag.get(d.id)
        return min(rated, lag["cap"]) if lag and lag["dir"] == sign and lag["cap"] is not None else rated

    def _battery_without_meter(self) -> float:
        """Speicherleistung im Eigenverbrauch, wenn der Netzzähler ausgefallen ist."""
        bc = self.cfg.battery_control
        if self.meter_loss is None:                 # kein Netzzähler eingerichtet oder Inselbetrieb
            return 0.0
        held, text = self._held(bc, self._hold_batt)
        if held:
            total = self._hold_batt
            if total < 0:                           # Verbraucher sind aus: ihren Anteil nicht ins Netz entladen
                total = min(0.0, total + self._loads_dropped())
        else:
            total, text = bc.meter_loss_power_w, "Ersatzwert"
        if total < 0 and self._grid_export_limit() is not None:
            total, text = 0.0, "nicht entladen (Netzbetreibervorgabe)"
        self.meter_loss["battery"] = text
        self.battery_note = f"Netzzähler ausgefallen: {text}"
        return total

    # ------------------------------------------------------------------ PV
    def _pv_targets(self, batt_delta: float) -> dict[str, float | None]:
        pc, ext_to = self.cfg.pv_control, self.cfg.external.timeout_s
        gl = self.grid_limit if self.grid_limit and self.grid_limit.get("limit_w") is not None else None
        # Im Inselbetrieb kann ein Gerät nicht einspeisen und muss frei regeln; nur eine Erzeugungsgrenze des
        # Netzbetreibers gilt weiter
        gen_only = gl is not None and gl["target"] != "feed_in"
        ctrl = [d for d in self.flow_devices if d.can_limit_pv and (gen_only or not d.island)]
        all_pv = [d for d in self.flow_devices if "pv_limit" in d.driver.capabilities and d.cfg.control.pv_limit]
        release = {d.id: None for d in all_pv}
        if (pc.mode == "off" and gl is None) or not ctrl:
            self.targets["pv_limit_total_w"] = None
            self._last_pv_total = self._hold_pv = self._pv_gen_cap = None
            return release

        rated_sum = sum(d.rated_power or 0 for d in ctrl)
        ctrl_ids = {d.id for d in ctrl}             # nicht regelbare Erzeuger (Laden eines AC-Speichers zählt nicht negativ)
        uncontrolled = sum(max(0.0, d.pv_basis) for d in self.flow_devices
                           if d.kind in ("inverter", "hybrid") and d.state.online and d.id not in ctrl_ids
                           and (gen_only or not d.island))
        limits: list[float] = []    # Grenzen der Erzeugung: gelten unabhängig vom Verbrauch
        feed_in: list[float] = []   # aus einer Einspeisegrenze: steigen mit dem Verbrauch
        by_meter = None             # Grenze, die der Netzzähler laufend nachregelt

        ext_w = self.external.get("pv_limit_w", ext_to)
        ext_pct = self.external.get("pv_limit_pct", ext_to)
        ext_limit = None
        if ext_w is not None:
            ext_limit = ext_w
        if ext_pct is not None and rated_sum:
            p = rated_sum * ext_pct / 100.0
            ext_limit = p if ext_limit is None else min(ext_limit, p)
        if ext_limit is not None:
            limits.append(ext_limit)   # externe Vorgabe wirkt in jedem Modus als zusätzliche Obergrenze

        if pc.mode == "fixed" and pc.fixed_limit_w is not None:
            limits.append(pc.fixed_limit_w)
        elif pc.mode == "external" and ext_limit is None:
            fb = self.cfg.external.fallback
            if fb == "hold" and self._last_pv_total is not None:
                limits.append(self._last_pv_total)
            elif fb == "fixed" and pc.fixed_limit_w is not None:
                limits.append(pc.fixed_limit_w)
        elif pc.mode == "export_limit":
            max_export = self.external.get("export_limit_w", ext_to)
            max_export = self.export_p_limit(self.site_export_limit() if max_export is None
                                             else self._min_none(max_export, self._envelope_w()))
            if self._grid() is None:
                # Netzzähler ausgefallen -> letzte Grenze (Wartezeit bzw. halten) oder sichere Grenze
                held, text = self._held(pc, self._hold_pv)
                if held:
                    limits.append(max(0.0, self._hold_pv - self._loads_dropped()))
                else:
                    fs = pc.failsafe_limit_w if pc.failsafe_limit_w is not None else max_export
                    if fs is not None:
                        # Entladung AC-gekoppelter Speicher kommt am Netzanschluss dazu – außer sie steckt schon als
                        # AC-Abgabe in uncontrolled (Speicher ohne PV)
                        discharge = sum(max(0.0, -(d.batt_sp.value or 0.0)) for d in self.flow_devices
                                        if d.can_control_battery and not d.driver.limit_is_ac and not d.island
                                        and (d.id in ctrl_ids or d.v("pv_power") or not d.v("ac_power")))
                        discharge = min(discharge, max(0.0, -(self._last_batt_total or 0.0)))
                        fs = max(0.0, fs - uncontrolled - discharge)
                        limits.append(fs)
                    text = "sichere Grenze"
                if self.meter_loss is not None:
                    self.meter_loss["pv"] = text
            else:
                cap = self._export_cap(ctrl, batt_delta, max_export)
                feed_in.append(cap)
                by_meter = cap
                self._hold_pv = max(0.0, min(cap, rated_sum or float("inf")))
        if pc.mode != "export_limit":
            self._hold_pv = None

        # Netzbetreibervorgabe: höchste Priorität, als zusätzliche Obergrenze (min) – nichts kann sie lockern
        if gl is not None:
            gen_cap = max(0.0, gl["limit_w"] - uncontrolled)
            if gl["target"] == "feed_in" and self._grid() is not None:
                go_cap = min(self._export_cap(ctrl, batt_delta, gl["limit_w"]), rated_sum or float("inf"))
                # bei Einspeisegrenze 0 % darf trotzdem für den Eigenverbrauch erzeugt werden
            else:
                go_cap = gen_cap            # Erzeugung bzw. Netzleistung unbekannt (sichere Seite)
            (feed_in if gl["target"] == "feed_in" and self._grid() is not None else limits).append(go_cap)
            self.targets["grid_operator_pv_w"] = round(go_cap, 1)
        else:
            self.targets.pop("grid_operator_pv_w", None)

        self._pv_gen_cap = min(limits) if limits else None
        limits += feed_in
        if not limits:
            self.targets["pv_limit_total_w"] = None
            self._last_pv_total = None
            return release

        total = max(0.0, min(min(limits), rated_sum or float("inf")))
        units = [PvUnit(d.id, d.rated_power or 0, d.pv_basis, d.pv_sp.value) for d in ctrl]
        alloc = allocate_pv(total, units, strict=by_meter is None or min(limits) < by_meter)
        self.targets["pv_limit_total_w"] = round(total, 1)
        self._last_pv_total = total
        return {**release, **alloc}

    def export_p_limit(self, limit: float | None, measured: bool = True) -> float | None:
        """Einspeisegrenze als Wirkleistung. Im Scheinleistungs-Modus P = √(S² − Q²) mit der gemessenen
        Blindleistung am Netzanschluss; ohne Messung mit dem eingestellten cos φ (sichere Seite)."""
        site = self.cfg.site
        if limit is None or not site.export_limit_va or limit <= 0:
            return limit
        q = self.site.get("grid_reactive_power") if measured else None
        p_pf = limit * site.export_pf_min
        if q is None:
            return p_pf
        return max(0.0, (limit * limit - q * q)) ** 0.5

    def _export_cap(self, ctrl: list[Device], batt_delta: float, max_export: float) -> float:
        """PV-Gesamtgrenze, mit der die Einspeisung am Netzanschluss max_export nicht überschreitet."""
        pc = self.cfg.pv_control
        predicted = self.site.get("grid_power") + batt_delta
        actual = sum(d.pv_basis for d in ctrl)
        headroom = predicted + max_export   # > 0: mehr Einspeisung erlaubt
        # Freie Ladeleistung der Speicher als Zusatz-Spielraum (in Schritten), sonst blockieren sich
        # Batterie (hält Netz auf 0) und PV-Regelung (sieht keinen Spielraum) gegenseitig
        headroom += min(self._batt_charge_reserve, pc.ramp_up_w)
        # Entlädt der Speicher, während PV abgeregelt ist, soll PV die Entladung ersetzen
        batt_now = self.site.get("battery_power") or 0.0
        headroom += max(0.0, -(batt_now + batt_delta))
        # Mehr Ladung hinter einem AC-begrenzten Wechselrichter senkt dessen Abgabe schon von selbst
        headroom -= self._dc_delta_w
        # Verbraucher bekommen abgeregelte PV über die Überschussschätzung (flex.py, _curtailed)
        return actual + pc.gain * headroom

    # ------------------------------------------------------------------ Laufzeitänderungen
    def update_modes(self, **kw) -> None:
        pc, bc, site = self.cfg.pv_control, self.cfg.battery_control, self.cfg.site
        mapping = {
            "pv_mode": (pc, "mode"), "pv_fixed_limit_w": (pc, "fixed_limit_w"),
            "battery_mode": (bc, "mode"), "battery_fixed_power_w": (bc, "fixed_power_w"),
            "grid_target_w": (bc, "grid_target_w"),
            "max_export_w": (site, "max_export_w"), "max_import_w": (site, "max_import_w"),
        }
        if any(isinstance(v, float) and not math.isfinite(v) for v in kw.values()):
            raise ValueError("keine gültige Zahl")
        for k, v in kw.items():
            if k in mapping and v is not None:
                obj, attr = mapping[k]
                setattr(obj, attr, v)
                log.info("Einstellung geändert: %s = %s", k, v)
        if pc.mode == "export_limit" and site.max_export_w is None and not self.cfg.envelope.enabled:
            site.max_export_w = 0.0

    @staticmethod
    def _min_none(*vals):
        v = [x for x in vals if x is not None]
        return min(v) if v else None

    def _envelope_w(self) -> float | None:
        env = self.envelope
        return None if not env else env.get("limit_w")

    def site_export_limit(self) -> float | None:
        """Einspeisegrenze am Netzanschluss: feste Grenze und Hüllkurve, die strengere gilt."""
        return self._min_none(self.cfg.site.max_export_w, self._envelope_w())

    def status(self) -> dict:
        return {
            "site": self.site,
            "targets": self.targets,
            "modes": {
                "pv_mode": self.cfg.pv_control.mode,
                "pv_fixed_limit_w": self.cfg.pv_control.fixed_limit_w,
                "battery_mode": self.cfg.battery_control.mode,
                "battery_fixed_power_w": self.cfg.battery_control.fixed_power_w,
                "grid_target_w": self.cfg.battery_control.grid_target_w,
                "max_export_w": self.cfg.site.max_export_w,
                "max_import_w": self.cfg.site.max_import_w,
            },
            "quarter": self.quarter.status(self.site.get("grid_power")),
            "external": self.external.to_dict(self.cfg.external.timeout_s),
            "grid_operator": self.grid_status() if self.cfg.grid_operator.enabled else None,
            "envelope": self.envelope,
            "peak": self.peak_status(),
            "flow_warnings": self.flow_warnings(),
            "pv_braked": self.pv_braked and self.targets.get("pv_limit_total_w") is not None,
            "battery_note": self.battery_note,
            "battery_idle": self.battery_idle(),
            "island": self.island_names if self.island else None,
            "island_shed": self.island and self.cfg.site.island_shed_loads,
            "meter_loss": {"since_s": round(time.monotonic() - self.meter_loss["since"]), "pv": self.meter_loss["pv"],
                           "battery": self.meter_loss["battery"]} if self.meter_loss else None,
            "forecast": self.forecast_info,
            "tariff": self.tariff.to_dict() if self.cfg.battery_control.tariff != "none" else None,
            "flex": {"surplus_w": self.flex.surplus_w, "pv_surplus_w": self.flex.pv_surplus_w, "delta_w": round(self.flex.delta_w),
                     "battery_first": self.flex.battery_first,
                     "reserve_w": round(self.flex.reserve_w), "limits": self.flex.limits},
            "cycle": {"count": self.cycle_count, "duration_ms": round(self.last_cycle_ms, 1)},
            "devices": [{**d.to_dict(), "logic": self.logic.device_info(d.id) if self.logic is not None else None}
                        for d in self.devices],
        }
