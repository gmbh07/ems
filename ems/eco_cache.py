"""Ergebnis der Wirtschaftlichkeit vorhalten: Die Rechnung über alle Jahre dauert, die Seite soll sofort da sein.

* Geänderte Eingaben (Einstellungen, Preise, Gutschriften, importierte oder nachgetragene Energie) → neu rechnen.
* Nur der laufende Tag ist weitergezählt → das vorhandene Ergebnis sofort liefern und im Hintergrund erneuern.
* run() rechnet nach dem Start und nach geänderten Eingaben vor, danach höchstens einmal je Stunde.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import costcenters, oemag
from .economy import calculate

log = logging.getLogger(__name__)

FRESH_S = 120                    # so lange gilt ein Ergebnis ohne Erneuerung
MAX_AGE_S = 3600                 # älter wird es nicht mehr ausgeliefert
CHECK_S = 300                    # Prüfabstand im Hintergrund


class EconomyCache:
    def __init__(self, ems):
        self.ems = ems
        self._hit: tuple[tuple, float, dict] | None = None      # Fingerabdruck, Zeitpunkt, Ergebnis
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    def _stamp(self) -> tuple:
        """Fingerabdruck der Eingaben; Energie nur bis gestern (der laufende Tag ändert sich jede Minute)."""
        cfg, db = self.ems.cfg, self.ems.db
        today = datetime.now(ZoneInfo(cfg.site.timezone)).replace(hour=0, minute=0, second=0, microsecond=0)
        oemag.ensure_schema(db)
        devs = [db.rows("SELECT COUNT(*), TOTAL(wh) FROM energy WHERE key=? AND bucket<?", (k, int(today.timestamp())))[0]
                for c in cfg.economy.cost_centers for sid in c.devices for k in costcenters.device_keys(db, sid)]
        return (*devs, cfg.economy.model_dump_json(), cfg.grid_fees.model_dump_json(), cfg.prices.model_dump_json(),
                cfg.site.timezone, today.timestamp(), self.ems.gridfees.table.get("version"),
                *db.rows("SELECT COUNT(*), TOTAL(wh) FROM energy WHERE key>='site:' AND key<'site;' AND bucket<?",
                         (int(today.timestamp()),)),
                *db.rows("SELECT COUNT(*), MAX(ts), TOTAL(ct) FROM prices"),
                *db.rows("SELECT COUNT(*), MAX(added), TOTAL(total_eur) FROM oemag"))

    def _calculate(self) -> dict:
        e = self.ems
        return {**calculate(e.db, e.cfg.economy, e.prices.price, e.cfg.site.timezone, time.time(), e.gridfees,
                            e.prices.grid_part), "as_of": time.time()}

    def _valid(self, stamp: tuple, max_age: float) -> bool:
        return self._hit is not None and self._hit[0] == stamp and time.monotonic() - self._hit[1] < max_age

    async def _refresh(self) -> dict:
        async with self._lock:                       # mehrere Anfragen: nur einmal rechnen
            stamp = await self.ems.db.read(self._stamp)
            if not self._valid(stamp, FRESH_S):
                self._hit = (stamp, time.monotonic(), await self.ems.db.read(self._calculate))
            return self._hit[2]

    async def _refresh_quiet(self) -> None:
        try:
            await self._refresh()
        except Exception:                            # noqa: BLE001 – die nächste Anfrage zeigt den Fehler
            log.exception("Wirtschaftlichkeit im Hintergrund rechnen")

    async def get(self) -> dict:
        stamp = await self.ems.db.read(self._stamp)
        if not self._valid(stamp, MAX_AGE_S):
            return dict(await self._refresh())
        if not self._valid(stamp, FRESH_S) and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._refresh_quiet(), name="economy-refresh")
        return dict(self._hit[2])

    async def run(self) -> None:
        await asyncio.sleep(20)                      # erst den Start der Anlage abwarten
        while True:
            if self.ems.cfg.economy.investments:
                try:
                    if not self._valid(await self.ems.db.read(self._stamp), MAX_AGE_S - CHECK_S):
                        await self._refresh()
                except Exception:                    # noqa: BLE001 – Vorausrechnen ist nicht nötig für den Betrieb
                    log.exception("Wirtschaftlichkeit vorausrechnen")
            await asyncio.sleep(CHECK_S)
