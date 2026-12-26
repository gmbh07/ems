"""Notstromreserve: empfohlener Ladestand für den Speicher, der das Haus bei Stromausfall versorgt.

Gesucht ist die Energie, die der Speicher braucht, um das Haus ab dem ungünstigsten Zeitpunkt (meist Sonnenuntergang)
24 Stunden lang zu versorgen. Tagsüber hilft nur die PV des Notstrom-Wechselrichters selbst – andere Wechselrichter
schalten sich im Inselbetrieb in der Regel nicht zu. Dadurch ergibt sich die Jahreszeit von selbst: kurze Nächte und
viel Sonne im Sommer, lange Nächte und wenig Sonne im Winter.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .forecast import plane_kwp, plane_power
from .solar import extraterrestrial, hour_geometry, tilted

HORIZON_H = 24          # so lange soll die Reserve reichen
EFF = 0.95              # Verluste Speicher → Haus (und PV → Speicher)
LOAD_MARGIN = 1.1       # Zuschlag auf den gemessenen Verbrauch
SOC_FLOOR = 5.0         # % – gibt der Speicher auch im Notstrom nicht her
WINDOW_DAYS = 15        # Tage vor und nach dem Stichtag (alle Jahre)
MIN_DAYS = 7            # so viele vollständige Tage braucht ein gemessenes Profil
MODEL_CAUTION = 0.6     # trüber Tag gegenüber dem Monatsmittel, solange Messwerte fehlen
COVER_MAX_H = 72
# mittlerer Klarheitsindex je Monat (Mitteleuropa, Tallage) für die Schätzung ohne Messwerte
KT = (0.33, 0.39, 0.43, 0.45, 0.46, 0.47, 0.49, 0.48, 0.44, 0.38, 0.32, 0.29)
DEFAULT_POS = (47.5, 14.5)


def _drain(level: float, load: float, pv: float) -> float:
    """Fehlende Energie nach einer Stunde (0 = Speicher wieder auf dem Anfangsstand)."""
    net = load - pv
    return level + net if net > 0 else max(0.0, level + net * EFF)


def requirement(hours: list[tuple[float, float]], starts: int = 24, horizon: int = HORIZON_H) -> tuple[float, int]:
    """Größter Energiebedarf (Wh) aus dem Speicher über alle Startstunden. hours: (Verbrauch, PV) je Stunde; ein Tag
    (24 Werte) wird wiederholt. Liefert (Bedarf, ungünstigste Startstunde)."""
    n, best, at, steps = len(hours), 0.0, 0, horizon
    for s in range(min(starts, n)):
        level = peak = 0.0
        k = 0
        for i in range(horizon):
            level = _drain(level, *hours[(s + i) % n])
            if level > peak:
                peak, k = level, i
        # gleicher Bedarf: der Start mit der kürzesten Zeit bis zum Tiefpunkt (Sonnenuntergang statt Vormittag davor)
        if peak > best + 1e-6 or (peak > best - 1e-6 and k < steps):
            best, at, steps = max(best, peak), s, k
    return best, at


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
    """Wie viele Stunden ein Ladestand ab der ungünstigsten Stunde reicht (höchstens COVER_MAX_H)."""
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
        home = _by_day(rows("site:home"), tz)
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

        def load24(target: date) -> tuple[list[float], str]:
            days = [v for d, v in home.items() if _near(d, target)]
            if len(days) >= MIN_DAYS:
                return _mean24(days), "season"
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

        def day(target: date):
            load, ls = load24(target)
            sun, ps = pv24(target)
            hrs = [(l * LOAD_MARGIN, p) for l, p in zip(load, sun)]
            need, start = requirement(hrs)
            return {"hours": hrs, "need_wh": need, "start": start, "load_source": ls, "pv_source": ps}
        cur = day(today)
        season_need = cur["need_wh"]
        fc_need = self._forecast_need(now, tz, share, [l for l, _ in cur["hours"]])
        return {"need_wh": max(season_need, fc_need or 0.0), "season_need_wh": season_need, "forecast_need_wh": fc_need,
                "start_hour": cur["start"], "load_source": cur["load_source"], "pv_source": cur["pv_source"],
                "load_day_wh": sum(l for l, _ in cur["hours"]), "pv_day_wh": sum(p for _, p in cur["hours"]),
                "hours": cur["hours"],
                "months": [day(date(today.year, m, 15))["need_wh"] for m in range(1, 13)]}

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
        lat, lon = (f.latitude, f.longitude) if f.latitude is not None and f.longitude is not None else DEFAULT_POS
        day = target.isoformat()
        planes = [(plane_kwp(m := p.model_dump(), day), p.tilt, p.azimuth, m) for p in f.planes if p.kwp > 0 and p.valid_on(day)]
        if not planes:                                   # keine Dachflächen eingetragen: Nennleistung, 30° Süd
            planes, share = [((rated_w or 0.0) / 1000, 30.0, 0.0, None)], 1.0
        return [min(w * share, rated_w or math.inf)
                for w in _model_day(target, tz, lat, lon, planes, f.efficiency_pct / 100, None)]

    def _forecast_need(self, now: float, tz: ZoneInfo, share: float, load: list[float]) -> float | None:
        """Bedarf der nächsten Tage mit der Wetterprognose (vorsichtig: Sicherheitsanteil bzw. unterer Wert)."""
        fc = self.forecast
        if fc is None or not fc.active:
            return None
        safety, hrs = self.cfg.forecast.safety_pct / 100, []
        for b, p, _ in fc.hours(now, 48):
            if b not in fc.raw:
                break
            band = fc.band_at(b)
            p *= min(safety, band[0]) if band else safety
            hrs.append((load[datetime.fromtimestamp(b, tz).hour], p * share))
        if len(hrs) < HORIZON_H + 1:                     # Prognose reicht nicht weit genug
            return None
        return requirement(hrs, starts=len(hrs) - HORIZON_H + 1)[0]
