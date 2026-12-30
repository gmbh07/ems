"""Dynamischer Stromtarif (Börsenpreis je Stunde bzw. Viertelstunde).

Quellen:
- aWATTar Österreich / Deutschland: öffentliche API ohne Schlüssel (EUR/MWh, Börsenpreis ohne Aufschläge)
- manuell: feste Niedertarif-Zeiten (z. B. 22:00-06:00)

Genutzt für das Netzladen des Speichers in den günstigsten Stunden und als Anzeige.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from .websec import CappedClient

log = logging.getLogger(__name__)

AWATTAR = {"awattar_at": "https://api.awattar.at/v1/marketdata",
           "awattar_de": "https://api.awattar.de/v1/marketdata"}
REFRESH_S = 3600


class Tariff:
    def __init__(self):
        self.slots: list[tuple[float, float, float]] = []   # (start, ende, ct/kWh)
        self.source: str | None = None
        self.error: str | None = None
        self.updated = 0.0
        self._task: asyncio.Task | None = None
        self.cheap = False                      # vom Regler gesetzt: Netzladen jetzt erlaubt

    # ------------------------------------------------------------------ Daten
    def maybe_refresh(self, source: str, manual: str = "", tz: str = "Europe/Vienna") -> None:
        """Im Regelzyklus aufrufen: lädt bei Bedarf im Hintergrund neu."""
        if source != self.source:
            self.slots, self.updated, self.source, self.error = [], 0.0, source, None
        if source == "manual":
            self.slots = manual_slots(manual, tz)
            self.updated = time.time()
            return
        if source not in AWATTAR or (self._task and not self._task.done()):
            return
        if time.time() - self.updated < (REFRESH_S if self.slots else 300):
            return
        self._task = asyncio.get_running_loop().create_task(self._fetch(AWATTAR[source]))

    async def _fetch(self, url: str) -> None:
        self.updated = time.time()
        try:
            async with CappedClient(timeout=10) as c:
                start = int((time.time() - 3600) * 1000)
                r = await c.get(url, params={"start": start, "end": start + 2 * 86400 * 1000})
                r.raise_for_status()
                data = r.json().get("data") or []
            self.slots = [(d["start_timestamp"] / 1000, d["end_timestamp"] / 1000, d["marketprice"] / 10.0)
                          for d in data if d.get("marketprice") is not None]
            self.error = None
        except Exception as exc:                 # Netzwerkfehler: alte Preise behalten
            self.error = f"Preise nicht abrufbar: {exc}"
            log.warning("Tarif: %s", self.error)

    # ------------------------------------------------------------------ Auswertung
    def price_now(self, now: float | None = None) -> float | None:
        now = time.time() if now is None else now
        return next((p for s, e, p in self.slots if s <= now < e), None)

    def cheapest_now(self, hours: float, now: float | None = None, max_price: float | None = None) -> bool:
        """Liegt der aktuelle Zeitabschnitt unter den günstigsten `hours` Stunden der bekannten Zukunft?"""
        now = time.time() if now is None else now
        cur = next(((s, e, p) for s, e, p in self.slots if s <= now < e), None)
        if cur is None:
            return False
        if max_price is not None and cur[2] <= max_price:
            return True
        if hours <= 0:
            return False
        future = sorted((x for x in self.slots if x[1] > now), key=lambda x: (x[2], x[0]))
        chosen, total = [], 0.0
        for s, e, p in future:
            if total >= hours * 3600:
                break
            chosen.append(s)
            total += e - max(s, now)
        return cur[0] in chosen

    def to_dict(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        manual = self.source == "manual"
        up = [p for s, e, p in self.slots if e > now]
        price = self.price_now(now)
        return {"source": self.source, "error": self.error,
                "price_ct": None if manual or price is None else round(price, 2),
                "min_ct": None if manual or not up else round(min(up), 2),
                "cheap_now": self.cheap, "low_tariff": manual and price == 0.0,
                "slots": [] if manual else [{"start": s, "end": e, "ct": round(p, 3)}
                                            for s, e, p in self.slots if e > now - 3600][:96]}


def manual_slots(spec: str, tz: str = "Europe/Vienna", days: int = 2) -> list[tuple[float, float, float]]:
    """„22:00-06:00, 12:00-14:00“ -> Niedertarif 0 ct, sonst 1 ct (nur zur Auswahl der Ladezeiten)."""
    z = ZoneInfo(tz)
    today = datetime.now(z).replace(hour=0, minute=0, second=0, microsecond=0)
    cheap = set()
    for part in (spec or "").split(","):
        if "-" not in part:
            continue
        a, b = (x.strip() for x in part.split("-", 1))
        try:
            ha, hb = int(a.split(":")[0]), int(b.split(":")[0])
        except ValueError:
            continue
        h = ha
        while h != hb:
            cheap.add(h)
            h = (h + 1) % 24
    out = []
    for i in range(-1, days * 24):
        s = today + timedelta(hours=i)
        out.append((s.timestamp(), (s + timedelta(hours=1)).timestamp(), 0.0 if s.hour in cheap else 1.0))
    return out
