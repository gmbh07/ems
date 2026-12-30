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
from .websec import CappedClient

log = logging.getLogger(__name__)

KEYS = ("grid_import", "grid_export")
UNIT_TO_CT = {"ct_kwh": 1.0, "eur_kwh": 100.0, "eur_mwh": 0.1}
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


HEADING = re.compile(r"(?is)<(h[1-6]|dt|legend|caption)\b[^>]*>(.*?)</\1>")
TITLE_ATTR = re.compile(r"""(?is)\b(?:data-title|data-product|aria-label)\s*=\s*["']([^"']{3,80})["']""")
# Preis ohne „/kWh“ direkt dahinter („Energiepreis pro kWh 33,77 Cent“): Einheit dahinter prüfen
PRICE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.,]\d{1,6})?)\s*(ct|cent|€|eur|euro)\b\.?"
                   r"(?:\s*(?:/|pro|je)\s*([a-zäöü]+))?", re.IGNORECASE)
# Preisverlauf als Diagramm-Daten (data-chart-labels="2026-01-01|…" data-chart-values="17.09|…")
CHART = re.compile(r"(?is)<[a-z][^>]*\bdata-chart-values\s*=\s*[\"']([^\"']+)[\"'][^>]*>")
ATTR = re.compile(r"""(?is)\b(data-[a-z-]+)\s*=\s*["']([^"']*)["']""")
CHART_MARK = "\x01"
COL_MARK = "\x02"            # Spaltenüberschrift einer Preistabelle, steht hinter dem Zellinhalt
CELL = re.compile(r"(?is)(<t([dh])\b[^>]*>)(.*?)(</t\2>)")
AMOUNT = re.compile(r"(?i)\d[\d.,]*\s*(?:€|euro|eur|ct|cent|%)(?![a-zäöü])\.?"
                    r"(?:\s*(?:inkl|exkl|zzgl|incl|excl)\.?(?:\s*\d+\s*%)?\s*(?:ust|mwst)\.?|\s*(?:ust|mwst)\.)?")


def _tables(body: str) -> str:
    """Spaltenüberschriften (z. B. „exkl. 20% USt.“ / „inkl. 20% USt.“) an die Zellen der Preistabelle hängen,
    damit Netto- und Bruttopreis derselben Zeile unterscheidbar sind."""
    def table(m):
        head: list[str] = []

        def row(r):
            nonlocal head
            cells = list(CELL.finditer(r.group(0)))
            if not head and cells and any(c.group(2).lower() == "h" for c in cells[1:]):
                head = [_text(c.group(3)) for c in cells]
                return r.group(0)
            if not head:
                return r.group(0)
            out, pos = [], 0
            for i, c in enumerate(cells):
                out.append(r.group(0)[pos:c.start()])
                lab = head[i] if 0 < i < len(head) else ""
                out.append(c.group(1) + c.group(3) + (f" {COL_MARK}{lab}{COL_MARK}" if lab else "") + c.group(4))
                pos = c.end()
            return "".join(out) + r.group(0)[pos:]
        return re.sub(r"(?is)<tr\b.*?</tr>", row, m.group(0))
    return re.sub(r"(?is)<table\b.*?</table>", table, body)


def _chart(tag: str) -> dict | None:
    """Monatswerte aus einem Diagramm-Element lesen: [(Datum ab, Wert)], sortiert."""
    a = {k.lower(): v for k, v in ATTR.findall(tag)}
    labels = [x.strip() for x in a.get("data-chart-labels", "").split("|")]
    out = []
    for lab, val in zip(labels, a.get("data-chart-values", "").split("|")):
        m = re.match(r"(\d{4})-(\d{2})(?:-(\d{2}))?$", lab)
        try:
            v = _number(val)
        except ValueError:
            continue
        if m and PLAUSIBLE_CT[0] < v < PLAUSIBLE_CT[1]:
            out.append((f"{m.group(1)}-{m.group(2)}-{m.group(3) or '01'}", v))
    if len(out) < 2:
        return None
    out.sort()
    kind = a.get("data-product-type") or a.get("data-chart-energy-type") or ""
    return {"series": out, "kind": kind}


def _segments(body: str) -> tuple[list[tuple[str, str]], list[dict]]:
    """HTML in (Überschrift, Text)-Abschnitte zerlegen. Überschriften = h1-h6, Begriffe, Legenden.
    Tabellenköpfe (th) bleiben Text, damit der Tarifname über einer Preistabelle erhalten bleibt.
    Preisdiagramme werden als Marke im Text vermerkt."""
    body = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", body)
    charts: list[dict] = []

    def chart(m):
        c = _chart(m.group(0))
        if c is None:
            return m.group(0)
        charts.append(c)
        return f"{m.group(0)} {CHART_MARK}{len(charts) - 1}{CHART_MARK} "
    body = CHART.sub(chart, body)
    body = _tables(body)
    body = TITLE_ATTR.sub(lambda m: f"{m.group(0)} >\x00H7{m.group(1)}\x00<x ", body)
    body = HEADING.sub(lambda m: f"\x00H{m.group(1)[1:] if m.group(1)[0] in 'hH' else '7'}"
                                 f"{m.group(2)}\x00", body)
    body = re.sub(r"(?i)</t[dh]>", " | ", body)                # Tabellenzellen trennen
    out, stack = [], []                                        # [(Ebene, Text)]
    for part in re.split(r"\x00", body):
        if part.startswith("H"):
            lvl = int(part[1]) if part[1:2].isdigit() else 7
            t = _text(part[2:] if part[1:2].isdigit() else part[1:])
            if t and not any(_prices(t)):
                stack = [x for x in stack if x[0] < lvl] + [(lvl, t[:80])]
            continue
        t = _text(part)
        if t:
            # Tarifname: die zwei untersten Überschriften (ohne Seitentitel h1), z. B. „Garantierter
            # Energiepreis › Ihre monatliche Preisberechnung“
            names = [x[1] for x in stack if x[0] > 1] or [x[1] for x in stack]
            out.append((" › ".join(names[-2:]), t))
    return out, charts


def _prices(text: str):
    """Preise je kWh im Text: (Match, Wert in ct/kWh). Ohne „/kWh“ hinter dem Preis zählt „ct“/„Cent“ nur,
    wenn kurz davor von kWh die Rede ist (z. B. „Energiepreis pro kWh … 33,77 Cent“); Preise pro Monat,
    Jahr usw. werden übergangen."""
    for m in PRICE.finditer(text):
        unit, per = m.group(2).lower(), (m.group(3) or "").lower()
        if per:
            if per != "kwh":
                continue
        elif unit not in ("ct", "cent") or "kwh" not in text[max(0, m.start() - 80):m.start()].lower():
            continue
        try:
            raw = _number(m.group(1))
        except ValueError:
            continue
        yield m, round(raw * UNIT_TO_CT["ct_kwh" if unit in ("ct", "cent") else "eur_kwh"], 4)


def candidates(body: str) -> list[dict]:
    """Alle Preise je kWh auf einer Seite, mit Tarifname (Überschrift) und Beschriftung (Text davor).
    Preisdiagramme ergeben je einen Eintrag „Preisverlauf“ mit allen Monatswerten (series)."""
    res = []
    segs, charts = _segments(body)
    for heading, text in segs:
        prev_end, last_ctx, col = 0, "", 0
        marks = [(m.start(), m.end(), None, int(m.group(1))) for m in re.finditer(
            rf"{CHART_MARK}(\d+){CHART_MARK}", text)]
        hits = sorted([(m.start(), m.end(), (m, ct), None) for m, ct in _prices(text)] + marks)
        for start, end, hit, chart in hits:
            if chart is not None:
                c = charts[chart]
                (last_day, last_v) = c["series"][-1]
                res.append({"index": len(res), "heading": heading,
                            "context": "Preisverlauf" + (f" ({c['kind']})" if c["kind"] else ""),
                            "text": f"{len(c['series'])} Werte {c['series'][0][0]} … {last_day}",
                            "ct": round(last_v, 4), "series": c["series"]})
                prev_end = end
                continue
            m, ct = hit
            colm = re.match(rf"\s*{COL_MARK}([^{COL_MARK}]*){COL_MARK}", text[end:])
            # Beschriftung: Text seit dem vorigen Preis im selben Abschnitt, höchstens 70 Zeichen
            a = max(prev_end, start - 70)
            before = re.sub(rf"{COL_MARK}[^{COL_MARK}]*{COL_MARK}", "", text[a:start])
            if a > prev_end and " " in before[:20]:
                before = before[before.index(" ") + 1:]
            cells = [c.strip() for c in before.split("|") if re.search(r"[^\W\d_]{3}", c)]
            before = cells[-1] if cells else ""
            # andere Beträge davor abschneiden: „Grundpauschale 4,20 Euro inkl. 20% USt. Energiepreis pro kWh“
            v = list(AMOUNT.finditer(before))
            if v and re.search(r"[^\W\d_]{3}", before[v[-1].end():]):
                before = before[v[-1].end():].strip(" .:")
            if not before and last_ctx:                 # weitere Spalte derselben Tabellenzeile
                col += 1
                before = last_ctx if colm else f"{last_ctx} ({col + 1}. Wert)"
            else:
                last_ctx, col = before, 0
            if colm and colm.group(1):
                before = f"{before} ({colm.group(1)})".strip()
            prev_end = end + (colm.end() if colm else 0)
            res.append({"index": len(res), "heading": heading, "context": before,
                        "text": m.group(0), "ct": ct})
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
        def head_sim(h):        # der eigentliche Tarifname (unterste Überschrift) muss passen
            return min(sim(h, src.pick_heading), sim(h.split(" › ")[-1], src.pick_heading.split(" › ")[-1]))
        pool = [c for c in cands if head_sim(c["heading"]) >= 0.85]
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


def extract(body: str, src: PriceSource, now: float | None = None, tz: str | None = None) -> tuple[float, str]:
    """Preis aus der Antwort lesen. Gibt (ct/kWh, gefundene Textstelle) zurück."""
    ct, snippet, _ = extract_series(body, src, now, tz)
    return ct, snippet


def extract_series(body: str, src: PriceSource, now: float | None = None, tz: str | None = None) \
        -> tuple[float, str, list[tuple[str, float]] | None]:
    """Wie extract, zusätzlich alle Werte eines gewählten Preisverlaufs [(gültig ab JJJJ-MM-TT, ct/kWh)]
    (sonst None). Der zurückgegebene Preis ist dann der Wert, der zum Zeitpunkt now gilt."""
    pattern = (src.pattern or "").strip()
    if not pattern and (src.pick_heading or src.pick_context or src.pick_index is not None):
        c = _pick(candidates(body), src)
        label = " – ".join(x for x in (c["heading"], f"{c['context']} {c['text']}".strip()) if x)
        if c.get("series"):
            series = [(d, round(v * src.factor + src.add_ct, 4)) for d, v in c["series"]]
            today = datetime.fromtimestamp(time.time() if now is None else now,
                                           ZoneInfo(tz) if tz else None).strftime("%Y-%m-%d")
            valid = [x for x in series if x[0] <= today] or series[:1]
            if any(not PLAUSIBLE_CT[0] <= v <= PLAUSIBLE_CT[1] for _, v in series):
                raise PriceError("Unplausibler Wert im Preisverlauf – Faktor/Aufschlag prüfen")
            return valid[-1][1], f"{label} (gültig ab {valid[-1][0]})", series
        ct = c["ct"] * src.factor + src.add_ct
        if not PLAUSIBLE_CT[0] <= ct <= PLAUSIBLE_CT[1]:
            raise PriceError(f"Unplausibler Preis {ct:.2f} ct/kWh")
        return round(ct, 4), label, None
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
                m = re.search(pattern, text, re.IGNORECASE)
            except re.error as exc:
                raise PriceError(f"Suchmuster ungültig: {exc}") from exc
            if not m:
                raise PriceError("Suchmuster passt nicht auf die Seite")
            num = m.group(1) if m.groups() else m.group(0)
            unit = src.unit
        else:
            hit = next(_prices(text), None)         # erster Preis je kWh (auch „… pro kWh 33,77 Cent“)
            if not hit:
                raise PriceError("Kein Preis in ct/kWh oder €/kWh gefunden – Suchtext oder Suchmuster angeben")
            m = hit[0]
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
    return round(ct, 4), snippet, None


async def fetch_price(src: PriceSource, client: httpx.AsyncClient | None = None, now: float | None = None,
                      tz: str | None = None) \
        -> tuple[float, str, list[tuple[str, float]] | None]:
    """Link abrufen und Preis lesen: (ct/kWh, Textstelle, Preisverlauf oder None)."""
    if not src.url:
        raise PriceError("Kein Link hinterlegt")
    own = client is None
    client = client or CappedClient(timeout=15, follow_redirects=True, headers={"User-Agent": USER_AGENT})
    try:
        r = await client.get(src.url)
        r.raise_for_status()
        return extract_series(r.text, src, now, tz)
    except httpx.HTTPError as exc:
        raise PriceError(f"Seite nicht abrufbar: {exc}") from exc
    finally:
        if own:
            await client.aclose()


# ---------------------------------------------------------------------- Dienst
class PriceService:
    def __init__(self, db, cfg_getter, tz_getter):
        self.grid_fn = None              # ts → Netzentgelte + Abgaben je kWh brutto (Wirtschaftlichkeit → Netzentgelte)
        self.db = db
        self._cfg = cfg_getter          # -> PriceConfig (immer aktuell aus den Einstellungen)
        self._tz = tz_getter            # -> Zeitzone der Anlage
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[list[int], list[float]]] = {}
        self.status: dict[str, dict] = {k: {"ok": None, "checked": None, "error": None, "snippet": None,
                                            "ct": None} for k in KEYS}
        self.client_factory = lambda: CappedClient(timeout=15, follow_redirects=True,
                                                        headers={"User-Agent": USER_AGENT})
        self._reload()

    @property
    def cfg(self) -> PriceConfig:
        return self._cfg()

    # -------------------------------------------------------------- Speicher
    def _reload(self) -> None:
        cache = {}
        for k in KEYS:
            rows = self.db.rows("SELECT ts, ct FROM prices WHERE key=? ORDER BY ts", (k,))
            cache[k] = ([r[0] for r in rows], [r[1] for r in rows])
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

    def record_series(self, key: str, series: list[tuple[str, float]]) -> None:
        """Preisverlauf der Tarifseite übernehmen (z. B. Monatswerte eines Floater-Tarifs): jeder Wert gilt ab
        seinem Datum bis zum nächsten. Automatisch ermittelte Einträge in diesem Zeitraum werden ersetzt,
        manuell eingetragene bleiben erhalten."""
        z = ZoneInfo(self._tz())
        starts = [int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=z).timestamp()) for d, _ in series]
        for i, (ts, (_, ct)) in enumerate(zip(starts, series)):
            end = starts[i + 1] if i + 1 < len(starts) else 2 ** 40
            self.db.execute("DELETE FROM prices WHERE key=? AND ts>? AND ts<? AND source IN ('link','verlauf')",
                            (key, ts, end))
            if self.db.one("SELECT 1 FROM prices WHERE key=? AND ts=? AND source='manuell'", (key, ts)):
                continue
            self.db.execute("INSERT OR REPLACE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                            (key, ts, round(ct, 4), "verlauf"))
        self._reload()

    def delete(self, key: str, ts: int) -> None:
        self.db.execute("DELETE FROM prices WHERE key=? AND ts=?", (key, int(ts)))
        self._reload()

    def entries(self, key: str, limit: int = 400) -> list[dict]:
        return self.db.query("SELECT ts, ct, source FROM prices WHERE key=? ORDER BY ts DESC LIMIT ?", (key, limit))

    def grid_part(self, ts: float) -> float:
        """Netzentgelte + Abgaben (ct/kWh), die automatisch zum Bezugspreis kommen (je Stunde, mit SNAP/WiNAP)."""
        if not self.grid_fn or not getattr(self.cfg, "grid_import").grid_auto:
            return 0.0
        try:
            return self.grid_fn(ts) or 0.0
        except Exception:                     # noqa: BLE001 – Preise dürfen daran nicht scheitern
            return 0.0

    def price(self, key: str, ts: float, fallback: bool = True) -> float | None:
        """Gültiger Preis (ct/kWh) zum Zeitpunkt ts (Bezug: mit automatischen Netzentgelten, falls eingestellt)."""
        p = self._price(key, ts, fallback)
        if p is not None and key == "grid_import":
            p += self.grid_part(ts)
        return p

    def _price(self, key: str, ts: float, fallback: bool = True) -> float | None:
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
                    ct, snippet, series = await fetch_price(src, c, now, self._tz())
                if series:
                    self.record_series(key, series)
                else:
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
        if "home" in e:
            # Ersparnis = vermiedener Netzbezug (Verbrauch − Bezug). Nicht aus PV − Einspeisung je Stunde: stammen die
            # Werte aus verschiedenen Quellen oder wurden Tageswerte auf Stunden verteilt, passen PV und Einspeisung
            # stundenweise nicht zusammen, und ein Abschneiden bei 0 würde Eigenverbrauch erfinden.
            home = e["home"]
            self_used = home - gi
        else:   # ohne Verbrauchswert (z. B. nur Netzbezug/Einspeisung): Verbrauch = Bezug + Eigenverbrauch
            self_used = max(0.0, e.get("pv", 0.0) - ge - e.get("battery_charge", 0.0)) + e.get("battery_discharge", 0.0)
            home = gi + self_used
        c = {"import_cost": gi / 1000 * pi / 100, "export_revenue": ge / 1000 * pe / 100,
             "pv_savings": self_used / 1000 * pi / 100, "without_pv": home / 1000 * pi / 100}
        per[h] = c
        for k, v in c.items():
            tot[k] += v
    tot["net"] = tot["import_cost"] - tot["export_revenue"]
    tot["benefit"] = tot["without_pv"] - tot["net"]           # Vorteil gegenüber „ohne PV und Speicher“
    return per, {k: round(v, 2) for k, v in tot.items()}
