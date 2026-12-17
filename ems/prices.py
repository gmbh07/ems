"""Strompreise für die Kosten- und Ersparnisrechnung.

Je Richtung (Bezug, Einspeisung) eine Quelle:
- fixed: fester Preis in ct/kWh
- url:   Preis von einer Webseite oder JSON-API, die der Anwender verlinkt (z. B. die Tarifseite eines
         Floater-Tarifs, der sich monatlich ändert). Der Link wird alle `check_hours` Stunden geprüft.
- spot:  Börsenpreis je Stunde (aWATTar AT/DE) plus Aufschlag und Faktor

Jeder ermittelte Preis wird mit Gültigkeitsbeginn in der Datenbank gespeichert (Tabelle prices). Für jeden
Zeitpunkt gilt der letzte Eintrag davor. So bleiben vergangene Tage mit dem damals gültigen Preis berechnet,
auch wenn sich der Tarif ändert oder der Link einmal nicht erreichbar ist.
"""
from __future__ import annotations

import asyncio
import bisect
import html
import json
import logging
import re
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from .config import PriceConfig, PriceSource

log = logging.getLogger(__name__)

KEYS = ("grid_import", "grid_export")
UNIT_TO_CT = {"ct_kwh": 1.0, "eur_kwh": 100.0, "eur_mwh": 0.1}
# Standardsuche: erste Zahl vor „ct/kWh“, „Cent/kWh“ oder „€/kWh“
AUTO = re.compile(r"(\d{1,3}(?:[.,]\d{1,6})?)\s*(ct|cent|€|eur|euro)\s*(?:/|pro|je)\s*kwh", re.I)
PLAUSIBLE_CT = (-100.0, 300.0)
USER_AGENT = "ems-preisabfrage/1.0"


class PriceError(ValueError):
    pass


# ---------------------------------------------------------------------- Auslesen
def _number(s: str) -> float:
    s = s.strip().replace("\u00a0", "").replace(" ", "")
    if "," in s and "." in s:                       # 1.234,56 bzw. 1,234.56
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    else:
        s = s.replace(",", ".")
    return float(s)


def _text(body: str) -> str:
    """HTML -> Fließtext (Skripte, Tags und Entitäten entfernen, Leerraum zusammenfassen)."""
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", body)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    return re.sub(r"\s+", " ", html.unescape(body)).strip()


HEADING = re.compile(r"(?is)<(h[1-6]|th|dt|legend|caption)\b[^>]*>(.*?)</\1>")
TITLE_ATTR = re.compile(r"""(?is)\b(?:data-title|data-product|aria-label)\s*=\s*["']([^"']{3,80})["']""")


def _segments(body: str) -> list[tuple[str, str]]:
    """HTML in (Überschrift, Text)-Abschnitte zerlegen. Überschriften = h1-h6, Tabellenkopf, Begriffe."""
    body = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", body)
    body = TITLE_ATTR.sub(lambda m: f"{m.group(0)} >\x00H{m.group(1)}\x00<x ", body)
    body = HEADING.sub(lambda m: f"\x00H{m.group(2)}\x00", body)
    out, heading = [], ""
    for part in re.split(r"\x00", body):
        if part.startswith("H"):
            t = _text(part[1:])
            if t and not AUTO.search(t):
                heading = t[:120]
            continue
        t = _text(part)
        if t:
            out.append((heading, t))
    return out


def candidates(body: str) -> list[dict]:
    """Alle Preise in ct/kWh bzw. €/kWh auf einer Seite, mit Tarifname (Überschrift) und Umgebungstext."""
    res = []
    for heading, text in _segments(body):
        prev_end = 0
        for m in AUTO.finditer(text):
            try:
                raw = _number(m.group(1))
            except ValueError:
                continue
            unit = "ct_kwh" if m.group(2).lower() in ("ct", "cent") else "eur_kwh"
            # Beschriftung: Text seit dem vorigen Preis im selben Abschnitt, höchstens 70 Zeichen
            a = max(prev_end, m.start() - 70)
            before = text[a:m.start()]
            if a > prev_end and " " in before[:20]:
                before = before[before.index(" ") + 1:]
            prev_end = m.end()
            res.append({"index": len(res), "heading": heading, "context": before.strip(),
                        "text": m.group(0), "ct": round(raw * UNIT_TO_CT[unit], 4)})
    return res


def _pick(cands: list[dict], src: PriceSource) -> dict:
    """Gespeicherte Auswahl wiederfinden. Der Tarifname (Überschrift) muss passen; unter mehreren Preisen
    desselben Tarifs entscheidet der ähnlichste Text vor dem Preis (z. B. „Energiepreis im …“), erst dann die
    Position. So verschieben Umbauten der Seite oder neue Tarife die Zuordnung nicht."""
    from difflib import SequenceMatcher

    def sim(a, b):
        return SequenceMatcher(None, (a or "").lower(), (b or "").lower()).ratio()
    if not cands:
        raise PriceError("Keine Preise auf der Seite gefunden")
    pool = cands
    if src.pick_heading:
        pool = [c for c in cands if sim(c["heading"], src.pick_heading) >= 0.85]
        if not pool:
            raise PriceError(f"Tarif „{src.pick_heading}“ nicht mehr auf der Seite – bitte Preis neu auswählen")

    def score(c):
        s = sim(c["context"], src.pick_context) if src.pick_context else 0.0
        return s + (0.15 if src.pick_index is not None and c["index"] == src.pick_index else 0.0)
    best = sorted(pool, key=lambda c: (-score(c), c["index"]))
    if src.pick_context and not src.pick_heading and score(best[0]) < 0.6:
        raise PriceError("Gewählter Preis nicht mehr eindeutig auf der Seite – bitte Preis neu auswählen")
    if len(best) > 1 and abs(score(best[0]) - score(best[1])) < 0.02 and best[0]["ct"] != best[1]["ct"]:
        raise PriceError("Mehrere Preise passen gleich gut – bitte Preis neu auswählen")
    return best[0]


def extract(body: str, src: PriceSource) -> tuple[float, str]:
    """Preis aus der Antwort lesen. Gibt (ct/kWh, gefundene Textstelle) zurück."""
    pattern = (src.pattern or "").strip()
    if not pattern and (src.pick_heading or src.pick_context or src.pick_index is not None):
        c = _pick(candidates(body), src)
        ct = c["ct"] * src.factor + src.add_ct
        if not PLAUSIBLE_CT[0] <= ct <= PLAUSIBLE_CT[1]:
            raise PriceError(f"Unplausibler Preis {ct:.2f} ct/kWh")
        return round(ct, 4), " – ".join(x for x in (c["heading"], f"{c['context']} {c['text']}".strip()) if x)
    if pattern.startswith("json:"):
        try:
            val = json.loads(body)
        except ValueError as exc:
            raise PriceError("Antwort ist kein JSON") from exc
        for part in [p for p in pattern[5:].strip().split(".") if p]:
            if isinstance(val, list):
                try:
                    val = val[int(part)]
                except (ValueError, IndexError) as exc:
                    raise PriceError(f"JSON-Pfad: Index '{part}' nicht vorhanden") from exc
            elif isinstance(val, dict) and part in val:
                val = val[part]
            else:
                raise PriceError(f"JSON-Pfad: '{part}' nicht gefunden")
        try:
            raw, snippet = float(_number(str(val))), f"{pattern[5:]} = {val}"
        except ValueError as exc:
            raise PriceError(f"JSON-Wert ist keine Zahl: {val!r}") from exc
        unit = src.unit
    else:
        text = _text(body)
        if src.anchor:
            i = text.lower().find(src.anchor.lower())
            if i < 0:
                raise PriceError(f"Text „{src.anchor}“ nicht auf der Seite gefunden")
            text = text[i:]
        if pattern:
            try:
                m = re.search(pattern, text, re.I)
            except re.error as exc:
                raise PriceError(f"Suchmuster ungültig: {exc}") from exc
            if not m:
                raise PriceError("Suchmuster passt nicht auf die Seite")
            num = m.group(1) if m.groups() else m.group(0)
            unit = src.unit
        else:
            m = AUTO.search(text)
            if not m:
                raise PriceError("Kein Preis in ct/kWh oder €/kWh gefunden – Suchtext oder Suchmuster angeben")
            num = m.group(1)
            unit = "ct_kwh" if m.group(2).lower() in ("ct", "cent") else "eur_kwh"
        try:
            raw = _number(re.sub(r"[^\d.,\-]", "", num))
        except ValueError as exc:
            raise PriceError(f"„{num}“ ist keine Zahl") from exc
        a, b = max(0, m.start() - 60), min(len(text), m.end() + 20)
        snippet = text[a:b]
    ct = raw * UNIT_TO_CT[unit] * src.factor + src.add_ct
    if not PLAUSIBLE_CT[0] <= ct <= PLAUSIBLE_CT[1]:
        raise PriceError(f"Unplausibler Preis {ct:.2f} ct/kWh – Einheit oder Suchmuster prüfen")
    return round(ct, 4), snippet


async def fetch_price(src: PriceSource, client: httpx.AsyncClient | None = None) -> tuple[float, str]:
    if not src.url:
        raise PriceError("Kein Link hinterlegt")
    own = client is None
    client = client or httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": USER_AGENT})
    try:
        r = await client.get(src.url)
        r.raise_for_status()
        return extract(r.text, src)
    except httpx.HTTPError as exc:
        raise PriceError(f"Seite nicht abrufbar: {exc}") from exc
    finally:
        if own:
            await client.aclose()


# ---------------------------------------------------------------------- Dienst
class PriceService:
    def __init__(self, db, cfg_getter, tz_getter):
        self.db = db
        self._cfg = cfg_getter          # -> PriceConfig (immer aktuell aus den Einstellungen)
        self._tz = tz_getter            # -> Zeitzone der Anlage
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[list[int], list[float]]] = {}
        self.status: dict[str, dict] = {k: {"ok": None, "checked": None, "error": None, "snippet": None,
                                            "ct": None} for k in KEYS}
        self.client_factory = lambda: httpx.AsyncClient(timeout=15, follow_redirects=True,
                                                        headers={"User-Agent": USER_AGENT})
        self._reload()

    @property
    def cfg(self) -> PriceConfig:
        return self._cfg()

    # -------------------------------------------------------------- Speicher
    def _reload(self) -> None:
        cache = {}
        for k in KEYS:
            rows = self.db.query("SELECT ts, ct FROM prices WHERE key=? ORDER BY ts", (k,))
            cache[k] = ([r["ts"] for r in rows], [r["ct"] for r in rows])
        with self._lock:
            self._cache = cache

    def _day_start(self, ts: float) -> int:
        z = ZoneInfo(self._tz())
        return int(datetime.fromtimestamp(ts, z).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    def record(self, key: str, ts: int, ct: float, source: str) -> bool:
        """Preis ab ts speichern, wenn er sich gegenüber dem bisher gültigen ändert. True = geändert."""
        if self.price(key, ts, fallback=False) == round(ct, 4) and \
                self.db.one("SELECT 1 FROM prices WHERE key=? AND ts=?", (key, ts)) is None:
            return False
        self.db.execute("INSERT OR REPLACE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                        (key, int(ts), round(ct, 4), source))
        self._reload()
        return True

    def delete(self, key: str, ts: int) -> None:
        self.db.execute("DELETE FROM prices WHERE key=? AND ts=?", (key, int(ts)))
        self._reload()

    def entries(self, key: str, limit: int = 400) -> list[dict]:
        return self.db.query("SELECT ts, ct, source FROM prices WHERE key=? ORDER BY ts DESC LIMIT ?", (key, limit))

    def price(self, key: str, ts: float, fallback: bool = True) -> float | None:
        """Gültiger Preis (ct/kWh) zum Zeitpunkt ts."""
        with self._lock:
            tss, cts = self._cache.get(key, ([], []))
        i = bisect.bisect_right(tss, ts) - 1
        if i >= 0:
            return cts[i]
        if cts and fallback:
            return cts[0]                  # vor dem ersten Eintrag: ältesten bekannten Preis annehmen
        return getattr(self.cfg, key).fixed_ct if fallback else None

    # -------------------------------------------------------------- Abfrage
    async def check(self, key: str, now: float | None = None) -> dict:
        """Preisquelle einmal abfragen und den Preis für heute speichern."""
        src: PriceSource = getattr(self.cfg, key)
        now = time.time() if now is None else now
        st = self.status[key]
        st["checked"] = now
        try:
            if src.source == "fixed":
                ct, snippet = src.fixed_ct, "fester Preis"
                self.record(key, self._day_start(now), ct, "fest")
            elif src.source == "url":
                async with self.client_factory() as c:
                    ct, snippet = await fetch_price(src, c)
                self.record(key, self._day_start(now), ct, "link")
            else:
                ct, snippet = await self._spot(key, src, now)
            st.update(ok=True, error=None, snippet=snippet, ct=ct)
        except PriceError as exc:
            st.update(ok=False, error=str(exc))
            log.warning("Strompreis %s: %s", key, exc)
        return dict(st)

    async def _spot(self, key: str, src: PriceSource, now: float) -> tuple[float, str]:
        from .tariff import AWATTAR
        start = int((now - 3600) * 1000)
        try:
            async with self.client_factory() as c:
                r = await c.get(AWATTAR[src.market], params={"start": start, "end": start + 2 * 86400 * 1000})
                r.raise_for_status()
                data = r.json().get("data") or []
        except (httpx.HTTPError, ValueError) as exc:
            raise PriceError(f"Börsenpreise nicht abrufbar: {exc}") from exc
        cur = None
        for d in data:
            if d.get("marketprice") is None:
                continue
            ct = d["marketprice"] * UNIT_TO_CT["eur_mwh"] * src.factor + src.add_ct
            ts = int(d["start_timestamp"] / 1000)
            self.db.execute("INSERT OR REPLACE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                            (key, ts, round(ct, 4), "spot"))
            if ts <= now < d["end_timestamp"] / 1000:
                cur = ct
        self._reload()
        if cur is None:
            raise PriceError("Kein Börsenpreis für die aktuelle Stunde")
        return round(cur, 4), f"{len(data)} Stundenpreise geladen"

    async def run(self) -> None:
        """Hintergrundaufgabe: Quellen beim Start und danach zyklisch prüfen."""
        while True:
            for k in KEYS:
                try:
                    await self.check(k)
                except Exception:                   # nie die Schleife beenden
                    log.exception("Strompreisabfrage %s", k)
            await asyncio.sleep(max(1800.0, self.cfg.check_hours * 3600)
                                if not any(getattr(self.cfg, k).source == "spot" for k in KEYS)
                                else min(3600.0, self.cfg.check_hours * 3600))

    def to_dict(self) -> dict:
        now = time.time()
        return {"currency": self.cfg.currency,
                "now": {k: self.price(k, now) for k in KEYS},
                "status": self.status,
                "entries": {k: self.entries(k, 60) for k in KEYS}}


# ---------------------------------------------------------------------- Kosten
def costs(hourly: dict[int, dict[str, float]], price) -> tuple[dict[int, dict], dict]:
    """Kosten je Stunde und gesamt (in Währungseinheiten, z. B. €).

    hourly: Stunde -> {"grid_import": Wh, "grid_export": Wh, "pv": Wh, "battery_charge": Wh,
                       "battery_discharge": Wh, "home": Wh}
    price(key, ts) -> ct/kWh
    """
    per, tot = {}, {"import_cost": 0.0, "export_revenue": 0.0, "pv_savings": 0.0, "without_pv": 0.0}
    for h, e in hourly.items():
        pi, pe = price("grid_import", h), price("grid_export", h)
        gi, ge = e.get("grid_import", 0.0), e.get("grid_export", 0.0)
        self_used = max(0.0, e.get("pv", 0.0) - ge - e.get("battery_charge", 0.0)) + e.get("battery_discharge", 0.0)
        c = {"import_cost": gi / 1000 * pi / 100, "export_revenue": ge / 1000 * pe / 100,
             "pv_savings": self_used / 1000 * pi / 100, "without_pv": e.get("home", 0.0) / 1000 * pi / 100}
        per[h] = c
        for k, v in c.items():
            tot[k] += v
    tot["net"] = tot["import_cost"] - tot["export_revenue"]
    tot["benefit"] = tot["without_pv"] - tot["net"]           # Vorteil gegenüber „ohne PV und Speicher“
    return per, {k: round(v, 2) for k, v in tot.items()}
