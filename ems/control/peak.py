"""Viertelstunden-Messung am Netzanschluss.

Ab 2027 richtet sich der Leistungspreis der Netzentgelte (SNE-G-V) nach dem höchsten Viertelstunden-Mittelwert des
Bezugs im Kalendermonat. Diese Klasse integriert den Netzbezug je Marktintervall (00, 15, 30, 45 Minuten),
meldet abgeschlossene Viertelstunden (für die Statistik) und liefert der Regelung den in der laufenden Viertelstunde
noch erlaubten Bezug: Wer am Anfang kurz mehr bezieht, muss später weniger beziehen – kurze Spitzen sind erlaubt,
solange der Mittelwert unter der Grenze bleibt.
"""
from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

Q = 900                     # Länge eines Marktintervalls in s
MAX_GAP = 30.0              # längere Lücken nicht integrieren


class QuarterMeter:
    def __init__(self, on_complete=None, tz: str = "Europe/Vienna"):
        self.on_complete = on_complete          # f(ts_start, import_kw, home_kw, covered_s)
        self.tz = tz
        self.q_start: int | None = None
        self.import_wh = 0.0
        self.home_wh = 0.0
        self.covered = 0.0
        self._last: float | None = None
        self.last: dict | None = None           # zuletzt abgeschlossene Viertelstunde
        self.month: str | None = None
        self.month_peak_kw = 0.0                # höchster Viertelstunden-Bezug im laufenden Monat
        self.month_peak_ts: int | None = None

    # ------------------------------------------------------------------ Erfassung
    def _month_of(self, ts: float) -> str:
        try:
            return datetime.fromtimestamp(ts, ZoneInfo(self.tz)).strftime("%Y-%m")
        except Exception:                       # noqa: BLE001 – unbekannte Zeitzone
            return datetime.fromtimestamp(ts).strftime("%Y-%m")

    def set_peak(self, month: str, kw: float, ts: int | None) -> None:
        """Monatsspitze nach einem Neustart aus der Statistik übernehmen."""
        if month == self.month or self.month is None:
            self.month = month
            if kw > self.month_peak_kw:
                self.month_peak_kw, self.month_peak_ts = kw, ts

    def update(self, grid_w: float | None, home_w: float | None, now: float | None = None) -> None:
        now = time.time() if now is None else now
        qs = int(now // Q) * Q
        if self.q_start is None:
            self.q_start = qs
        elif qs != self.q_start:
            if self._last is not None and self._last < qs and grid_w is not None:
                # Zyklus über die Grenze: Anteil bis zur Grenze noch der alten Viertelstunde zuordnen
                part = min(qs - self._last, MAX_GAP)
                self._add(grid_w, home_w, part)
                self._last = qs
            self._complete()
            self.q_start = qs
        if self._last is not None and grid_w is not None:
            dt = now - self._last
            if 0 < dt <= MAX_GAP:
                self._add(grid_w, home_w, dt)
        self._last = now

    def _add(self, grid_w, home_w, dt) -> None:
        self.import_wh += max(0.0, float(grid_w)) * dt / 3600.0
        if home_w is not None:
            self.home_wh += max(0.0, float(home_w)) * dt / 3600.0
        self.covered += dt

    def _complete(self) -> None:
        if self.covered >= Q * 0.5:             # nur ausreichend erfasste Viertelstunden werten
            imp = self.import_wh / (self.covered / 3600.0) / 1000.0
            home = self.home_wh / (self.covered / 3600.0) / 1000.0
            self.last = {"ts": self.q_start, "import_kw": imp, "home_kw": home, "covered": self.covered}
            month = self._month_of(self.q_start)
            if month != self.month:
                self.month, self.month_peak_kw, self.month_peak_ts = month, 0.0, None
            if imp > self.month_peak_kw:
                self.month_peak_kw, self.month_peak_ts = imp, self.q_start
            if self.on_complete:
                try:
                    self.on_complete(self.q_start, imp, home, self.covered)
                except Exception:               # noqa: BLE001
                    pass
        self.import_wh = self.home_wh = self.covered = 0.0

    # ------------------------------------------------------------------ Regelung
    def elapsed(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        return 0.0 if self.q_start is None else max(0.0, now - self.q_start)

    def current_kw(self, now: float | None = None) -> float | None:
        """Mittlerer Bezug der laufenden Viertelstunde bisher."""
        if self.covered < 1:
            return None
        return self.import_wh / (self.covered / 3600.0) / 1000.0

    def projected_kw(self, grid_w: float | None, now: float | None = None) -> float | None:
        """Mittelwert am Ende der Viertelstunde, wenn der Bezug so bleibt wie jetzt."""
        if self.q_start is None or grid_w is None:
            return None
        left = max(0.0, self.q_start + Q - (time.time() if now is None else now))
        return (self.import_wh + max(0.0, grid_w) * left / 3600.0) / (Q / 3600.0) / 1000.0

    def allowed_w(self, limit_w: float, now: float | None = None) -> float:
        """In diesem Augenblick erlaubter Bezug, damit der Viertelstunden-Mittelwert `limit_w` nicht übersteigt."""
        if self.q_start is None:
            return limit_w
        now = time.time() if now is None else now
        left = self.q_start + Q - now
        if left <= 5:
            return limit_w
        budget = limit_w * Q / 3600.0 - self.import_wh
        return max(0.0, budget * 3600.0 / left)

    def status(self, grid_w: float | None = None) -> dict:
        return {"start": self.q_start, "current_kw": self.current_kw(), "projected_kw": self.projected_kw(grid_w),
                "last": self.last, "month": self.month, "month_peak_kw": self.month_peak_kw,
                "month_peak_ts": self.month_peak_ts}
