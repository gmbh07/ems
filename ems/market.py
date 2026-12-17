"""Marktpreis für Ökostrom je Quartal (Österreich, veröffentlicht von E-Control).

Viele Einspeiseverträge vergüten nach diesem Marktpreis, mindestens aber einen Anteil davon (60-%-Regel). Das EMS
liest die Quartalswerte von der verlinkten Seite, speichert sie mit Quartalsbeginn in der Tabelle prices
(key export_market) und prüft den Link zyklisch. Gerechnet wird in der Wirtschaftlichkeit mit Marktpreis × Anteil,
sofern für das Quartal kein tatsächlich ausbezahlter Wert per Hand eingetragen ist.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx

from .economy import MARKET_KEY
from .prices import USER_AGENT, PriceError, _number, _text

log = logging.getLogger(__name__)

ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4}
# Quartalsangaben: „Q3 2026“, „3. Quartal 2026“, „Quartal 3/2026“, „III/2026“, „2026 Q3“
QUARTER = re.compile(
    r"(?ix)(?:"
    r"\bq\s*(?P<a>[1-4])\s*[/.\- ]?\s*(?P<ay>20\d\d)"
    r"|\b(?P<b>[1-4])\s*\.\s*quartal[a-z]*\s*(?P<by>20\d\d)"
    r"|\bquartal\s*(?P<c>[1-4])\s*[/.\- ]\s*(?P<cy>20\d\d)"
    r"|\b(?P<d>iv|iii|ii|i)\s*[/.] \s*(?P<dy>20\d\d)"
    r"|\b(?P<ey>20\d\d)\s*[/.\- ]?\s*q\s*(?P<e>[1-4])"
    r")\b")
# Preis mit Einheit; Faktor auf ct/kWh
VALUE = re.compile(r"(?i)(-?\d{1,4}(?:[.,]\d{1,4})?)\s*(?:(euro|eur|€)\s*/\s*mwh|(ct|cent)\s*(?:/|pro|je)?\s*(?:kwh)?)\b")
# Diagrammdaten (Highcharts): "data":[[1790812800000,152.82],…] mit Zeitstempel (ms) des Quartalsbeginns, €/MWh
SERIES = re.compile(r'(?s)"data"\s*:\s*(\[\s*\[\s*\d{12,13}\s*,.*?\]\s*\])\s*,\s*"name"\s*:\s*"([^"]*)"')
# eingebundene Dokumente mit den Diagrammdaten (iframe/$.get), nur vom selben Server
EMBED = re.compile(r"""(?i)(?:\$\.get\(\s*|<iframe[^>]*\bsrc\s*=\s*)["']([^"']+\.html?)["']""")


def _quarter(m: re.Match) -> date:
    for k in "abcde":
        if m.group(k):
            n = ROMAN.get(m.group(k).lower()) or int(m.group(k))
            return date(int(m.group(f"{k}y")), (n - 1) * 3 + 1, 1)
    raise ValueError


def _to_ct(m: re.Match) -> float:
    v = _number(m.group(1))
    return v / 10 if m.group(2) else v


def parse_series(body: str) -> dict[date, float]:
    """Quartalswerte aus eingebetteten Diagrammdaten (Reihe mit „Marktpreis“ im Namen)."""
    out: dict[date, float] = {}
    for m in SERIES.finditer(body):
        if "marktpreis" not in m.group(2).lower():
            continue
        try:
            pairs = json.loads(m.group(1))
        except ValueError:
            continue
        for ms, v in pairs:
            if v is None:
                continue
            d = datetime.fromtimestamp(ms / 1000 + 43200, timezone.utc).date()   # Mitte des Tages: Zeitzonen egal
            if d.day == 1 and d.month in (1, 4, 7, 10):
                out[d] = round(float(v) / 10, 4)                                # €/MWh -> ct/kWh
    return out


def parse_market(body: str) -> list[tuple[date, float]]:
    """Quartal → Marktpreis in ct/kWh.
    1. eingebettete Diagrammdaten (alle Quartale),
    2. Fließtext: „152,82 Euro/MWh … für das 3. Quartal 2026“ bzw. „… der für das 4. Quartal 2026 Gültigkeit hat.
       Dieser Marktpreis beträgt 152,82 Euro/MWh“ (Wert mit Einheit €/MWh oder ct/kWh),
    3. Tabellenzeilen „Q3 2026 | 10,92 ct/kWh“."""
    found = parse_series(body)
    body = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", body)
    text = _text(body)
    quarters = list(QUARTER.finditer(text))
    for v in VALUE.finditer(text):
        after = re.match(r"\W{0,3}(?:für|fuer|im|in)\s+(?:das|dem)?\s*", text[v.end():v.end() + 20], re.IGNORECASE)
        q = None
        if after:
            q = next((m for m in quarters if m.start() == v.end() + after.end()), None)
        if q is None:
            before = [m for m in quarters if m.end() <= v.start() and v.start() - m.end() <= 120]
            if before and not VALUE.search(text, before[-1].end(), v.start()):
                gap = text[before[-1].end():v.start()]
                # über ein Satzende hinweg nur, wenn der neue Satz vom Marktpreis spricht
                parts = re.split(r"[.!?]\s+(?=[*A-ZÄÖÜ])", gap)
                if len(parts) == 1 or "marktpreis" in parts[-1].lower():
                    q = before[-1]
        if q is None:
            continue
        try:
            ct = _to_ct(v)
            found.setdefault(_quarter(q), ct)
        except ValueError:
            continue
    return sorted((q, ct) for q, ct in found.items() if -50 <= ct <= 200)


class MarketService:
    def __init__(self, db, cfg_getter, tz_getter):
        self.db = db
        self._cfg = cfg_getter              # -> EconomyConfig
        self._tz = tz_getter
        self.status = {"ok": None, "checked": None, "error": None, "count": 0, "latest": None}
        self.client_factory = lambda: httpx.AsyncClient(timeout=20, follow_redirects=True,
                                                        headers={"User-Agent": USER_AGENT})

    def store(self, values: list[tuple[date, float]]) -> int:
        z = ZoneInfo(self._tz())
        n = 0
        for q, ct in values:
            ts = int(datetime(q.year, q.month, 1, tzinfo=z).timestamp())
            old = self.db.one("SELECT ct FROM prices WHERE key=? AND ts=?", (MARKET_KEY, ts))
            if old is None or abs(old["ct"] - ct) > 1e-6:
                self.db.execute("INSERT OR REPLACE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                                (MARKET_KEY, ts, round(ct, 4), "e-control"))
                n += 1
        return n

    async def check(self) -> dict:
        cfg = self._cfg()
        st = self.status
        st["checked"] = time.time()
        try:
            async with self.client_factory() as c:
                r = await c.get(cfg.market_url)
                r.raise_for_status()
                found = dict(parse_market(r.text))
                # Diagrammdaten aus eingebundenen Dokumenten desselben Servers (Verlauf aller Quartale)
                host = urlparse(str(r.url)).netloc
                for link in list(dict.fromkeys(EMBED.findall(r.text)))[:3]:
                    url = urljoin(str(r.url), link)
                    if urlparse(url).netloc != host:
                        continue
                    try:
                        sub = await c.get(url)
                        sub.raise_for_status()
                    except httpx.HTTPError as exc:
                        log.info("Marktpreis-Diagramm %s nicht abrufbar: %s", url, exc)
                        continue
                    for q, ct in parse_series(sub.text).items():
                        found.setdefault(q, ct)
            values = sorted(found.items())
            if not values:
                raise PriceError("Keine Quartalspreise auf der Seite gefunden")
            changed = self.store(values)
            q, ct = values[-1]
            st.update(ok=True, error=None, count=len(values), changed=changed,
                      latest={"quarter": f"{q.year}-Q{(q.month - 1) // 3 + 1}", "ct": ct})
        except (httpx.HTTPError, PriceError) as exc:
            st.update(ok=False, error=f"Marktpreis nicht abrufbar: {exc}")
            log.warning("Marktpreis: %s", exc)
        return dict(st)

    async def run(self) -> None:
        while True:
            cfg = self._cfg()
            if cfg.export_source == "market":
                try:
                    await self.check()
                except Exception:                   # nie die Schleife beenden
                    log.exception("Marktpreisabfrage")
            await asyncio.sleep(cfg.market_check_hours * 3600 if cfg.export_source == "market" else 3600)
