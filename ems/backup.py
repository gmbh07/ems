"""Notstromreserve: empfohlener Ladestand für den Speicher, der das Haus bei Stromausfall versorgt.

Die Reserve muss die Nacht überbrücken, von Sonnenuntergang bis Sonnenaufgang. Danach versorgt die PV des
Notstrom-Wechselrichters das Haus und lädt den Speicher wieder auf – andere Wechselrichter schalten sich im Inselbetrieb in
der Regel nicht zu. Wie gut das am Tag danach gelingt, sagt die Wetterprognose: Deckt die PV den Verbrauch voraussichtlich
nicht, kommt die Fehlmenge dieses Tages dazu. Ohne Prognose gilt ein eher trüber Tag der Jahreszeit.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .forecast import plane_kwp, plane_power
from .solar import extraterrestrial, hour_geometry, sun_position, tilted

EFF = 0.95              # Verluste Speicher → Haus (und PV → Speicher)
LOAD_MARGIN = 1.1       # Zuschlag auf den gemessenen Verbrauch
SOC_FLOOR = 5.0         # % – gibt der Speicher auch im Notstrom nicht her
WINDOW_DAYS = 15        # Tage vor und nach dem Stichtag (alle Jahre)
MIN_DAYS = 7            # so viele vollständige Tage braucht ein gemessenes Profil
MODEL_CAUTION = 0.6     # trüber Tag gegenüber dem Monatsmittel, solange Messwerte fehlen
COVER_MAX_H = 72
NIGHT_H = (22, 23, 0, 1, 2, 3, 4)
# mittlerer Klarheitsindex je Monat (Mitteleuropa, Tallage) für die Schätzung ohne Messwerte
KT = (0.33, 0.39, 0.43, 0.45, 0.46, 0.47, 0.49, 0.48, 0.44, 0.38, 0.32, 0.29)
DEFAULT_POS = (47.5, 14.5)
SUNSET_SIN = math.sin(math.radians(-0.83))      # Oberkante der Sonne am Horizont, mit Lichtbrechung


def _drain(level: float, load: float, pv: float) -> float:
    """Fehlende Energie nach einer Stunde (0 = Speicher wieder auf dem Anfangsstand)."""
    net = load - pv
    return level + net if net > 0 else max(0.0, level + net * EFF)


def night(day: date, tz: ZoneInfo, lat: float, lon: float) -> tuple[float, float]:
    """(Sonnenuntergang am Tag `day`, Sonnenaufgang danach) als Zeitstempel, auf rund eine Minute genau."""
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=tz).timestamp()
    dark = [t for t in (noon + i * 300 for i in range(289)) if sun_position(t, lat, lon)[0] < SUNSET_SIN]
    if not dark:                                         # Mitternachtssonne
        return noon + 43200, noon + 43200

    def edge(a: float, b: float) -> float:               # zwischen hell und dunkel halbieren
        light = sun_position(a, lat, lon)[0] >= SUNSET_SIN
        while b - a > 30:
            m = (a + b) / 2
            a, b = (m, b) if (sun_position(m, lat, lon)[0] >= SUNSET_SIN) == light else (a, m)
        return b
    return edge(dark[0] - 300, dark[0]), edge(dark[-1], dark[-1] + 300)


def requirement(load: list[float], pv, sunset: float, sunrise: float, sunset2: float,
                tz: ZoneInfo) -> tuple[float, float, float]:
    """(Bedarf der Nacht, größte Entnahme bis zum nächsten Sonnenuntergang, was dem Speicher dann noch fehlt) in Wh.
    load: Verbrauch je Tagesstunde, pv: f(Stundenbeginn) → Erzeugung am Tag danach."""
    def parts(a: float, b: float):
        h = int(a) // 3600 * 3600
        while h < b:
            yield h, (min(b, h + 3600) - max(a, h)) / 3600 * load[datetime.fromtimestamp(h, tz).hour]
            h += 3600
    dark = level = peak = sum(wh for _, wh in parts(sunset, sunrise))
    for h, wh in parts(sunrise, sunset2):
        level = _drain(level, wh, pv(h))
        peak = max(peak, level)
    return dark, peak, level


def soc_for(need_wh: float, capacity_wh: float) -> float:
    return need_wh / EFF / capacity_wh * 100 + SOC_FLOOR


def recommend(need_wh: float, capacity_wh: float, max_soc: float = 100.0) -> tuple[int, bool]:
    """(empfohlener Ladestand auf 5 % aufgerundet, reicht der Speicher für den ganzen Bedarf?)"""
    soc = math.ceil(soc_for(need_wh, capacity_wh) / 5 - 1e-6) * 5
    return int(min(soc, max_soc)), soc <= max_soc


def next_advice(old: dict | None, soc: float, today: str) -> dict:
    """Automatische Reserve nachführen: Anheben sofort, Absenken höchstens einmal am Tag (kein Hin und Her mit der
    Wetterprognose). old/Ergebnis: {"soc", "day"} – day ist der Tag der letzten Änderung."""
    if old is None or soc > old["soc"] or (soc < old["soc"] and old["day"] != today):
        return {"soc": soc, "day": today}
    return old


def cover_hours(soc: float, capacity_wh: float, day: list[tuple[float, float]], start: int) -> int:
    """Wie viele Stunden ein Ladestand ab der Stunde start reicht (höchstens COVER_MAX_H)."""
    energy, level = max(0.0, soc - SOC_FLOOR) / 100 * capacity_wh * EFF, 0.0
    for i in range(COVER_MAX_H):
        level = _drain(level, *day[(start + i) % 24])
        if level > energy + 1e-6:
            return i
    return COVER_MAX_H


# ---------------------------------------------------------------------------- Verbrauch und PV je Tagesstunde
def _by_day(rows, tz: ZoneInfo) -> dict[date, dict[int, float]]:
    out: dict[date, dict[int, float]] = {}
    for bucket, wh in rows:
        dt = datetime.fromtimestamp(bucket, tz)
        day = out.setdefault(dt.date(), {})
        day[dt.hour] = day.get(dt.hour, 0.0) + wh
    return out


def _near(day: date, target: date) -> bool:
    diff = abs(day.timetuple().tm_yday - target.timetuple().tm_yday)
    return min(diff, 365 - diff) <= WINDOW_DAYS


def _spread(day: dict[int, float]) -> bool:
    """Importierte Tagessumme, gleichmäßig auf alle Stunden verteilt? Sie sagt nichts über den Verbrauch in der Nacht."""
    mid = sorted(day.values())[len(day) // 2]            # zwei Ausreißer: doppelte Stunde der Zeitumstellung
    return sum(abs(w - mid) > 0.01 * abs(mid) for w in day.values()) <= 2


def _night_missing(day: dict[int, float]) -> bool:
    """Nachts ohne jeden Verbrauch: Dann fehlt ein Messwert (z. B. der Netzbezug in einem Import), kein Haus braucht nichts."""
    return sum(day.get(h, 0.0) < 1 for h in NIGHT_H) >= 2


def _mean24(days: list[dict[int, float]]) -> list[float]:
    return [sum(d.get(h, 0.0) for d in days) / len(days) for h in range(24)]


def _model_day(target: date, tz: ZoneInfo, lat: float, lon: float, planes: list, efficiency: float,
               ac_limit_w: float | None) -> list[float]:
    """Mittlere PV-Leistung je Stunde aus Sonnenstand, Ausrichtung und typischer Bewölkung des Monats."""
    out, start = [], datetime(target.year, target.month, target.day, tzinfo=tz)
    for h in range(24):
        t = start.timestamp() + h * 3600
        geom = hour_geometry(t, lat, lon)
        cosz = sum(max(0.0, c) for c, _ in geom) / len(geom)
        ghi = KT[target.month - 1] * extraterrestrial(t) * cosz
        w = sum(plane_power(tilted(ghi, t, lat, lon, p[1], p[2], geom), 10.0, p[0], efficiency, p[3]) for p in planes) \
            if ghi > 0 else 0.0
        out.append(min(w, ac_limit_w) if ac_limit_w else w)
    return out


class BackupPlanner:
    """Bedarf je Gerät; liest nur aus der Datenbank (im Thread aufrufen)."""

    def __init__(self, db, cfg, forecast=None):
        self.db, self.cfg, self.forecast = db, cfg, forecast

    def compute(self, series_id: str, rated_w: float | None, rated_all_w: float | None,
                now: float | None = None) -> dict:
        now = now or time.time()
        tz = ZoneInfo(self.cfg.site.timezone)
        today = datetime.fromtimestamp(now, tz).date()
        hour0 = int(now) // 3600 * 3600
        since = int(now) - 3 * 366 * 86400

        def rows(key):
            return self.db.rows("SELECT bucket, wh FROM energy WHERE key=? AND bucket>=? AND bucket<?", (key, since, hour0))
        home = {d: v for d, v in _by_day(rows("site:home"), tz).items() if not _night_missing(v)}
        hourly = {d for d, v in home.items() if not _spread(v)}      # Tage mit echtem Tagesverlauf
        if self.cfg.site.island_shed_loads:              # im Inselbetrieb abgeschaltet: zählen nicht zum Bedarf
            for key in ("site:ev", "site:heater"):
                for day, hrs in _by_day(rows(key), tz).items():
                    for h, wh in hrs.items():
                        if h in home.get(day, {}):
                            home[day][h] = max(0.0, home[day][h] - wh)
        # Tageswerte aus Importen (alles in einer Stunde) und angebrochene Tage zählen nicht
        home = {d: v for d, v in home.items() if len(v) >= 23 and d < today}
        pv = {d: v for d, v in _by_day(rows(f"dev:{series_id}:pv"), tz).items() if d < today and len(v) >= 6}
        site_pv = _by_day(rows("site:pv"), tz)
        share = self._share(pv, site_pv, today, rated_w, rated_all_w)

        recent = [v for d, v in home.items() if d >= today - timedelta(days=30)]
        course = [home[d] for d in sorted(hourly & home.keys())[-60:]]

        def load24(target: date) -> tuple[list[float], str]:
            near = [d for d in home if _near(d, target)]
            real = [home[d] for d in near if d in hourly]
            if len(real) >= MIN_DAYS:
                return _mean24(real), "season"
            if len(near) >= MIN_DAYS:                    # nur Tagessummen: Menge von damals, Tagesverlauf der letzten Wochen
                mean, sums = _mean24(course) if len(course) >= MIN_DAYS else [], sum(sum(home[d].values()) for d in near) / len(near)
                return ([w * sums / sum(mean) for w in mean], "daily") if sum(mean) > 0 else (_mean24([home[d] for d in near]), "season")
            if len(recent) >= MIN_DAYS:
                return _mean24(recent), "recent"
            return [self.cfg.forecast.base_load_w] * 24, "base"

        def pv24(target: date) -> tuple[list[float], str]:
            days = [v for d, v in pv.items() if _near(d, target)]
            if len(days) >= MIN_DAYS:                    # Tagesgang wie gemessen, Menge eines eher trüben Tages (30 %)
                mean, sums = _mean24(days), sorted(sum(v.values()) for v in days)
                low, avg = sums[int(len(sums) * 0.3)], sum(sums) / len(sums)
                return [w * min(1.0, low / avg) if avg > 0 else 0.0 for w in mean], "measured"
            return [w * MODEL_CAUTION for w in self._model(target, tz, share, rated_w)], "model"

        lat, lon = self._pos()
        evening = today if now >= night(today - timedelta(days=1), tz, lat, lon)[1] else today - timedelta(days=1)   # laufende oder nächste Nacht
        sunset, sunrise = night(evening, tz, lat, lon)
        after = evening + timedelta(days=1)
        sunset2 = night(after, tz, lat, lon)[0]
        load, load_source = load24(evening)
        load = [w * LOAD_MARGIN for w in load]
        sun = self._forecast_day(now, tz, share, sunrise, sunset2)
        pv_source = "forecast"
        if sun is None:                                  # keine Prognose bis dahin: eher trüber Tag der Jahreszeit
            sun, pv_source = pv24(after)
        dark, need, left = requirement(load, lambda b: sun[datetime.fromtimestamp(b, tz).hour], sunset, sunrise, sunset2, tz)

        def month(m: int) -> float:
            d = date(today.year, m, 15)
            a, b = night(d, tz, lat, lon)
            return requirement([w * LOAD_MARGIN for w in load24(d)[0]], lambda _: 0.0, a, b, b, tz)[0]
        clock = lambda t: datetime.fromtimestamp(t, tz).strftime("%H:%M")      # noqa: E731
        return {"need_wh": need, "night_wh": dark, "extra_wh": need - dark, "left_wh": left, "sunset": clock(sunset), "sunrise": clock(sunrise),
                "start_hour": datetime.fromtimestamp(sunset + 1800, tz).hour, "load_source": load_source, "pv_source": pv_source,
                "load_day_wh": requirement(load, lambda _: 0.0, sunrise, sunset2, sunset2, tz)[0], "pv_day_wh": sum(sun),
                "hours": list(zip(load, sun)), "months": [month(m) for m in range(1, 13)]}

    def _pos(self) -> tuple[float, float]:
        f = self.cfg.forecast
        return (f.latitude, f.longitude) if f.latitude is not None and f.longitude is not None else DEFAULT_POS

    @staticmethod
    def _share(pv, site_pv, today, rated_w, rated_all_w) -> float:
        """Anteil dieses Wechselrichters an der gesamten PV-Erzeugung."""
        since = today - timedelta(days=60)
        days = [d for d in pv if d >= since and d in site_pv]
        own, total = (sum(sum(x[d].values()) for d in days) for x in (pv, site_pv))
        if len(days) >= MIN_DAYS and total > 0:
            return min(1.0, own / total)
        return min(1.0, rated_w / rated_all_w) if rated_w and rated_all_w else 1.0

    def _model(self, target: date, tz: ZoneInfo, share: float, rated_w: float | None) -> list[float]:
        f = self.cfg.forecast
        lat, lon = self._pos()
        day = target.isoformat()
        planes = [(plane_kwp(m := p.model_dump(), day), p.tilt, p.azimuth, m) for p in f.planes if p.kwp > 0 and p.valid_on(day)]
        if not planes:                                   # keine Dachflächen eingetragen: Nennleistung, 30° Süd
            planes, share = [((rated_w or 0.0) / 1000, 30.0, 0.0, None)], 1.0
        return [min(w * share, rated_w or math.inf)
                for w in _model_day(target, tz, lat, lon, planes, f.efficiency_pct / 100, None)]

    def _forecast_day(self, now: float, tz: ZoneInfo, share: float, sunrise: float, sunset: float) -> list[float] | None:
        """PV dieses Wechselrichters je Tagesstunde laut Wetterprognose (vorsichtig: Sicherheitsanteil bzw. unterer Wert).
        None, wenn die Prognose den Tag nicht ganz abdeckt."""
        fc = self.forecast
        if fc is None or not fc.active:
            return None
        safety, out = self.cfg.forecast.safety_pct / 100, [0.0] * 24
        first = int(sunrise) // 3600 * 3600
        hours = {b: p for b, p, _ in fc.hours(min(now, sunrise), 72)}
        for b in range(first, int(sunset), 3600):
            if b not in fc.raw or b not in hours:
                return None
            band = fc.band_at(b)
            out[datetime.fromtimestamp(b, tz).hour] += hours[b] * (min(safety, band[0]) if band else safety) * share
        return out
