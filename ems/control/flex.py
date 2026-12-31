"""Steuerbare Verbraucher: Wallboxen, Heizstäbe, Schalter – plus Lastmanagement je Zähler.

Überschuss-Berechnung:
  S = -Netz + aktuelle Leistung aller steuerbaren Verbraucher
      + Ladeleistung des Hausspeichers, falls SOC >= priority_soc (Speicher gibt Überschuss ab)
      + Entladeleistung (negativ), falls SOC < buffer_soc (Speicher soll Verbraucher nicht stützen)
      + geschätztes abgeregeltes PV-Potenzial (bei Einspeisebegrenzung)

Wallbox-Modi:
  off    aus
  now    sofort mit Maximalstrom
  minpv  Mindeststrom immer, mehr bei Überschuss
  pv     nur Überschuss; Start nach enable_delay, Stopp nach disable_delay
Heizstab: off | pv (Überschuss, stufenlos oder in Stufen) | on (volle Leistung), Temperaturgrenze
Schalter: off | on | pv (einschalten bei Überschuss) | manual (EMS schaltet nur bei Lastabschaltung)

Lastmanagement: Jeder Zähler (Netzanschluss oder Unterverteilung) kann eine Grenze in W und/oder
A je Phase haben. Würde sie überschritten, werden Verbraucher in diesem Bereich nach Priorität
(niedrigste zuerst) gedrosselt bzw. abgeschaltet (Lastabschaltung). Das gilt auch für Geräte, die die Logik steuert:
Sie nehmen nicht an der Überschussverteilung teil, ihre Vorgaben laufen aber durch dieselben Grenzen.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

from ..device import Device

FLEX_KINDS = ("wallbox", "heater", "switch", "heatpump")
CONTROL_OF = {"wallbox": "charge", "heater": "power", "switch": "switch", "heatpump": "sg_ready"}
FOLLOW_S = 10.0      # so lange nach einer neuen Vorgabe wird die noch ausstehende Änderung vorausberechnet
SHORT_S = 60.0       # nimmt ein Verbraucher so lange deutlich weniger ab als freigegeben, zählt nur seine Messung
SG_NAMES = {1: "Sperre", 2: "Normalbetrieb", 3: "Einschaltempfehlung", 4: "Einschaltbefehl"}


@dataclass
class Plan:
    device: Device
    control: str
    params: dict | None            # None = keine Steuerung (Gerät bleibt unverändert)
    planned_w: float               # erwartete Leistung nach dem Schreiben
    current_w: float
    priority: int
    note: str = ""
    min_w: float = 0.0             # nicht weiter reduzierbar ohne Abschalten
    shed: bool = False             # von Lastmanagement oder Bezugsgrenze zurückgenommen: sofort schreiben
    reserve_w: float = 0.0         # könnte zusätzlich Überschuss aufnehmen


@dataclass
class _LpState:
    enabled: bool = False
    phases: int = 3
    timer: str | None = None       # "enable" | "disable" | "to1p" | "to3p"
    timer_since: float = 0.0
    stage: int = 0
    stage_timer: float = 0.0
    switch_on: bool = False
    switch_changed: float = 0.0
    shed_until: float = 0.0
    temp_block: bool = False
    want_w: float = 0.0            # letzte Vorgabe (W) und seit wann sie gilt
    want_since: float = -1e9
    short_since: float | None = None   # seit wann das Gerät deutlich weniger abnimmt als freigegeben


@dataclass
class _MeterState:
    limiting: bool = False


@dataclass
class _ShareRound:
    """Budgets einer Gruppe gleich priorisierter Wallboxen in einem Regelzyklus."""
    order: list
    alloc: dict
    carry: float = 0.0

    def __post_init__(self):
        self.left = sum(1 for d in self.order if d.id in self.alloc)

    def budget(self, d) -> float:
        if d.id not in self.alloc:
            return 0.0
        extra = self.carry / max(1, self.left)
        self.carry -= extra
        self.left -= 1
        return self.alloc[d.id] + extra

    def give_back(self, unused: float) -> None:
        if unused > 1e-6:
            self.carry += unused


@dataclass
class FlexResult:
    plans: list[Plan] = field(default_factory=list)
    logic_plans: list[Plan] = field(default_factory=list)   # von der Logik gesteuerte Geräte (nur Lastgrenzen)
    delta_w: float = 0.0           # erwartete Entlastung der Netzleistung (≤ 0), siehe expected_delta
    reserve_w: float = 0.0         # zusätzlicher Bedarf, den Verbraucher bei mehr PV aufnehmen könnten
    block_battery_discharge: bool = False
    surplus_w: float | None = None             # für Verbraucher frei; negativ: so viel fehlt noch, z. B. bis der Speicher ausgelastet ist
    pv_surplus_w: float | None = None          # PV über dem übrigen Verbrauch, egal ob sie in Speicher, Verbraucher oder Netz geht
    battery_first: bool = False    # Phase 1: Speicher lädt bis priority_soc allen Überschuss
    limits: dict = field(default_factory=dict)   # Lastmanagement-Status je Zähler


class FlexController:
    def __init__(self):
        self.state: dict[str, _LpState] = {}
        self.meters: dict[str, _MeterState] = {}
        self.battery_first: bool | None = None     # None = noch nicht entschieden (Start)
        self.overrides = None                      # Fahrzeugprofile: f(device) -> (Änderungen, Hinweis)
        self._lps: dict = {}
        self._lp_notes: dict[str, str] = {}

    def _update_phase(self, soc: float | None, site_cfg) -> bool:
        """Phase 1 (Speicher zuerst) bis priority_soc, mit Hysterese beim Zurückfallen."""
        prio = site_cfg.priority_soc or 0.0
        if soc is None or prio <= 0:
            self.battery_first = False
        elif self.battery_first or self.battery_first is None:
            self.battery_first = soc < prio
        else:
            self.battery_first = soc < prio - max(0.0, getattr(site_cfg, "priority_soc_hysteresis", 2.0))
        return self.battery_first

    def st(self, dev_id: str, default_phases: int = 3) -> _LpState:
        if dev_id not in self.state:
            self.state[dev_id] = _LpState(phases=default_phases)
        return self.state[dev_id]

    # ------------------------------------------------------------------ Timer
    @staticmethod
    def _timer(s: _LpState, name: str, cond: bool, delay: float, now: float) -> bool:
        """True, sobald `cond` ununterbrochen `delay` Sekunden erfüllt war."""
        if not cond:
            if s.timer == name:
                s.timer = None
            return False
        if s.timer != name:
            s.timer, s.timer_since = name, now
        return now - s.timer_since >= delay

    # ------------------------------------------------------------------ Hauptfunktion
    def compute(self, devices: list[Device], site: dict, site_cfg, curtailed_w: float = 0.0,
                now: float | None = None, battery_headroom_w: float = 0.0,
                exclude: set | None = None, import_limit_w: float | None = None, ev_no_discharge: bool = False,
                battery_discharge_w: float = 0.0, logic=None, own_charge_w: float = 0.0) -> FlexResult:
        """battery_headroom_w: freie Ladeleistung der geregelten Speicher (letzter Zyklus).
        own_charge_w: Leistung, mit der Speicher von selbst laden; sie lässt sich nicht zu Verbrauchern umleiten.
        exclude: Geräte, die die Logik steuert – sie nehmen an der Überschussverteilung nicht teil.
        logic: f(FlexResult) → Vorgaben der Logik {geräte-id: (befehl, parameter)}; wird nach der Überschussverteilung
        aufgerufen. Lastmanagement und Bezugsgrenze gelten auch für diese Geräte (Ergebnis in logic_plans)."""
        now = time.monotonic() if now is None else now
        res = FlexResult()
        res.battery_first = self._update_phase(site.get("battery_soc"), site_cfg)
        self._site = site
        exclude = exclude or set()
        flex = [d for d in devices if d.kind in FLEX_KINDS and d.state.online and d.cfg.control.active
                and d.can(CONTROL_OF[d.kind]) and d.id not in exclude]
        self._lps, self._lp_notes = {}, {}
        if self.overrides is not None:
            for d in flex:
                if d.kind != "wallbox":
                    continue
                try:
                    upd, note = self.overrides(d)
                except Exception:                  # noqa: BLE001 – ein Profilfehler darf die Regelung nicht stoppen
                    upd, note = {}, None
                if upd:
                    self._lps[d.id] = d.cfg.loadpoint.model_copy(update=upd)
                if note:
                    self._lp_notes[d.id] = note

        grid = site.get("grid_power")
        soc = site.get("battery_soc")
        batt = site.get("battery_power") or 0.0
        flex_now = sum(d.load_power for d in flex)
        surplus = None
        if grid is not None:
            surplus = -grid + flex_now
            res.pv_surplus_w = max(0.0, surplus + batt + max(0.0, curtailed_w))
            batt -= own_charge_w
            if batt > 0 and not res.battery_first:
                surplus += batt
            if batt < 0 and (soc is None or soc < site_cfg.buffer_soc):
                surplus += batt
            surplus += max(0.0, curtailed_w)
            # Regelpunkt: kleine Einspeisung halten, damit kein Bezug entsteht
            surplus -= max(0.0, getattr(site_cfg, "control_point_w", 0.0) or 0.0)
            if res.battery_first:
                # Phase 1: erst was der Speicher nicht mehr aufnehmen kann, geht an die Verbraucher
                surplus -= max(0.0, battery_headroom_w)
            else:
                # Phase 2: Regel-Offset – diese Leistung soll weiter ins Netz gehen
                surplus -= max(0.0, getattr(site_cfg, "surplus_offset_w", 0.0) or 0.0)
        res.surplus_w = surplus
        self._surplus = surplus
        flex.sort(key=lambda d: -self._priority(d))
        # 1. Pflichtanteile (Sofort-Laden, Mindeststrom, "Ein")
        mandatory = {d.id: self._mandatory(d) for d in flex}
        remaining = None if surplus is None else surplus - sum(mandatory.values())
        # 2. Überschuss nach Priorität verteilen; Wallboxen gleicher Priorität teilen sich ihren Anteil gleichmäßig
        self._share_groups = self._share_groups_for(flex) if remaining is not None else {}
        shared: set[str] = set()
        for d in flex:
            if d.id in shared:
                continue
            if d.kind == "wallbox" and d.id in self._share_groups:
                group = self._share_groups[d.id]
                rnd = self._share_round(group, remaining) if remaining is not None else None
                for wb in (rnd.order if rnd else group):
                    b = rnd.budget(wb) if rnd else None
                    plan, used = self._accepted(*self._wallbox(wb, b, now), now)
                    if rnd:
                        remaining -= used
                        rnd.give_back(b - used)
                    plan.note += " · geteilt" if plan.planned_w > 0 else ""
                    res.plans.append(plan)
                    shared.add(wb.id)
                continue
            if d.kind == "wallbox":
                plan, used = self._wallbox(d, remaining, now)
            elif d.kind == "heater":
                plan, used = self._heater(d, remaining, now)
            elif d.kind == "heatpump":
                plan, used = self._heatpump(d, remaining, soc, now)
            else:
                plan, used = self._switch(d, remaining, now)
            plan, used = self._accepted(plan, used, now)
            if remaining is not None:
                remaining -= used
            res.plans.append(plan)

        # 3. Lastmanagement (Grenzen je Zähler), auch für die von der Logik gesteuerten Geräte
        if logic is not None:
            res.logic_plans = self._logic_plans(logic(res), devices, exclude or set(), now)
        plans = res.plans + res.logic_plans
        res.limits = self._load_management(plans, devices, now)
        # Bezugsgrenze (Peak Shaving, Viertelstunde): was der Speicher nicht abdecken kann, bei den Verbrauchern
        # mit der niedrigsten Priorität einsparen
        if import_limit_w is not None and grid is not None:
            delta = sum(p.planned_w - p.current_w for p in plans)
            if ev_no_discharge and (soc is None or soc < site_cfg.buffer_soc) and any(
                    p.device.kind == "wallbox" and p.planned_w > 0 for p in plans):
                # der Speicher hilft dem Elektroauto nicht: nur das Laden des Speichers lässt sich zurücknehmen
                battery_discharge_w = min(battery_discharge_w, max(0.0, site.get("battery_power") or 0.0))
            excess = grid + delta - max(0.0, battery_discharge_w) - import_limit_w
            if excess > 0:
                self._shed(plans, excess, "Bezugsgrenze", now)
        for p in res.logic_plans:       # nach dem Abschalten eine Sperrzeit, damit nichts im Sekundentakt schaltet
            if (p.shed and p.planned_w <= 0 and p.control in ("charge", "sg_ready")
                    and now >= self.st(p.device.id).shed_until):
                self.st(p.device.id).shed_until = now + (
                    self._lp(p.device).enable_delay_s if p.control == "charge" else p.device.cfg.heatpump.min_state_s)

        for p in res.plans:
            p.device.flex = {"mode": self._mode(p.device), "planned_w": round(p.planned_w),
                             "note": p.note, "priority": p.priority}
            if p.device.id in self._lp_notes:
                p.device.flex["vehicle"] = self._lp_notes[p.device.id]
            res.reserve_w += p.reserve_w
            if p.device.kind == "wallbox" and p.planned_w > 0 and self._mode(p.device) in ("now", "minpv"):
                if soc is None or soc < site_cfg.buffer_soc:
                    res.block_battery_discharge = True
        return res

    def _accepted(self, plan: Plan, used: float, now: float) -> tuple[Plan, float]:
        """Verbrauchter Anteil am Überschuss. Nimmt das Gerät dauerhaft weniger ab als freigegeben (Auto voll oder mit
        kleinem Ladegerät, Heizstab am eigenen Thermostat), steht der Rest den folgenden Verbrauchern zu."""
        s, short = self.st(plan.device.id), plan.planned_w - plan.current_w
        if short <= max(300.0, 0.1 * plan.planned_w):
            s.short_since = None
        elif s.short_since is None:
            s.short_since = now
        elif now - s.short_since >= SHORT_S:
            used = max(0.0, used - short)
        return plan, used

    def expected_delta(self, plans: list[Plan], now: float | None = None) -> float:
        """Erwartete Änderung der Netzleistung durch frische Vorgaben, für Speicher und PV-Begrenzung. Nur eine Abnahme
        der Last wird vorweggenommen (hält die Einspeisegrenze). Eine Zunahme zählt erst, wenn sie gemessen ist: Ein
        volles oder noch wartendes Auto nimmt nichts ab, Speicher und PV würden sonst ins Netz liefern."""
        now = time.monotonic() if now is None else now
        delta = 0.0
        for p in plans:
            s = self.st(p.device.id)
            if abs(p.planned_w - s.want_w) > 100:
                s.want_w, s.want_since = p.planned_w, now
            if now - s.want_since < FOLLOW_S:
                delta += p.planned_w - p.current_w
        return min(0.0, delta)

    def _logic_plans(self, targets: dict, devices: list[Device], controlled: set, now: float) -> list[Plan]:
        """Vorgaben der Logik als Pläne für das Lastmanagement. Ohne Vorgabe (Eingang fehlt) bleibt das Gerät, wie es
        ist, darf bei Überlast aber ebenfalls zurückgenommen werden."""
        out = []
        for d in devices:
            if (d.id not in controlled or d.kind not in FLEX_KINDS or not d.state.online or not d.cfg.control.active
                    or not d.can(CONTROL_OF[d.kind])):
                continue
            control, cur, s = CONTROL_OF[d.kind], d.load_power, self.st(d.id)
            cmd = targets.get(d.id)
            params = dict(cmd[1]) if cmd and cmd[1] is not None else None
            planned, min_w = cur, 0.0
            if params is None:
                sp = d.setpoint(control).params
                if control == "charge":
                    params = dict(sp or {"enabled": True, "amps": self._lp(d).max_current, "phases": 0})
                elif control == "power":
                    params = dict(sp or {"watts": round(cur), "stage": 0})
                elif control == "sg_ready":
                    params = dict(sp or {"state": 2})
            elif control == "charge":
                lp = self._lp(d)
                ph = params.get("phases") or self._phases(d)
                planned = params["amps"] * lp.voltage * ph if params["enabled"] and self._connected(d) else 0.0
            elif control == "power":
                planned = float(params["watts"])
            elif control == "switch":
                measured = d.v("enabled") and d.v("power") is not None
                planned = 0.0 if not params["on"] else cur if measured else d.cfg.switch.power_w
            else:
                planned = max(cur, d.cfg.heatpump.power_w) if params["state"] >= 3 else cur
            if control == "charge" and planned > 0:
                lp = self._lp(d)
                min_w = min(planned, lp.min_current * lp.voltage * (params.get("phases") or self._phases(d)))
            p = Plan(d, control, params, planned, cur, self._priority(d), "", min_w)
            on = cmd is not None and (params.get("enabled") or params.get("on") or (params.get("state") or 0) >= 3)
            if on and now < s.shed_until:
                if control == "switch":
                    p.params, p.planned_w = {"on": False}, 0.0
                elif control == "charge":
                    p.params, p.planned_w = {**params, "enabled": False}, 0.0
                else:
                    p.params, p.planned_w = {"state": 2}, 0.0
                p.shed, p.note, p.min_w = True, "Lastabschaltung (Sperrzeit)", 0.0
            out.append(p)
        return out

    # ------------------------------------------------------------------ Hilfen
    def _lp(self, d: Device):
        """Wallbox-Einstellungen, ggf. mit dem Profil des erkannten Fahrzeugs."""
        return self._lps.get(d.id) or d.cfg.loadpoint

    def _mode(self, d: Device) -> str:
        return {"wallbox": self._lp(d).mode, "heater": d.cfg.heater.mode, "switch": d.cfg.switch.mode,
                "heatpump": d.cfg.heatpump.mode}[d.kind]

    def _priority(self, d: Device) -> int:
        return {"wallbox": self._lp(d).priority, "heater": d.cfg.heater.priority,
                "switch": d.cfg.switch.priority, "heatpump": d.cfg.heatpump.priority}[d.kind]

    def _phases(self, d: Device) -> int:
        lp = self._lp(d)
        if lp.phases == 1:
            return 1
        s = self.st(d.id, lp.phases)
        return s.phases if (lp.phase_switching and d.driver.supports_phase_switch) else lp.phases

    def _mandatory(self, d: Device) -> float:
        if d.kind == "wallbox":
            lp = self._lp(d)
            if not self._connected(d):
                return 0.0
            ph = 3 if (lp.mode == "now" and lp.phases == 3) else self._phases(d)
            if lp.mode == "now":
                return lp.max_current * lp.voltage * ph
            if lp.mode == "minpv":
                return lp.min_current * lp.voltage * ph
            return 0.0
        if d.kind == "heater":
            return d.cfg.heater.max_power_w if d.cfg.heater.mode == "on" else 0.0
        if d.kind == "switch":
            return d.cfg.switch.power_w if d.cfg.switch.mode == "on" else 0.0
        if d.kind == "heatpump":
            return d.cfg.heatpump.power_w if d.cfg.heatpump.mode == "on" else 0.0
        return 0.0

    @staticmethod
    def _connected(d: Device) -> bool:
        st = d.v("status")
        return st is None or st in (1, 2)

    # ------------------------------------------------------------------ gleichmäßige Aufteilung
    def _sharing(self, d: Device) -> bool:
        return (d.kind == "wallbox" and self._lp(d).mode in ("pv", "minpv") and self._connected(d))

    def _share_groups_for(self, flex: list[Device]) -> dict[str, list[Device]]:
        """Gruppen gleicher Priorität mit mindestens zwei ladebereiten Wallboxen (PV / Min+PV)."""
        by_prio: dict[int, list[Device]] = {}
        for d in flex:
            if self._sharing(d):
                by_prio.setdefault(self._priority(d), []).append(d)
        return {d.id: g for g in by_prio.values() if len(g) >= 2 for d in g}

    def _need(self, d: Device) -> float:
        """Mindestanteil, mit dem eine Wallbox im PV-Modus laden (bzw. starten) kann; Min+PV: 0 (Basis ist Pflicht)."""
        lp = self._lp(d)
        if lp.mode == "minpv":
            return 0.0
        s = self.st(d.id, lp.phases)
        ph = 1 if (lp.phase_switching and d.driver.supports_phase_switch and lp.phases == 3) else self._phases(d)
        pmin = lp.min_current * lp.voltage * ph
        return pmin if s.enabled else pmin + lp.enable_threshold_w

    def _share_cap(self, d: Device) -> float:
        lp = self._lp(d)
        ph = self._phases(d) if lp.mode == "minpv" else lp.phases
        full = lp.max_current * lp.voltage * ph
        return full - lp.min_current * lp.voltage * ph if lp.mode == "minpv" else full

    def _share_round(self, group: list[Device], remaining: float) -> "_ShareRound":
        """Aufteilung für Wallboxen gleicher Priorität.

        1. So viele Wallboxen laden lassen, wie der Überschuss für ihre Mindestanteile reicht; reicht er nicht für
           alle, fallen zuerst die noch nicht ladenden, dann die zuletzt angelegten heraus (bleibt stabil).
        2. Jede bekommt ihren Mindestanteil, der Rest wird gleich aufgeteilt („Wasserstand“): wer den Höchststrom
           erreicht, gibt den Rest an die anderen ab. Was eine Wallbox nicht nutzt (z. B. wartet noch auf den Start),
           geht an die folgenden."""
        R = max(0.0, remaining)
        cands = list(group)
        while cands and sum(self._need(d) for d in cands) > R + 1e-6:
            waiting = [d for d in cands if not self.st(d.id).enabled]
            cands.remove(waiting[-1] if waiting else cands[-1])
        alloc = {d.id: self._need(d) for d in cands}
        rest = R - sum(alloc.values())
        room = sorted(cands, key=lambda d: self._share_cap(d) - alloc[d.id])
        for i, d in enumerate(room):
            give = min(max(0.0, self._share_cap(d) - alloc[d.id]), rest / (len(room) - i))
            alloc[d.id] += give
            rest -= give
        order = sorted(group, key=lambda d: self.st(d.id).enabled)     # wartende zuerst: ihr Anteil wandert weiter
        return _ShareRound(order, alloc, max(0.0, rest))

    # ------------------------------------------------------------------ Wallbox
    def _wallbox(self, d: Device, budget: float | None, now: float) -> tuple[Plan, float]:
        lp = self._lp(d)
        s = self.st(d.id, lp.phases)
        cur = d.load_power
        V = lp.voltage
        can_switch = lp.phase_switching and d.driver.supports_phase_switch and lp.phases == 3
        ph = self._phases(d)

        def pw(a, p):
            return a * V * p

        def plan(enabled, amps, note, used, min_w=0.0, reserve=0.0):
            s.enabled = enabled
            params = {"enabled": enabled, "amps": math.floor(amps) if enabled else lp.min_current,
                      "phases": s.phases if can_switch else 0}
            planned = pw(params["amps"], s.phases if can_switch else ph) if enabled else 0.0
            return Plan(d, "charge", params, planned, cur, lp.priority, note, min_w, reserve), used

        if lp.mode == "off":
            s.timer = None
            return plan(False, 0, "Aus", 0.0)
        if not self._connected(d):
            s.timer = None
            return plan(False, 0, "Kein Fahrzeug", 0.0)
        if lp.mode == "now":
            if can_switch:
                s.phases = 3
            return plan(True, lp.max_current, "Sofort", 0.0, min_w=pw(lp.min_current, s.phases if can_switch else ph))

        extra = 0.0 if budget is None else budget
        if lp.mode == "minpv":
            base = pw(lp.min_current, ph)
            amps = max(lp.min_current, min(lp.max_current, (base + max(0.0, extra)) / (V * ph)))
            used = pw(amps, ph) - base
            reserve = max(0.0, pw(lp.max_current, ph) - pw(amps, ph))
            return plan(True, amps, "Min+PV", used, min_w=base, reserve=reserve)

        # ---- PV-Modus
        if budget is None:
            s.timer = None
            return plan(False, 0, "Netzleistung unbekannt", 0.0)
        # Phasenumschaltung
        if can_switch:
            p1min, p3min = pw(lp.min_current, 1), pw(lp.min_current, 3)
            if s.phases == 3 and budget < p3min and budget >= p1min and (s.enabled or budget >= p1min + lp.enable_threshold_w):
                if self._timer(s, "to1p", True, lp.disable_delay_s if s.enabled else 0, now):
                    s.phases, s.timer = 1, None
            elif s.phases == 1 and budget >= p3min + lp.enable_threshold_w:
                if self._timer(s, "to3p", True, lp.enable_delay_s, now):
                    s.phases, s.timer = 3, None
            elif s.timer in ("to1p", "to3p"):
                s.timer = None
            ph = s.phases
        pmin = pw(lp.min_current, ph)
        if not s.enabled:
            ok = budget >= pmin + lp.enable_threshold_w
            if self._timer(s, "enable", ok, lp.enable_delay_s, now):
                s.timer = None
                amps = max(lp.min_current, min(lp.max_current, budget / (V * ph)))
                return plan(True, amps, "PV: Start", pw(amps, ph), min_w=pmin)
            wait = "" if not ok else f" (Start in {max(0, int(lp.enable_delay_s - (now - s.timer_since)))} s)"
            return plan(False, 0, "PV: warte auf Überschuss" + wait, 0.0, reserve=pmin if ok or budget > 0 else 0.0)
        # lädt bereits
        low = budget < pmin - lp.disable_threshold_w
        if self._timer(s, "disable", low, lp.disable_delay_s, now):
            s.timer = None
            return plan(False, 0, "PV: zu wenig Überschuss", 0.0)
        amps = max(lp.min_current, min(lp.max_current, budget / (V * ph)))
        note = "PV" if not low else f"PV: Stopp in {max(0, int(lp.disable_delay_s - (now - s.timer_since)))} s"
        used = pw(amps, ph)
        return plan(True, amps, note, used, min_w=pmin, reserve=max(0.0, pw(lp.max_current, ph) - used))

    # ------------------------------------------------------------------ Heizstab
    def _heater(self, d: Device, budget: float | None, now: float) -> tuple[Plan, float]:
        h = d.cfg.heater
        s = self.st(d.id)
        cur = d.load_power
        temp = d.v("temperature")
        if h.max_temp_c is not None and temp is not None:
            if temp >= h.max_temp_c:
                s.temp_block = True
            elif temp <= h.max_temp_c - 2:
                s.temp_block = False
        else:
            s.temp_block = False

        def out(watts, note, used, reserve=0.0):
            watts = max(0.0, min(h.max_power_w, watts))
            stage = 0
            if h.stages_w:
                total = 0.0
                for i, sw in enumerate(h.stages_w):
                    if total + sw <= watts + 1e-6:
                        total += sw
                        stage = i + 1
                    else:
                        break
                # Stufenwechsel verzögern (Relais schonen)
                if stage != s.stage:
                    delay = h.enable_delay_s if stage > s.stage else h.disable_delay_s
                    if s.stage_timer == 0.0:
                        s.stage_timer = now
                    if now - s.stage_timer >= delay:
                        s.stage, s.stage_timer = stage, 0.0
                else:
                    s.stage_timer = 0.0
                stage = s.stage
                watts = sum(h.stages_w[:stage])
            return Plan(d, "power", {"watts": round(watts), "stage": stage}, watts, cur, h.priority, note,
                        0.0, reserve), (watts if used is None else used)

        if h.mode == "off":
            return out(0, "Aus", 0.0)
        if s.temp_block:
            return out(0, f"Temperatur {temp:.0f} °C erreicht", 0.0)
        if h.mode == "on":
            return out(h.max_power_w, "Ein", 0.0)
        if budget is None:
            return out(0, "Netzleistung unbekannt", 0.0)
        offset = 0.0 if self.battery_first else max(0.0, h.export_offset_w or 0.0)
        budget -= offset
        target = max(0.0, min(h.max_power_w, budget))
        if not h.stages_w:
            # stufenlos (z. B. Ohmpilot): Abweichung nur anteilig ausgleichen und auf Schrittweite runden
            gain = min(1.0, max(0.05, h.gain or 1.0))
            if gain < 1.0 and cur > 0:
                target = cur + gain * (target - cur)
            if h.step_w and h.step_w > 1:
                target = round(target / h.step_w) * h.step_w
            target = max(0.0, min(h.max_power_w, target))
        if h.min_power_w > 0 and not h.stages_w:
            active = cur > 0
            if not active:
                ok = budget >= h.min_power_w
                if not self._timer(s, "enable", ok, h.enable_delay_s, now):
                    return out(0, "PV: warte auf Überschuss", 0.0, reserve=h.min_power_w if ok else 0.0)
            elif budget < h.min_power_w:
                if self._timer(s, "disable", True, h.disable_delay_s, now):
                    return out(0, "PV: zu wenig Überschuss", 0.0)
                target = h.min_power_w
            else:
                s.timer = None
            target = max(target, h.min_power_w)
        note = f"PV (Offset {offset:.0f} W)" if offset else "PV"
        return out(target, note, None, reserve=max(0.0, h.max_power_w - target))

    # ------------------------------------------------------------------ Schalter
    def _switch(self, d: Device, budget: float | None, now: float) -> tuple[Plan, float]:
        c = d.cfg.switch
        s = self.st(d.id)
        cur = d.load_power
        is_on = bool(d.v("enabled")) if d.v("enabled") is not None else s.switch_on

        def out(on, note, used, reserve=0.0):
            if on != is_on:
                s.switch_changed = now
            s.switch_on = on
            return Plan(d, "switch", {"on": on}, c.power_w if on else 0.0, cur, c.priority, note, 0.0, reserve), used

        if c.mode == "manual":
            return Plan(d, "switch", None, cur, cur, c.priority, "Manuell"), 0.0
        if now < s.shed_until:
            return out(False, "Lastabschaltung (Sperrzeit)", 0.0)
        if c.mode == "off":
            return out(False, "Aus", 0.0)
        if c.mode == "on":
            return out(True, "Ein", 0.0)
        if c.mode == "threshold":
            return self._threshold(c, s, is_on, now, out)
        if budget is None:
            return out(False, "Netzleistung unbekannt", 0.0)
        since = now - s.switch_changed
        if not is_on:
            ok = budget >= c.power_w and since >= c.min_off_s
            if self._timer(s, "enable", ok, 0 if since > c.min_off_s + 60 else 0, now) and ok:
                return out(True, "PV: ein", c.power_w)
            return out(False, "PV: warte auf Überschuss", 0.0, reserve=c.power_w)
        low = budget < c.power_w * 0.9
        if low and since >= c.min_on_s:
            return out(False, "PV: zu wenig Überschuss", 0.0)
        return out(True, "PV: ein", c.power_w)

    # ------------------------------------------------------------------ Wärmepumpe (SG-Ready)
    def _heatpump(self, d: Device, budget: float | None, soc: float | None, now: float) -> tuple[Plan, float]:
        c = d.cfg.heatpump
        s = self.st(d.id)
        cur = d.load_power
        extra = c.power_w

        def out(state, note, used=None):
            if state != s.stage:
                if s.stage and now - s.stage_timer < c.min_state_s and c.mode == "pv":
                    state, note = s.stage, f"{SG_NAMES[s.stage]} (Mindestdauer)"
                else:
                    s.stage, s.stage_timer = state, now
            # Verbrauch im Normalbetrieb ist nicht steuerbar: er "verbraucht" den gutgeschriebenen Überschuss
            planned = max(cur, extra) if state >= 3 else cur
            return (Plan(d, "sg_ready", {"state": state}, planned, cur, c.priority,
                         f"SG-Ready {state}: {note}", 0.0, 0.0 if state >= 3 else extra),
                    planned if used is None else used)

        if c.mode == "lock":
            return out(1, "gesperrt")
        if c.mode == "normal":
            return out(2, "Normalbetrieb")
        if c.mode == "on":
            return out(4, "Ein", 0.0)                 # Pflichtanteil ist schon abgezogen
        if budget is None:
            return out(2, "Netzleistung unbekannt")
        # eigene Mehrleistung zählt schon im Überschuss mit (flex_now) -> natürliche Hysterese
        if budget >= c.force_w and (soc is None or soc >= c.force_min_soc):
            return out(4, "PV-Überschuss hoch")
        if budget >= c.recommend_w:
            return out(3, "PV-Überschuss")
        return out(2, "Normalbetrieb")

    TH_LABEL = {"battery_soc": ("Speicher-SOC", "%"), "surplus": ("Überschuss", "W"),
                "grid_export": ("Einspeisung", "W"), "grid_import": ("Netzbezug", "W"), "pv_power": ("PV-Leistung", "W")}

    def _threshold(self, c, s, is_on: bool, now: float, out):
        """Schwellwertsteuerung: Schalter nach Speicher-SOC, Überschuss, Einspeisung, Bezug oder PV-Leistung."""
        site = getattr(self, "_site", {}) or {}
        grid = site.get("grid_power")
        val = {"battery_soc": site.get("battery_soc"), "surplus": getattr(self, "_surplus", None),
               "grid_export": -grid if grid is not None else None, "grid_import": grid,
               "pv_power": site.get("pv_power")}[c.threshold_source]
        name, unit = self.TH_LABEL[c.threshold_source]
        if val is None:
            return out(is_on, f"{name} unbekannt", c.power_w if is_on else 0.0)
        since = now - s.switch_changed
        txt = f"{name} {val:.0f} {unit}"
        if not is_on and val >= c.on_above and since >= c.min_off_s:
            return out(True, f"{txt} ≥ {c.on_above:.0f}", c.power_w)
        if is_on and val < c.off_below and since >= c.min_on_s:
            return out(False, f"{txt} < {c.off_below:.0f}", 0.0)
        return out(is_on, txt, c.power_w if is_on else 0.0)

    # ------------------------------------------------------------------ Lastmanagement
    def _load_management(self, plans: list[Plan], devices: list[Device], now: float) -> dict:
        by_id = {d.id: d for d in devices}
        meters = [d for d in devices if (d.kind == "meter" or d.cfg.grid_meter)
                  and (d.cfg.meter.limit_w or d.cfg.meter.limit_a)]
        status = {}
        if not meters:
            return status
        grid_ids = {d.id for d in devices if d.cfg.grid_meter}

        def under(dev: Device, meter: Device) -> bool:
            if meter.id in grid_ids:
                return True     # am Netzanschluss hängt alles
            seen = set()
            p = dev.cfg.parent_meter
            while p and p not in seen:
                if p == meter.id:
                    return True
                seen.add(p)
                parent = by_id.get(p)
                p = parent.cfg.parent_meter if parent else None
            return False

        # Unterverteilungen vor dem Netzanschluss prüfen
        meters.sort(key=lambda m: m.id in grid_ids)
        for m in meters:
            ms = self.meters.setdefault(m.id, _MeterState())
            mp = m.meter_power
            if not m.state.online or mp is None:
                status[m.id] = {"name": m.name, "state": "offline"}
                continue
            sub = [p for p in plans if under(p.device, m)]
            delta = sum(p.planned_w - p.current_w for p in sub)
            predicted = mp + delta
            excess = predicted - m.cfg.meter.limit_w if m.cfg.meter.limit_w else -math.inf
            if m.cfg.meter.limit_a:
                currents = [m.v(f"current_{ph}") for ph in ("l1", "l2", "l3")]
                if all(c is not None for c in currents):
                    pred = list(currents)
                    for p in sub:
                        for i, da in enumerate(self._phase_delta(p)):
                            pred[i] += da
                    worst = max(pred)
                    # Überschreitung in W umrechnen (bezogen auf die am stärksten belastete Phase)
                    excess = max(excess, (worst - m.cfg.meter.limit_a) * 230.0)
            hyst = m.cfg.meter.hysteresis_w
            if excess > 0:
                ms.limiting = True
                self._shed(sub, excess, m.name, now)
            elif ms.limiting and excess > -hyst:
                for p in sub:   # in der Hysterese: keine Erhöhung zulassen
                    if p.planned_w > p.current_w and p.params is not None:
                        self._cap(p, self._hold_w(p))
                        p.note = f"Lastmanagement {m.name}"
            else:
                ms.limiting = False
            status[m.id] = {"name": m.name, "power": mp, "predicted": predicted,
                            "limit_w": m.cfg.meter.limit_w, "limit_a": m.cfg.meter.limit_a,
                            "limiting": ms.limiting}
        return status

    def _phase_delta(self, p: Plan) -> list[float]:
        """Erwartete Stromänderung je Phase (A) für einen Plan."""
        d = p.device
        delta = p.planned_w - p.current_w
        if abs(delta) < 1:
            return [0.0, 0.0, 0.0]
        cur = [d.v(f"current_l{i}") for i in (1, 2, 3)]
        if all(c is not None for c in cur) and sum(cur) > 0.5:
            tot = sum(cur)
            return [delta / 230.0 * c / tot for c in cur]
        if p.control == "charge":
            ph = (p.params or {}).get("phases") or self._phases(d)
            if ph == 3:
                return [delta / 690.0] * 3
            return [delta / 230.0, 0.0, 0.0]
        # unbekannte Phasenlage: ungünstigster Fall (alles auf einer Phase)
        return [delta / 230.0] * 3

    def _hold_w(self, p: Plan) -> float:
        """Leistung, bei der ein Verbraucher bleiben darf, ohne mehr zu bekommen. Autos laden immer etwas unter der
        Vorgabe: Mit dem Messwert allein würde der Ladestrom Ampere für Ampere sinken."""
        sp = p.device.setpoint("charge").params if p.control == "charge" else None
        if not sp or not sp.get("enabled") or p.current_w <= 0:
            return p.current_w
        ph = p.params.get("phases") or self._phases(p.device)
        return max(p.current_w, sp["amps"] * self._lp(p.device).voltage * ph)

    def _cap(self, p: Plan, watts: float) -> None:
        d = p.device
        p.shed = True
        if p.control == "charge":
            lp = self._lp(d)
            ph = p.params.get("phases") or self._phases(d)
            amps = math.floor(watts / (lp.voltage * ph)) if ph else 0
            if amps < lp.min_current:
                p.params = {**p.params, "enabled": False, "amps": lp.min_current}
                p.planned_w = 0.0
                self.st(d.id).enabled = False
            else:
                p.params = {**p.params, "amps": min(p.params["amps"], amps)}
                p.planned_w = p.params["amps"] * lp.voltage * ph
        elif p.control == "power":
            stage = p.params.get("stage", 0)
            if stage and d.cfg.heater.stages_w:         # Relais-Stufen: höchste Stufe, die noch erlaubt ist
                while stage and sum(d.cfg.heater.stages_w[:stage]) > watts + 1e-6:
                    stage -= 1
                watts = sum(d.cfg.heater.stages_w[:stage])
            p.params = {**p.params, "watts": round(max(0.0, watts)), "stage": 0 if watts <= 0 else stage}
            p.planned_w = max(0.0, watts)
        elif p.control == "switch":
            if watts < p.planned_w:
                p.params = {"on": False}
                p.planned_w = 0.0
        elif p.control == "sg_ready":
            if watts < p.planned_w and (p.params or {}).get("state", 2) >= 3:
                p.params = {"state": 2}         # Lastmanagement: zurück in den Normalbetrieb
                p.planned_w = 0.0

    def _shed(self, plans: list[Plan], excess: float, meter_name: str, now: float) -> None:
        """Verbraucher nach aufsteigender Priorität drosseln bzw. abschalten."""
        for p in sorted(plans, key=lambda p: p.priority):
            if excess <= 1.0:
                break
            d = p.device
            if p.control == "switch":
                if not d.cfg.switch.sheddable or p.planned_w <= 0:
                    continue
                if p.params is None:   # manueller Schalter: nur wenn abschaltbar
                    p.params = {"on": True}
                excess -= p.planned_w
                self._cap(p, 0.0)
                st = self.st(d.id)
                st.shed_until = now + d.cfg.switch.min_off_s
                p.note = f"Lastabschaltung ({meter_name})"
                continue
            if p.params is None or p.planned_w <= 0:
                continue
            # zuerst bis auf das Minimum drosseln, dann abschalten
            reducible = p.planned_w - p.min_w
            if reducible > 0:
                new = max(p.min_w, p.planned_w - excess)
                before = p.planned_w
                self._cap(p, new)
                excess -= before - p.planned_w
                p.note = f"Gedrosselt ({meter_name})"
            if excess > 1.0 and p.planned_w > 0:
                before = p.planned_w
                self._cap(p, 0.0)
                excess -= before
                p.note = f"Lastabschaltung ({meter_name})"
