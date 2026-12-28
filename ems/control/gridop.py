"""Netzbetreibervorgaben: Leistungsvorgaben über digitale Eingänge (z. B. Rundsteuerempfänger).

Ein oder mehrere Kontakte werden als EMS-Werte gelesen (Gerätewert, Logik-Baustein …). Jede Stufe beschreibt
ein Muster der Eingänge (ein/aus/egal) und die Vorgabe:
  - Wirkleistung in % der Anlagenleistung bzw. in W, bezogen auf die Einspeisung am Netzanschluss oder die
    Erzeugung der Wechselrichter
  - Bezugsgrenze am Netzanschluss (Verbraucher drosseln, Speicher entladen statt laden)
  - Sperre der steuerbaren Verbraucher (Wallboxen aus, Heizstäbe 0 W, Schalter aus, Wärmepumpe SG-Ready 1)

Die erste passende Stufe gilt; passt keine, gibt es keine Einschränkung. Ein Wechsel wird erst übernommen,
wenn die Eingänge `debounce_s` stabil sind; eine Lockerung zusätzlich erst nach `release_delay_s`.
Ist ein Eingang nicht lesbar, gilt die Ersatzregel (halten, feste Stufe oder freigeben).

Im Regelkern hat eine aktive Vorgabe Vorrang vor allem anderen: sie wird als letzte Grenze angewendet und
kann von keiner Betriebsart, externen Vorgabe, Logik oder Überschussregelung gelockert werden.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

log = logging.getLogger(__name__)


def to_bool(v) -> bool | None:
    if v is None or isinstance(v, str):
        if isinstance(v, str) and v.strip().lower() in ("1", "true", "on", "ein", "an"):
            return True
        if isinstance(v, str) and v.strip().lower() in ("0", "false", "off", "aus"):
            return False
        return None
    try:
        return float(v) >= 0.5
    except (TypeError, ValueError):
        return None


def restrictiveness(stage: dict | None) -> tuple:
    """Größer = strenger (für die Entscheidung, ob ein Wechsel eine Lockerung ist)."""
    if stage is None:
        return (0, 0.0, 0.0)
    lim = stage.get("limit_w")
    imp = stage.get("import_w")
    ev = stage.get("ev_max_w")
    return (1 if stage.get("block_loads") else 0,
            -lim if lim is not None else -1e12,
            -ev if ev is not None else -1e12,
            -imp if imp is not None else -1e12)


class GridOperator:
    def __init__(self) -> None:
        self.raw: tuple | None = None          # zuletzt gelesenes Eingangsmuster
        self.raw_since = 0.0
        self.stage_idx: int | None = None      # übernommene Stufe (None = keine Einschränkung)
        self.active: dict | None = None
        self.since: float | None = None        # Zeitpunkt (Unix) der letzten übernommenen Änderung
        self.pending: dict | None = None       # wartende Lockerung
        self.inputs: list[dict] = []
        self.note = ""
        self.fallback = False
        self.test: tuple[int | None, float] | None = None   # Inbetriebnahme: (Stufe, bis monotonic)
        self._pre_test: int | None = None
        self.over_since: float | None = None
        self.violation = False
        self.on_change: Callable[[dict | None, dict | None, str], None] | None = None

    # ------------------------------------------------------------------ über einen Neustart hinweg
    @property
    def saved_stage(self) -> int | None:
        """Stufe laut Eingängen (während eines Tests die davor)."""
        return self.stage_idx if self.test is None else self._pre_test

    def restore(self, stage: int) -> None:
        """Zuletzt gültige Stufe eines früheren Laufs: gilt weiter, bis die Eingänge wieder lesbar sind."""
        self.stage_idx, self.since = stage, time.time()

    # ------------------------------------------------------------------ Inbetriebnahme
    def set_test(self, stage: int | None, seconds: float) -> None:
        if self.test is None:
            self._pre_test = self.stage_idx       # nach dem Test wieder diese Stufe (falls Eingänge fehlen)
        if seconds <= 0:
            if self.test is not None:
                self.test = (None, 0.0)           # beim nächsten Zyklus beenden
        else:
            self.test = (stage, time.monotonic() + seconds)

    # ------------------------------------------------------------------ Auswertung
    @staticmethod
    def match(cfg, states: list[bool]) -> int | None:
        for i, st in enumerate(cfg.stages):
            ok = True
            for want, s in zip(st.when, states):
                if want == "on" and not s or want == "off" and s:
                    ok = False
                    break
            if ok:
                return i
        return None

    @staticmethod
    def describe(cfg, idx: int | None, rated_w: float | None) -> dict | None:
        if idx is None or idx >= len(cfg.stages):
            return None
        st = cfg.stages[idx]
        limits = []
        no_rated = False
        if st.power_pct is not None:
            if rated_w or st.power_pct == 0:
                limits.append((rated_w or 0.0) * st.power_pct / 100.0)
            else:
                no_rated = True             # % ohne Bezugsgröße: nicht stillschweigend freigeben (Warnung)
        if st.power_w is not None:
            limits.append(st.power_w)
        limit = min(limits) if limits else None
        if limit is None and st.import_w is None and not st.block_loads and st.ev_max_w is None and not no_rated:
            return {"index": idx, "label": st.label, "limit_w": None, "import_w": None, "block_loads": False,
                    "ev_max_w": None, "target": cfg.target, "pct": st.power_pct, "free": True}
        return {"index": idx, "label": st.label, "limit_w": limit, "import_w": st.import_w,
                "block_loads": st.block_loads, "ev_max_w": st.ev_max_w, "target": cfg.target, "pct": st.power_pct, "free": False,
                "no_rated": no_rated}

    def evaluate(self, cfg, read: Callable[[str], object], rated_w: float | None,
                 now: float | None = None) -> dict | None:
        """→ aktive Vorgabe {index, label, limit_w, import_w, block_loads, target} oder None."""
        now = time.monotonic() if now is None else now
        if not cfg.enabled:
            self._reset()
            return None
        self.inputs, states, missing = [], [], False
        for inp in cfg.inputs:
            try:
                raw = read(inp.source)
            except Exception:                   # noqa: BLE001 – eine falsche Quelle darf die Regelung nicht stoppen
                raw = None
            b = to_bool(raw)
            if b is not None and inp.invert:
                b = not b
            missing |= b is None
            states.append(bool(b))
            self.inputs.append({"label": inp.label or inp.source, "source": inp.source,
                                "raw": raw if isinstance(raw, (int, float, bool)) else None,
                                "on": b, "invert": inp.invert})
        if self.test is not None:
            if now < self.test[1]:
                idx = self.test[0]
                self.note = f"Test: {cfg.stages[idx].label if idx is not None and idx < len(cfg.stages) else 'freigegeben'}"
                self._take(cfg, idx, rated_w, now, "Test")
                self.fallback = False
                return self.active
            self.test = None
            self.raw = None                     # nach dem Test sofort wieder die Eingänge übernehmen
            self._take(cfg, self._pre_test, rated_w, now, "Test beendet")
        if missing:
            self.fallback = True
            self.raw = None
            if cfg.fallback == "release":
                self.note = "Eingang nicht lesbar – freigegeben"
                self._take(cfg, None, rated_w, now, "Eingang nicht lesbar")
            elif cfg.fallback == "stage":
                self.note = f"Eingang nicht lesbar – Ersatzstufe {cfg.stages[cfg.fallback_stage].label}"
                self._take(cfg, cfg.fallback_stage, rated_w, now, "Eingang nicht lesbar")
            else:
                self.note = "Eingang nicht lesbar – " + ("letzte Stufe wird gehalten" if self.since is not None
                                                         else "noch keine Stufe bekannt")
                self.active = self.describe(cfg, self.stage_idx, rated_w)   # Bezugsgröße kann sich ändern
            return self.active
        self.fallback = False
        pattern = tuple(states)
        if pattern != self.raw:
            self.raw, self.raw_since = pattern, now
        idx = self.match(cfg, states)
        if now - self.raw_since < cfg.debounce_s and idx != self.stage_idx and self.since is not None:
            self.note = "Eingang ändert sich – warte auf stabilen Zustand"
            self.active = self.describe(cfg, self.stage_idx, rated_w)
            return self.active
        new = self.describe(cfg, idx, rated_w)
        cur = self.describe(cfg, self.stage_idx, rated_w)
        if (idx != self.stage_idx and cfg.release_delay_s > 0 and self.since is not None
                and restrictiveness(new) < restrictiveness(cur)):
            if self.pending is None or self.pending.get("index") != idx:
                self.pending = {"index": idx, "at": now}
            left = cfg.release_delay_s - (now - self.pending["at"])
            if left > 0:
                self.note = f"Lockerung in {left:.0f} s"
                self.active = cur
                return self.active
        self.pending = None
        self.note = "" if idx is not None else "keine Stufe passt – keine Einschränkung"
        self._take(cfg, idx, rated_w, now, "Eingänge")
        return self.active

    def _take(self, cfg, idx: int | None, rated_w, now: float, reason: str) -> None:
        old = self.active
        changed = idx != self.stage_idx or self.since is None
        self.stage_idx = idx
        self.active = self.describe(cfg, idx, rated_w)
        if changed:
            self.since = time.time()
            self.over_since, self.violation = None, False
            if self.on_change is not None:
                try:
                    self.on_change(old, self.active, reason)
                except Exception:               # noqa: BLE001
                    log.exception("Meldung Netzbetreibervorgabe")

    def _reset(self) -> None:
        if self.active is not None and self.on_change is not None:
            try:
                self.on_change(self.active, None, "Funktion ausgeschaltet")
            except Exception:                   # noqa: BLE001
                log.exception("Meldung Netzbetreibervorgabe")
        self.raw = None
        self.stage_idx = self.active = self.since = self.pending = None
        self.inputs, self.note, self.fallback, self.test = [], "", False, None
        self.over_since, self.violation = None, False

    def check(self, measured_w: float | None, limit_w: float | None, rated_w: float | None, check_s: float,
              now: float | None = None) -> bool:
        """True, sobald die Grenze länger als check_s deutlich überschritten ist (einmal je Überschreitung)."""
        now = time.monotonic() if now is None else now
        if measured_w is None or limit_w is None:
            self.over_since = None
            return False
        tol = max(100.0, 0.03 * (rated_w or 0.0))
        if measured_w <= limit_w + tol:
            self.over_since, self.violation = None, False
            return False
        if self.over_since is None:
            self.over_since = now
        if not self.violation and now - self.over_since >= check_s:
            self.violation = True
            return True
        return False

    def status(self, cfg) -> dict:
        test_left = None
        if self.test is not None:
            test_left = max(0.0, round(self.test[1] - time.monotonic()))
        return {"enabled": cfg.enabled, "active": self.active, "inputs": self.inputs, "note": self.note,
                "fallback": self.fallback, "since": self.since, "test_s": test_left,
                "pending": self.pending is not None, "violation": self.violation}
