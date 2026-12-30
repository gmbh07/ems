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

from .economy import MARKET_KEY, spot_key, url_key
from .prices import USER_AGENT, PriceError, _number, _text
from .websec import CappedClient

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
        self.status = {"ok": None, "checked": None, "error": None, "count": 0, "latest": None}   # Marktpreis
        self.spot_status = {"ok": None, "checked": None, "error": None, "fetched": 0}
        self.url_status = {"ok": None, "checked": None, "results": {}}
        self.client_factory = lambda: CappedClient(timeout=20, follow_redirects=True,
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

    # ------------------------------------------------------------------ Börsenpreise (aWATTar)
    async def check_spot(self, now: float | None = None) -> dict:
        """Stundenpreise der Börse für alle Zeiträume mit Börsen-Tarif nachladen (fehlende Tage, je Abruf bis
        31 Tage). Gespeichert wird der reine Börsenpreis in ct/kWh; Faktor/Aufschlag rechnet der Tarif."""
        from .tariff import AWATTAR
        cfg = self._cfg()
        now = time.time() if now is None else now
        z = ZoneInfo(self._tz())
        st = self.spot_status
        st["checked"] = now
        plans = [p for p in (*cfg.import_tariffs, *cfg.export_tariffs) if p.kind == "spot"]
        fetched, errors = 0, []
        today = datetime.fromtimestamp(now, z).date()
        for market in sorted({p.market for p in plans}):
            key = spot_key(market)
            days = set()
            for p in plans:
                if p.market != market:
                    continue
                d = date.fromisoformat(p.from_date)
                end = min(date.fromisoformat(p.to_date) if p.to_date else today, today)
                while d <= end:
                    days.add(d)
                    d = date.fromordinal(d.toordinal() + 1)
            have: dict[date, int] = {}
            for r in self.db.query("SELECT ts FROM prices WHERE key=?", (key,)):
                dd = datetime.fromtimestamp(r["ts"], z).date()
                have[dd] = have.get(dd, 0) + 1
            missing = sorted(d for d in days if have.get(d, 0) < (20 if d < today else 1))
            chunks: list[list[date]] = []
            for d in missing:
                if chunks and (d - chunks[-1][0]).days < 31 and (d - chunks[-1][-1]).days == 1:
                    chunks[-1].append(d)
                else:
                    chunks.append([d])
            async with self.client_factory() as c:
                for ch in chunks[:24]:                       # höchstens ~2 Jahre je Lauf
                    a = int(datetime(ch[0].year, ch[0].month, ch[0].day, tzinfo=z).timestamp() * 1000)
                    e = ch[-1]
                    b = int(datetime(e.year, e.month, e.day, tzinfo=z).timestamp() * 1000) + 86400 * 1000
                    try:
                        r = await c.get(AWATTAR[market], params={"start": a, "end": b})
                        r.raise_for_status()
                        rows = r.json().get("data") or []
                    except (httpx.HTTPError, ValueError) as exc:
                        errors.append(f"Börsenpreise {market}: {exc}")
                        break
                    self.db.executemany(
                        "INSERT OR REPLACE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                        [(key, int(x["start_timestamp"] / 1000), round(x["marketprice"] / 10, 4), "börse")
                         for x in rows if x.get("marketprice") is not None])
                    fetched += len(rows)
                    await asyncio.sleep(0.5)
        st.update(ok=not errors, error="; ".join(errors) or None, fetched=fetched)
        return dict(st)

    # ------------------------------------------------------------------ Tarifseiten (Link)
    async def check_urls(self, now: float | None = None) -> dict:
        """Tarife mit Link einmal täglich abfragen und den Preis ab heute speichern (bei Änderung)."""
        from .config import PriceSource
        from .prices import fetch_price
        cfg = self._cfg()
        now = time.time() if now is None else now
        z = ZoneInfo(self._tz())
        today = datetime.fromtimestamp(now, z).date()
        st = self.url_status
        st["checked"] = now
        res = {}
        for p in (*cfg.import_tariffs, *cfg.export_tariffs):
            if p.kind != "url" or p.from_date > today.isoformat() or (p.to_date and p.to_date < today.isoformat()):
                continue
            key = url_key(p)
            try:
                async with self.client_factory() as c:
                    ct, snippet, series = await fetch_price(PriceSource(source="url", url=p.url, anchor=p.anchor), c,
                                                            now, self._tz())
                # Preisverlauf der Seite (z. B. Monatswerte eines Floater-/Flex-Tarifs) rückwirkend speichern;
                # bereits gespeicherte Werte bleiben, damit vergangene Monate ihren damaligen Preis behalten
                for d, v in series or []:
                    t0 = int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=z).timestamp())
                    self.db.execute("INSERT OR IGNORE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                                    (key, t0, round(v, 4), "verlauf"))
                ts = int(datetime(today.year, today.month, today.day, tzinfo=z).timestamp())
                last = self.db.one("SELECT ct FROM prices WHERE key=? AND ts<=? ORDER BY ts DESC LIMIT 1", (key, ts))
                if last is None or abs(last["ct"] - ct) > 1e-6:
                    self.db.execute("INSERT OR REPLACE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                                    (key, ts, round(ct, 4), "link"))
                res[p.label or p.url] = {"ok": True, "ct": ct, "snippet": snippet}
            except PriceError as exc:
                res[p.label or p.url] = {"ok": False, "error": str(exc)}
        st.update(ok=all(v["ok"] for v in res.values()) if res else None, results=res)
        return dict(st)

    async def check_all(self) -> dict:
        cfg = self._cfg()
        kinds = {p.kind for p in (*cfg.import_tariffs, *cfg.export_tariffs)}
        # Marktpreis immer abrufen (Vergleichsspalte unter Einspeisevergütung), auch wenn die Tarife
        # z. B. aus einem Import als feste Preise oder aus OeMAG-Gutschriften kommen
        if "market" in kinds or cfg.market_url:
            await self.check()
        if "spot" in kinds:
            await self.check_spot()
        if "url" in kinds:
            await self.check_urls()
        return {"market": self.status, "spot": self.spot_status, "url": self.url_status}

    async def run(self) -> None:
        while True:
            try:
                await self.check_all()
            except Exception:                       # nie die Schleife beenden
                log.exception("Abfrage der Online-Tarife")
            await asyncio.sleep(self._cfg().market_check_hours * 3600)
