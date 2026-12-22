"""Ortstage schnell bestimmen (Auswertungen rechnen für jede Stunde vieler Jahre denselben Tag aus)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


class LocalDays:
    """Ortsdatum zu einem Zeitpunkt. Merkt sich die Grenzen des letzten Tages: aufeinanderfolgende Stunden desselben
    Tages (auch mit 23 oder 25 Stunden bei der Zeitumstellung) brauchen keine Umrechnung."""

    def __init__(self, tz: ZoneInfo | str):
        self.tz = ZoneInfo(tz) if isinstance(tz, str) else tz
        self._hit: tuple[float, float, date | None] = (1.0, 0.0, None)

    def __call__(self, ts: float) -> date:
        lo, hi, d = self._hit
        if lo <= ts < hi:
            return d
        d = datetime.fromtimestamp(ts, self.tz).date()
        n = d + timedelta(days=1)
        self._hit = (datetime(d.year, d.month, d.day, tzinfo=self.tz).timestamp(),
                     datetime(n.year, n.month, n.day, tzinfo=self.tz).timestamp(), d)
        return d
