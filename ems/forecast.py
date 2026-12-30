"""PV-Prognose aus Standort und Dachflächen, Verbrauchsprofil und Hilfen für die Regelung.

Ablauf:
  * Adresse -> Koordinaten über OpenStreetMap Nominatim (nur auf Knopfdruck, max. 1 Anfrage/s)
  * Einstrahlung auf die geneigte Fläche (GTI) und Lufttemperatur stündlich von Open-Meteo,
    je Dachfläche eine Abfrage (Neigung, Ausrichtung). Die letzten Tage werden mitgeladen.
  * PV-Leistung = GTI × kWp × Systemwirkungsgrad × Temperaturfaktor, optional begrenzt (WR-Leistung)
  * Kalibrierung: gemessene PV-Erzeugung der letzten 14 Tage gegen die Prognose für dieselben Stunden.
    Verwendet wird ein oberes Quantil der Stundenverhältnisse, damit abgeregelte Stunden
    (Einspeisegrenze) den Faktor nicht nach unten ziehen. Faktor 0,5 … 1,5.
  * Verbrauchsprofil: durchschnittlicher Hausverbrauch je Stunde (Werktag/Wochenende) der letzten 14 Tage

Mehrere Quellen (alle kostenlos, ohne Schlüssel): je gewähltem Wettermodell von Open-Meteo eine eigene Rechnung
(z. B. DWD ICON-D2, ECMWF, GFS) und auf Wunsch Forecast.Solar (öffentlicher Zugang, Abruflimit je Stunde – höchstens
alle 30 min abgefragt). Jede Quelle wird für sich kalibriert; kombiniert wird gewichtet nach ihrem Fehler: die
stündlich festgehaltene Prognose jeder Quelle (forecast_log „src:<quelle>“) wird mit der gemessenen Erzeugung der
letzten 14 Tage verglichen, Gewicht = 1 / Fehler². Fällt eine Quelle aus, rechnen die übrigen weiter.

Die Regelung fragt nur bereits berechnete Werte ab (keine Netzwerkzugriffe im Regelzyklus).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import date as _date
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from .websec import CappedClient

log = logging.getLogger(__name__)

USER_AGENT = "ems-pv-prognose/1.0"
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
HISTORY_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"   # archivierte Prognosen ab 2022
PAST_DAYS = 14
FORECAST_DAYS = 3
TEMP_COEFF = -0.004          # Leistungsänderung je °C Zelltemperatur über 25 °C
CALIB_DAYS = 14
CALIB_QUANTILE = 0.7
REFRESH_S = 3600
FSOLAR_URL = "https://api.forecast.solar/estimate"
GEOSPHERE_URL = "https://dataset.api.hub.geosphere.at/v1/timeseries/forecast"
GEOSPHERE_BBOX = (43.0, 5.03, 51.5, 22.57)   # Gebiet des Modells C-LAEF (Breite min, Länge min, Breite max, Länge max)
FSOLAR_MIN_S = 1800          # öffentlicher Zugang: Abruflimit je Stunde – höchstens alle 30 min abfragen
MIN_ERR_PCT = 5.0            # kleinster Fehler für die Gewichtung (sonst dominiert eine Quelle nach wenigen Tagen)
WEIGHT_MIN_HOURS = 24        # so viele aussagekräftige Stunden braucht eine Quelle für ein eigenes Gewicht
SOURCE_NAMES = {"om:best_match": "Open-Meteo (Standardauswahl)", "om:icon_d2": "DWD ICON-D2",
                "om:icon_eu": "DWD ICON-EU", "om:ecmwf_ifs025": "ECMWF IFS", "om:gfs_seamless": "NOAA GFS",
                "om:meteofrance_seamless": "Météo-France", "om:ukmo_seamless": "UK Met Office",
                "fsolar": "Forecast.Solar", "geosphere": "GeoSphere Austria (C-LAEF 1 km)"}


def source_ids(cfg) -> list[str]:
    return ([f"om:{m}" for m in cfg.models] + (["geosphere"] if getattr(cfg, "geosphere", False) else [])
            + (["fsolar"] if cfg.forecast_solar else []))


def parse_geosphere(data: dict, params: list[str]) -> dict[str, dict[int, float]]:
    """GeoSphere-Zeitreihe (GeoJSON) → {Parameter: {Stundenbeginn: Wert}}. Strahlungswerte sind Mittel über die
    Stunde vor dem Zeitstempel – Schlüssel ist daher Zeitstempel − 1 h (wie bei Open-Meteo)."""
    times = [datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() for t in data.get("timestamps") or []]
    feats = data.get("features") or []
    if not times or not feats:
        raise ValueError("leer")
    pars = (feats[0].get("properties") or {}).get("parameters") or {}
    out = {}
    for p in params:
        vals = (pars.get(p) or {}).get("data")
        if vals is None:
            raise ValueError(p)
        out[p] = {int(t) - 3600: (None if v is None else float(v)) for t, v in zip(times, vals)}
    return out


def source_error(series: dict[int, float], measured: dict[int, float], factor: float, kwp: float,
                 now: float) -> tuple[float | None, int]:
    """Mittlere absolute Abweichung (in % der mittleren Erzeugung) über aussagekräftige Stunden."""
    limit = max(50.0, kwp * 100.0)
    pairs = [(series[b] * factor, measured.get(b, 0.0)) for b in series
             if b + 3600 <= now and (series[b] * factor >= limit or measured.get(b, 0.0) >= limit)]
    if len(pairs) < WEIGHT_MIN_HOURS:
        return None, len(pairs)
    act = sum(a for _, a in pairs)
    if act <= 0:
        return None, len(pairs)
    return round(sum(abs(f - a) for f, a in pairs) / act * 100, 1), len(pairs)


def blend(sources: dict[str, dict[int, float]], factors: dict[str, float], weights: dict[str, float]) -> dict[int, float]:
    """Gewichtetes Mittel der kalibrierten Quellen je Stunde; fehlt eine Quelle in einer Stunde, zählen die übrigen."""
    out = {}
    for b in sorted({b for v in sources.values() for b in v}):
        num = den = 0.0
        for sid, raw in sources.items():
            v = raw.get(b)
            if v is None:
                continue
            w = weights.get(sid, 1.0)
            num += w * factors.get(sid, 1.0) * v
            den += w
        if den:
            out[b] = num / den
    return out


def parse_fsolar(data: dict, tz_default: str) -> dict[int, float]:
    """Forecast.Solar-Antwort → Wh je Stunde (Stundenbeginn, UTC-Sekunden). watt_hours_period = Energie des
    Abschnitts, der zum Zeitstempel (Ortszeit des Standorts) endet."""
    res = (data or {}).get("result") or {}
    periods = res.get("watt_hours_period") or {}
    zone = ((data.get("message") or {}).get("info") or {}).get("timezone") or tz_default
    try:
        tz = ZoneInfo(zone)
    except Exception:                                  # noqa: BLE001
        tz = ZoneInfo(tz_default)
    out: dict[int, float] = {}
    for k, wh in periods.items():
        try:
            t = datetime.fromisoformat(str(k)).replace(tzinfo=tz).timestamp()
            v = float(wh)
        except (TypeError, ValueError):
            continue
        b = int(t - 1) // 3600 * 3600
        out[b] = out.get(b, 0.0) + max(0.0, v)
    return out


LOG_TABLE = ("CREATE TABLE IF NOT EXISTS forecast_log(kind TEXT NOT NULL, bucket INTEGER NOT NULL, "
             "wh REAL NOT NULL, PRIMARY KEY(kind, bucket)) WITHOUT ROWID")
WX_TABLE = ("CREATE TABLE IF NOT EXISTS forecast_wx(kind TEXT NOT NULL, bucket INTEGER NOT NULL, orient TEXT NOT NULL, "
            "gti REAL, temp REAL, PRIMARY KEY(kind, bucket, orient)) WITHOUT ROWID")
LOG_KEEP_DAYS = 400                          # Wetter und Einzelquellen
LOG_KEEP_MAIN_DAYS = 5 * 366                 # Vortags-, Kurzfrist- und Modellwerte (Vergleich mit der Messung)


def _accuracy_summary(days: list[dict], kind: str) -> dict | None:
    """Kennzahlen je Prognoseart: Tendenz (Summe), mittlere Abweichung je Tag, Anteil Tage innerhalb ±20 %."""
    rows = [d for d in days if d[f"{kind}_kwh"] is not None and d["actual_kwh"] >= 0.5]
    if not rows:
        return None
    fc, act = sum(d[f"{kind}_kwh"] for d in rows), sum(d["actual_kwh"] for d in rows)
    devs = [abs(d[f"{kind}_kwh"] - d["actual_kwh"]) / d["actual_kwh"] for d in rows]
    return {"days": len(rows), "forecast_kwh": round(fc, 1), "actual_kwh": round(act, 1),
            "bias_pct": round((fc - act) / act * 100, 1) if act else None,
            "mean_abs_pct": round(sum(devs) / len(devs) * 100, 1),
            "within20_pct": round(sum(1 for x in devs if x <= 0.2) / len(devs) * 100)}


def _accuracy_hint(summary: dict) -> str | None:
    """Einschätzung in Worten, sobald genug Tage vorliegen."""
    m, d = summary.get("model"), summary.get("dayahead")
    if m and m["days"] >= 5 and m["bias_pct"] is not None and abs(m["bias_pct"]) > 15:
        return (f"Auch mit dem eingetretenen Wetter liegt die Rechnung im Mittel {abs(m['bias_pct']):.0f} % "
                f"{'über' if m['bias_pct'] > 0 else 'unter'} der Messung – das deutet auf die Anlagenbeschreibung "
                "hin (kWp, Ausrichtung, Wirkungsgrad), auf nicht eingebundene Wechselrichter oder auf Abregelung.")
    if d and d["days"] >= 7:
        quality = "gut" if d["within20_pct"] >= 70 else "mittel" if d["within20_pct"] >= 45 else "unsicher"
        return (f"Vortagsprognose: {d['within20_pct']} % der Tage innerhalb ±20 %, im Mittel "
                f"{d['mean_abs_pct']:.0f} % Abweichung – Verlässlichkeit {quality}.")
    return None


class ForecastError(Exception):
    pass


# ---------------------------------------------------------------------------- Berechnung
REF_MODULE_EFF = 0.20        # typisches Modul, für das die Erwärmung laut NOCT gilt


def plane_kwp(plane: dict, day: str | None = None) -> float:
    """Nennleistung einer Fläche an einem Tag, mit Alterung (falls Inbetriebnahme und Verlust je Jahr eingetragen sind)."""
    kwp = float(plane["kwp"])
    since, loss = plane.get("module_since"), plane.get("aging_pct")
    if day and since and loss:
        years = max(0.0, (_date.fromisoformat(day) - _date.fromisoformat(since)).days / 365.25)
        kwp *= max(0.5, 1.0 - loss / 100.0 * years)
    return kwp


def plane_power(gti: float | None, temp: float | None, kwp: float, efficiency: float,
                module: dict | None = None) -> float:
    """Erwartete DC-/AC-Leistung einer Fläche in W aus Einstrahlung (W/m²) und Lufttemperatur.

    module: Datenblattwerte (temp_coeff_pct, noct_c, module_eff_pct), fehlende = typische Werte. Der Modulwirkungsgrad
    steckt bereits in den kWp; hier zählt nur, dass effizientere Module weniger Wärme abbekommen."""
    if not gti or gti <= 0 or kwp <= 0:
        return 0.0
    m = module or {}
    tc = m.get("temp_coeff_pct")
    noct = m.get("noct_c") if m.get("noct_c") is not None else 45.0
    rise = noct - 20.0
    if m.get("module_eff_pct"):
        rise *= (1 - m["module_eff_pct"] / 100 / 0.9) / (1 - REF_MODULE_EFF / 0.9)
    t_cell = (temp if temp is not None else 15.0) + gti / 800.0 * rise
    factor = max(0.5, 1.0 + (TEMP_COEFF if tc is None else tc / 100.0) * (t_cell - 25.0))
    return gti * kwp * efficiency * factor


def orient_key(tilt: float, azimuth: float) -> str:
    return f"{round(float(tilt), 1):g}/{round(float(azimuth), 1):g}"


def series_to_wx(series: dict) -> dict[int, tuple]:
    """Open-Meteo-Stundenreihe -> {Stundenbeginn: (GTI, Temperatur)}.

    Open-Meteo liefert Strahlungswerte als Mittel der vorangegangenen Stunde: der Wert zum Zeitpunkt T gilt
    für T-1h … T. Schlüssel ist der Stundenbeginn (wie in der Energietabelle).
    """
    return {int(t) - 3600: (g, tmp) for t, g, tmp in zip(series["time"], series["gti"], series["temp"])}


def _plane_valid(plane: dict, day: str | None) -> bool:
    if day is None:
        return True
    vf, vt = plane.get("valid_from"), plane.get("valid_to")
    return (not vf or day >= vf) and (not vt or day <= vt)


def bucket_power(planes: list[dict], wx: dict[str, dict[int, tuple]], bucket: int, efficiency: float,
                 ac_limit_w: float | None, tz: ZoneInfo | None = None) -> float | None:
    """PV-Leistung einer Stunde aus den Flächen, die an diesem Tag gültig sind. None = Wetterdaten fehlen."""
    day = datetime.fromtimestamp(bucket, tz).date().isoformat() if tz else None
    total, missing = 0.0, False
    for plane in planes:
        if not _plane_valid(plane, day):
            continue
        key = plane.get("_wx") or orient_key(plane["tilt"], plane["azimuth"])
        w = wx.get(key, {}).get(bucket)
        if w is None or w[0] is None:            # z. B. ICON-D2 rechnet nur 2 Tage voraus
            missing = True
            continue
        total += plane_power(w[0], w[1], plane_kwp(plane, day), efficiency, plane)
    if missing and total == 0.0:
        return None
    return min(total, ac_limit_w) if ac_limit_w else total


def combine(planes: list[dict], series: list[dict], efficiency: float, ac_limit_w: float | None,
            tz: ZoneInfo | None = None) -> dict[int, float]:
    """Summe aller Flächen je Stunde. series[i] = {"time": [...], "gti": [...], "temp": [...]} (Open-Meteo),
    passend zu planes[i]. Mit tz zählen nur Flächen, die am jeweiligen Tag gültig sind."""
    wx = {f"#{i}": series_to_wx(srs) for i, srs in enumerate(series)}
    planes = [{**p, "_wx": f"#{i}"} for i, p in enumerate(planes[:len(series)])]
    buckets = sorted({b for v in wx.values() for b in v})
    out = {}
    for b in buckets:
        v = bucket_power(planes, wx, b, efficiency, ac_limit_w, tz)
        out[b] = v or 0.0
    return out


def calibration(forecast: dict[int, float], measured: dict[int, float], kwp: float,
                now: float | None = None) -> tuple[float, int]:
    """Kalibrierfaktor aus gemessener PV-Energie (Wh je Stunde) und Rohprognose. Liefert (Faktor, Stunden)."""
    now = now or time.time()
    limit = max(50.0, kwp * 150.0)       # nur aussagekräftige Stunden (≥ 15 % der Nennleistung)
    ratios = sorted(measured[b] / forecast[b] for b in forecast
                    if b in measured and b + 3600 <= now and forecast[b] >= limit and measured[b] > 0)
    if len(ratios) < 12:
        return 1.0, len(ratios)
    q = ratios[min(len(ratios) - 1, int(len(ratios) * CALIB_QUANTILE))]
    return round(min(1.5, max(0.5, q)), 3), len(ratios)


def consumption_profile(rows: list[dict], tz: ZoneInfo, base_w: float) -> dict[tuple[bool, int], float]:
    """Durchschnittlicher Verbrauch (W) je (Wochenende, Stunde). rows = energy-Zeilen site:home."""
    acc: dict[tuple[bool, int], list[float]] = {}
    for r in rows:
        dt = datetime.fromtimestamp(r["bucket"], tz)
        acc.setdefault((dt.weekday() >= 5, dt.hour), []).append(r["wh"])
    prof = {}
    for we in (False, True):
        for h in range(24):
            vals = acc.get((we, h)) or acc.get((not we, h))
            prof[(we, h)] = sum(vals) / len(vals) if vals else base_w
    return prof


def plan_battery(hours: list[tuple[int, float, float]], now: float, tz: ZoneInfo, safety: float) -> dict:
    """Energiebilanz für die Speicherstrategie.

    hours: (Stundenbeginn, PV-Prognose Wh, Verbrauch Wh), sortiert.
    Liefert in Wh:
      remaining_surplus – PV-Überschuss (über dem Verbrauch) bis Tagesende, ab jetzt
      bridge_need       – Bedarf, den der Speicher bis zum nächsten PV-Überschuss decken muss
      next_surplus      – Überschuss des nächsten Überschussblocks (Tag), der den Speicher wieder füllt
    Prognosen werden mit dem Sicherheitsfaktor (< 1 = vorsichtig) multipliziert.
    """
    today = datetime.fromtimestamp(now, tz).date()
    remaining = bridge = nxt = 0.0
    surplus_day = None
    for b, pv, load in hours:
        if b + 3600 <= now:
            continue
        frac = 1.0 if b >= now else (b + 3600 - now) / 3600.0      # angebrochene Stunde anteilig
        if b >= now + 36 * 3600:
            break
        net = (pv * safety - load) * frac
        day = datetime.fromtimestamp(b, tz).date()
        if day == today and net > 0:
            remaining += net
        if surplus_day is None:
            if net > 0 and pv * safety > load * 1.1:
                surplus_day = day
                nxt += net
            else:
                bridge += max(0.0, -net)
        elif day == surplus_day:
            nxt += max(0.0, net)
    return {"remaining_surplus": round(remaining), "bridge_need": round(bridge), "next_surplus": round(nxt)}


# ---------------------------------------------------------------------------- Dienst
class ForecastService:
    def __init__(self, db, get_cfg, get_tz):
        self.db = db
        self.get_cfg = get_cfg            # -> ForecastConfig
        self.get_tz = get_tz
        self.client_factory = lambda: CappedClient(timeout=20, follow_redirects=True,
                                                        headers={"User-Agent": USER_AGENT})
        self.raw: dict[int, float] = {}   # Rohprognose W je Stundenbeginn (bei mehreren Quellen: kombiniert)
        self.factor = 1.0
        self.sources: dict[str, dict] = {}   # Quelle → {"raw": {Stunde: W}, "error", "fetched", "factor", ...}
        self.recalc_factor = 1.0
        self.calib_hours = 0
        self.profile: dict[tuple[bool, int], float] = {}
        self.fetched: float | None = None
        self.error: str | None = None
        self._wake = asyncio.Event()
        self._last_geocode = 0.0
        self._load_cache()

    # -------------------------------------------------------------- Cache
    def _load_cache(self) -> None:
        try:
            c = json.loads(self.db.get_meta("forecast.cache") or "{}")
        except ValueError:
            return
        if not isinstance(c, dict) or not c:
            return
        self.raw = {int(k): float(v) for k, v in c.get("raw", {}).items()}
        self.factor = c.get("factor", 1.0)
        self.calib_hours = c.get("calib_hours", 0)
        self.fetched = c.get("fetched")
        self.error = c.get("error")
        self.profile = {(bool(int(k[0])), int(k[2:])): v for k, v in c.get("profile", {}).items()}
        self.recalc_factor = c.get("recalc_factor", self.factor)
        for sid, v in (c.get("sources") or {}).items():
            self.sources[sid] = {**v, "raw": {int(k): float(x) for k, x in (v.get("raw") or {}).items()},
                                 "band": {int(k): x for k, x in (v.get("band") or {}).items()}}

    def _save_cache(self) -> None:
        self.db.set_meta("forecast.cache", json.dumps({
            "raw": {str(k): round(v, 1) for k, v in self.raw.items()}, "factor": self.factor,
            "calib_hours": self.calib_hours, "fetched": self.fetched, "error": self.error,
            "profile": {f"{int(we)}:{h}": round(v, 1) for (we, h), v in self.profile.items()},
            "recalc_factor": self.recalc_factor,
            "sources": {sid: {**v, "raw": {str(k): round(x, 1) for k, x in v["raw"].items()},
                              "band": {str(k): x for k, x in (v.get("band") or {}).items()}}
                        for sid, v in self.sources.items()}}))

    @property
    def active(self) -> bool:
        cfg = self.get_cfg()
        return bool(cfg.enabled and self.raw)

    # -------------------------------------------------------------- Netzwerk
    async def geocode(self, address: str) -> list[dict]:
        address = (address or "").strip()
        if len(address) < 3:
            raise ForecastError("Bitte eine Adresse eingeben")
        wait = 1.1 - (time.monotonic() - self._last_geocode)    # Nutzungsbedingungen: max. 1 Anfrage/s
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_geocode = time.monotonic()
        try:
            async with self.client_factory() as c:
                r = await c.get(GEOCODE_URL, params={"q": address, "format": "jsonv2", "limit": 5,
                                                     "accept-language": "de"})
        except httpx.HTTPError as e:
            raise ForecastError(f"Adresssuche nicht erreichbar ({type(e).__name__})") from e
        if r.status_code != 200:
            raise ForecastError(f"Adresssuche: HTTP {r.status_code}")
        out = []
        for it in r.json():
            try:
                out.append({"name": it.get("display_name", ""), "lat": round(float(it["lat"]), 5),
                            "lon": round(float(it["lon"]), 5)})
            except (KeyError, TypeError, ValueError):
                continue
        if not out:
            raise ForecastError("Adresse nicht gefunden")
        return out

    async def _weather(self, client, lat: float, lon: float, tilt: float, azimuth: float,
                       start: str | None = None, end: str | None = None, url: str = FORECAST_URL,
                       model: str = "best_match") -> dict:
        params = {"latitude": lat, "longitude": lon, "hourly": "global_tilted_irradiance,temperature_2m",
                  "tilt": tilt, "azimuth": azimuth, "timeformat": "unixtime", "timezone": "GMT"}
        if model and model != "best_match":
            params["models"] = model
        if start:
            params.update({"start_date": start, "end_date": end or start})
        else:
            params.update({"past_days": PAST_DAYS, "forecast_days": FORECAST_DAYS})
        try:
            r = await client.get(url, params=params)
        except httpx.HTTPError as e:
            raise ForecastError(f"Wetterdienst nicht erreichbar ({type(e).__name__})") from e
        if r.status_code != 200:
            try:
                reason = r.json().get("reason", "")
            except ValueError:
                reason = ""
            raise ForecastError(f"Wetterdienst: HTTP {r.status_code} {reason}".strip())
        h = r.json().get("hourly") or {}
        # mit Modellwahl heißen die Reihen je nach Version „…_<modell>“
        gti = h.get("global_tilted_irradiance") or h.get(f"global_tilted_irradiance_{model}")
        temp = h.get("temperature_2m") or h.get(f"temperature_2m_{model}")
        if "time" not in h or gti is None:
            raise ForecastError("Wetterdienst: unerwartete Antwort")
        return {"time": h["time"], "gti": gti, "temp": temp or [None] * len(h["time"])}

    async def _geosphere(self, client, cfg, planes: list[dict], tz, ac) -> tuple[dict[int, float], dict[int, list]]:
        """GeoSphere Austria: deterministischer Lauf (nwp-v2) für die Prognose, Ensemble (Perzentile 10/50/90) für das
        Unsicherheitsband. Globalstrahlung → Modulebene je Fläche (ems.solar), Leistung wie bei Open-Meteo."""
        from .solar import hour_geometry, tilted
        lat, lon = cfg.latitude, cfg.longitude
        a, b, c, d = GEOSPHERE_BBOX
        if not (a <= lat <= c and b <= lon <= d):
            raise ForecastError("GeoSphere Austria: Standort außerhalb des Modellgebiets (Alpenraum)")

        async def get(ds, params):
            try:
                r = await client.get(f"{GEOSPHERE_URL}/{ds}", params=[("lat_lon", f"{lat:.4f},{lon:.4f}"),
                                     ("output_format", "geojson"), *[("parameters", p) for p in params]])
            except httpx.HTTPError as e:
                raise ForecastError(f"GeoSphere nicht erreichbar ({type(e).__name__})") from e
            if r.status_code != 200:
                raise ForecastError(f"GeoSphere: HTTP {r.status_code}")
            try:
                return parse_geosphere(r.json(), params)
            except ValueError:
                raise ForecastError("GeoSphere: unerwartete Antwort") from None
        eff = cfg.efficiency_pct / 100.0
        geoms: dict[int, list] = {}

        def power(ghi_series, temp_series):
            out = {}
            for bk, ghi in ghi_series.items():
                if ghi is None:
                    continue
                geom = geoms.setdefault(bk, hour_geometry(bk, lat, lon))
                day = datetime.fromtimestamp(bk, tz).date().isoformat()
                temp = temp_series.get(bk)
                tot = sum(plane_power(tilted(ghi, bk, lat, lon, p["tilt"], p["azimuth"], geom), temp, plane_kwp(p, day), eff, p)
                          for p in planes if _plane_valid(p, day))
                out[bk] = min(tot, ac) if ac else tot
            return out
        det = await get("nwp-v2-1h-1km", ["ssrd", "2t"])
        raw = power(det["ssrd"], det["2t"])
        band: dict[int, list] = {}
        try:
            ens = await get("ensemble-v2-1h-1km", ["ssrd_p10", "ssrd_p50", "ssrd_p90", "2t_p50"])
            lo, mid, hi = (power(ens[k], ens["2t_p50"]) for k in ("ssrd_p10", "ssrd_p50", "ssrd_p90"))
            for bk, m in mid.items():
                if m > 1:
                    band[bk] = [round(lo.get(bk, m) / m, 3), round(hi.get(bk, m) / m, 3)]
        except ForecastError as e:                     # Band ist Zusatz – Prognose gilt auch ohne
            log.info("GeoSphere-Ensemble: %s", e)
        return raw, band

    async def _fsolar(self, client, cfg, planes: list[dict], tz_name: str) -> dict[int, float]:
        """Forecast.Solar (öffentlich, ohne Schlüssel): je Ausrichtung eine Abfrage mit der Summe der kWp."""
        day = datetime.now(ZoneInfo(tz_name)).date().isoformat()
        groups: dict[tuple, float] = {}
        for p in planes:
            if _plane_valid(p, day):
                k = (round(float(p["tilt"])), round(float(p["azimuth"])))
                groups[k] = groups.get(k, 0.0) + plane_kwp(p, day)
        out: dict[int, float] = {}
        for (tilt, az), kwp in groups.items():
            url = f"{FSOLAR_URL}/{cfg.latitude:.4f}/{cfg.longitude:.4f}/{tilt}/{az}/{kwp:.3f}"
            try:
                r = await client.get(url, headers={"Accept": "application/json"})
            except httpx.HTTPError as e:
                raise ForecastError(f"Forecast.Solar nicht erreichbar ({type(e).__name__})") from e
            if r.status_code == 429:
                raise ForecastError("Forecast.Solar: Abruflimit des kostenlosen Zugangs erreicht – nächster Versuch später")
            if r.status_code != 200:
                raise ForecastError(f"Forecast.Solar: HTTP {r.status_code}")
            try:
                part = parse_fsolar(r.json(), tz_name)
            except ValueError:
                raise ForecastError("Forecast.Solar: unerwartete Antwort") from None
            for b, wh in part.items():
                out[b] = out.get(b, 0.0) + wh
        if not out:
            raise ForecastError("Forecast.Solar: keine Werte")
        return out

    async def refresh(self) -> dict:
        cfg = self.get_cfg()
        if cfg.latitude is None or cfg.longitude is None:
            raise ForecastError("Standort fehlt (Adresse suchen oder Koordinaten eingeben)")
        tz = ZoneInfo(self.get_tz())
        today = datetime.now(tz).date()
        first = (today - timedelta(days=PAST_DAYS + 1)).isoformat()
        last = (today + timedelta(days=FORECAST_DAYS)).isoformat()
        planes = [p.model_dump() for p in cfg.planes if p.kwp > 0
                  and (not p.valid_to or p.valid_to >= first) and (not p.valid_from or p.valid_from <= last)]
        if not planes:
            raise ForecastError("Keine PV-Fläche mit Leistung (kWp) angelegt, die aktuell gültig ist")
        ac = cfg.ac_limit_kw * 1000 if cfg.ac_limit_kw else None
        ids = source_ids(cfg)
        primary = next((i for i in ids if i.startswith("om:")), None)
        now = time.time()
        keep_from = int(now) - (PAST_DAYS + 2) * 86400
        errors = []
        async with self.client_factory() as c:
            for sid in ids:
                src = self.sources.get(sid) or {"raw": {}}
                try:
                    if sid == "fsolar":
                        if src.get("raw") and src.get("fetched") and now - src["fetched"] < FSOLAR_MIN_S:
                            continue                       # Abruflimit schonen, letzte Werte gelten weiter
                        new = await self._fsolar(c, cfg, planes, self.get_tz())
                        if ac:
                            new = {b: min(v, ac) for b, v in new.items()}
                    elif sid == "geosphere":
                        new, band = await self._geosphere(c, cfg, planes, tz, ac)
                        src = {**src, "band": {b: v for b, v in {**(src.get("band") or {}), **band}.items()
                                               if b >= int(now) - 86400}}
                    else:
                        wx: dict[str, dict[int, tuple]] = {}
                        for p in planes:                  # je Ausrichtung nur eine Abfrage
                            key = orient_key(p["tilt"], p["azimuth"])
                            if key not in wx:
                                wx[key] = series_to_wx(await self._weather(c, cfg.latitude, cfg.longitude,
                                                                           p["tilt"], p["azimuth"], model=sid[3:]))
                        if sid == primary:
                            self.wx = wx
                        new = {}
                        for b in sorted({b for v in wx.values() for b in v}):
                            v = bucket_power(planes, wx, b, cfg.efficiency_pct / 100.0, ac, tz)
                            if v is not None:
                                new[b] = v
                    raw = {b: v for b, v in src.get("raw", {}).items() if b >= keep_from}
                    raw.update(new)                       # ältere Stunden (z. B. Forecast.Solar: nur heute/morgen) bleiben
                    self.sources[sid] = {**src, "raw": raw, "error": None, "fetched": now}
                except ForecastError as e:
                    errors.append(f"{SOURCE_NAMES.get(sid, sid)}: {e}" if len(ids) > 1 else str(e))
                    self.sources[sid] = {**src, "raw": src.get("raw", {}), "error": str(e)}
        for sid in list(self.sources):
            if sid not in ids:
                del self.sources[sid]
        if not any(self.sources[s]["raw"] for s in ids):
            self.error = "; ".join(errors) or "Keine Prognosequelle lieferte Werte"
            self._save_cache()
            raise ForecastError(self.error)
        self.fetched = now
        self.error = "; ".join(errors) or None
        await self.db.run(self._update_history)
        await self.db.run(self.log_forecast)
        self._save_cache()
        log.info("PV-Prognose aktualisiert: heute %.1f kWh, morgen %.1f kWh (Faktor %.2f)",
                 self.day_kwh(0), self.day_kwh(1), self.factor)
        return self.status()

    def _update_history(self) -> None:
        """Kalibrierung und Verbrauchsprofil aus der Energietabelle (läuft im Thread)."""
        cfg = self.get_cfg()
        tz = ZoneInfo(self.get_tz())
        since = int(time.time()) - CALIB_DAYS * 86400
        pv = {r["bucket"]: r["wh"] for r in self.db.query(
            "SELECT bucket, wh FROM energy WHERE key = 'site:pv' AND bucket >= ?", (since,))}
        day = datetime.now(tz).date().isoformat()
        kwp = sum(p.kwp for p in cfg.planes if p.valid_on(day))
        now = time.time()
        self._ensure_log()
        logged: dict[str, dict[int, float]] = {}
        for r in self.db.query("SELECT kind, bucket, wh FROM forecast_log WHERE kind LIKE 'src:%' AND bucket >= ?",
                               (since,)):
            logged.setdefault(r["kind"][4:], {})[r["bucket"]] = r["wh"]
        ids = [sid for sid in source_ids(cfg) if self.sources.get(sid, {}).get("raw")]
        factors, weights, errs = {}, {}, {}
        for sid in ids:
            src = self.sources[sid]
            hist = {b: v for b, v in src["raw"].items() if b + 3600 <= now}
            hist.update(logged.get(sid, {}))          # festgehaltene Prognose hat Vorrang vor nachträglichen Werten
            f, n = calibration(hist, pv, kwp, now) if cfg.calibrate else (1.0, 0)
            err, eh = source_error(logged.get(sid, {}), pv, f, kwp, now)
            factors[sid], errs[sid] = f, err
            src.update(factor=f, calib_hours=n, err_pct=err, err_hours=eh)
        known = [e for e in errs.values() if e is not None]
        for sid in ids:                               # ohne eigene Kennzahl: mittleres Gewicht der übrigen
            e = errs[sid] if errs[sid] is not None else (sum(known) / len(known) if known else 10.0)
            weights[sid] = 1.0 / max(MIN_ERR_PCT, e) ** 2
        tot = sum(weights.values()) or 1.0
        for sid in ids:
            self.sources[sid]["weight"] = round(weights[sid] / tot, 3)
        if len(ids) == 1:                             # eine Quelle: Rohwerte und Faktor wie bisher
            self.raw = dict(self.sources[ids[0]]["raw"])
            self.factor, self.calib_hours = factors[ids[0]], self.sources[ids[0]]["calib_hours"]
        elif ids:
            self.raw = blend({sid: self.sources[sid]["raw"] for sid in ids}, factors, weights)
            self.factor = 1.0                         # bereits je Quelle kalibriert
            self.calib_hours = max(self.sources[sid]["calib_hours"] for sid in ids)
        primary = next((sid for sid in ids if sid.startswith("om:")), None)
        self.recalc_factor = factors.get(primary, self.factor) if primary else self.factor
        rows = self.db.query("SELECT bucket, wh FROM energy WHERE key = 'site:home' AND bucket >= ? "
                             "AND bucket < ?", (since, int(time.time()) // 3600 * 3600))
        self.profile = consumption_profile(rows, tz, cfg.base_load_w)

    # -------------------------------------------------------------- Prognose-Protokoll (Plausibilität)
    def _ensure_log(self) -> None:
        if not getattr(self, "_log_ready", False):
            self.db.execute(LOG_TABLE)
            self.db.execute(WX_TABLE)
            self._log_ready = True

    def log_forecast(self, now: float | None = None) -> None:
        """Prognose je Stunde festhalten, um sie später mit der gemessenen Erzeugung zu vergleichen.

        dayahead – letzter Stand vom Vortag (Grundlage der Tagesplanung)
        latest   – letzter Stand vor Beginn der Stunde (Kurzfristprognose)
        model    – Modell mit dem eingetretenen Wetter (zeigt Fehler in kWp/Ausrichtung/fehlenden Geräten)
        """
        if not self.raw:
            return
        self._ensure_log()
        now = now or time.time()
        tz = ZoneInfo(self.get_tz())
        today = datetime.fromtimestamp(now, tz).date()
        hour0 = int(now) // 3600 * 3600
        # Nach einer Änderung der Anlagenbeschreibung bleiben ältere Modellwerte unverändert
        # (rückwirkend nur über recalculate, wenn ausdrücklich gewünscht)
        since = self._config_since(now)
        rows = []
        for b in self.raw:
            w = round(self.power_at(b), 1)
            if b >= hour0:
                rows.append(("latest", b, w))
            if datetime.fromtimestamp(b, tz).date() > today:
                rows.append(("dayahead", b, w))
            if b + 3600 <= now and b >= since:
                rows.append(("model", b, w))
        self.db.executemany("INSERT INTO forecast_log(kind,bucket,wh) VALUES(?,?,?) "
                            "ON CONFLICT(kind,bucket) DO UPDATE SET wh = excluded.wh", rows)
        # je Quelle die unkalibrierte Prognose vor Beginn der Stunde (Grundlage der Gewichtung)
        src_rows = [(f"src:{sid}", b, round(v, 1)) for sid, src in self.sources.items()
                    for b, v in src.get("raw", {}).items() if b >= hour0]
        if src_rows:
            self.db.executemany("INSERT INTO forecast_log(kind,bucket,wh) VALUES(?,?,?) "
                                "ON CONFLICT(kind,bucket) DO UPDATE SET wh = excluded.wh", src_rows)
        # Wetter je Ausrichtung dazu, damit die Werte bei geänderter Anlagenbeschreibung nachgerechnet werden können
        wx_rows = [(kind, b, key, w[0], w[1]) for kind, b, _ in rows
                   for key, series in (getattr(self, "wx", None) or {}).items()
                   if (w := series.get(b)) is not None]
        if wx_rows:
            self.db.executemany("INSERT INTO forecast_wx(kind,bucket,orient,gti,temp) VALUES(?,?,?,?,?) "
                                "ON CONFLICT(kind,bucket,orient) DO UPDATE SET gti = excluded.gti, "
                                "temp = excluded.temp", wx_rows)
        self.db.execute("DELETE FROM forecast_log WHERE bucket < ? AND (kind LIKE 'src:%' OR bucket < ?)",
                        (hour0 - LOG_KEEP_DAYS * 86400, hour0 - LOG_KEEP_MAIN_DAYS * 86400))
        self.db.execute("DELETE FROM forecast_wx WHERE bucket < ?", (hour0 - LOG_KEEP_DAYS * 86400,))

    def _period(self, date_from: str, date_to: str) -> tuple[int, int]:
        try:
            d0, d1 = _date.fromisoformat(date_from), _date.fromisoformat(date_to)
        except (TypeError, ValueError):
            raise ForecastError("Zeitraum im Format JJJJ-MM-TT angeben") from None
        if d1 < d0 or (d1 - d0).days > 800:
            raise ForecastError("Zeitraum ungültig (höchstens 800 Tage)")
        tz = ZoneInfo(self.get_tz())
        return (int(datetime.combine(d0, datetime.min.time(), tz).timestamp()),
                int(datetime.combine(d1 + timedelta(days=1), datetime.min.time(), tz).timestamp()))

    def day(self, date: str) -> dict:
        """Prognose und Messung eines Tages je Stunde (Wh). actual_wh ist leer, wo nichts gemessen wurde."""
        self._ensure_log()
        start, end = self._period(date, date)
        hours = {b: {"t": b, "actual_wh": None, "dayahead_wh": None, "latest_wh": None, "model_wh": None}
                 for b in range(start, end, 3600)}
        for r in self.db.query("SELECT kind, bucket, wh FROM forecast_log WHERE bucket >= ? AND bucket < ? "
                               "AND kind IN ('dayahead','latest','model')", (start, end)):
            if r["bucket"] in hours:
                hours[r["bucket"]][f"{r['kind']}_wh"] = round(r["wh"], 1)
        for r in self.db.query("SELECT bucket, wh FROM energy WHERE key = 'site:pv' AND bucket >= ? AND bucket < ?",
                               (start, end)):
            if r["bucket"] in hours:
                hours[r["bucket"]]["actual_wh"] = round(r["wh"], 1)
        rows = list(hours.values())
        total = {k: (round(sum(v) / 1000, 2) if (v := [h[f"{k}_wh"] for h in rows if h[f"{k}_wh"] is not None]) else None)
                 for k in ("actual", "dayahead", "latest", "model")}
        return {"date": date, "hours": rows, "kwh": total}

    def accuracy(self, days: int = 30, now: float | None = None, date_from: str | None = None,
                 date_to: str | None = None) -> dict:
        """Vergleich Prognose – gemessene PV-Erzeugung je Tag (nur abgeschlossene Tage), für die letzten Tage oder
        den Zeitraum date_from … date_to."""
        self._ensure_log()
        now = now or time.time()
        tz = ZoneInfo(self.get_tz())
        today = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
        start = int((today - timedelta(days=days)).timestamp())
        end = int(today.timestamp())
        if date_from or date_to:
            start, stop = self._period(date_from, date_to)
            end = min(end, stop)
        per: dict[str, dict] = {}

        def add(day_key, k, wh):
            per.setdefault(day_key, {"actual": 0.0, "dayahead": None, "latest": None, "model": None})
            per[day_key][k] = (per[day_key][k] or 0.0) + wh

        logged = self.db.query("SELECT kind, bucket, wh FROM forecast_log WHERE bucket >= ? AND bucket < ?", (start, end))
        if not logged:
            return {"days": [], "summary": {}, "hint": None, "sources": {}}
        src_days: dict[str, dict[str, float]] = {}
        for r in logged:
            d = datetime.fromtimestamp(r["bucket"], tz).date().isoformat()
            if r["kind"].startswith("src:"):
                per.setdefault(d, {"actual": 0.0, "dayahead": None, "latest": None, "model": None})
                sid = r["kind"][4:]
                f = (self.sources.get(sid) or {}).get("factor", 1.0)
                src_days.setdefault(sid, {})[d] = src_days.get(sid, {}).get(d, 0.0) + r["wh"] * f
            else:
                add(d, r["kind"], r["wh"])
        for r in self.db.query("SELECT bucket, wh FROM energy WHERE key = 'site:pv' AND bucket >= ? AND bucket < ?",
                               (start, end)):
            d = datetime.fromtimestamp(r["bucket"], tz).date().isoformat()
            if d in per:
                per[d]["actual"] += r["wh"]
        out = []
        for d in sorted(per):
            v = per[d]
            row = {"date": d, "actual_kwh": round(v["actual"] / 1000, 2)}
            for k in ("dayahead", "latest", "model"):
                row[f"{k}_kwh"] = None if v[k] is None else round(v[k] / 1000, 2)
                row[f"{k}_dev_pct"] = (round((v[k] - v["actual"]) / v["actual"] * 100, 1)
                                       if v[k] is not None and v["actual"] >= 500 else None)
            out.append(row)
        summary = {k: _accuracy_summary(out, k) for k in ("dayahead", "latest", "model")}
        sources = {}
        for sid, days in src_days.items():
            rows = [{"src_kwh": days[r["date"]] / 1000, "actual_kwh": r["actual_kwh"]} for r in out if r["date"] in days]
            sm = _accuracy_summary(rows, "src")
            if sm:
                sources[sid] = {**sm, "name": SOURCE_NAMES.get(sid, sid)}
        return {"days": out, "summary": summary, "hint": _accuracy_hint(summary), "sources": sources}

    def _config_sig(self) -> str:
        cfg = self.get_cfg()
        def plane(p):                    # nur eingetragene Modulangaben: sonst gälte jedes Update als Änderung
            return {k: v for k, v in p.model_dump().items() if k != "module_type"
                    and not (v is None and k in ("module_count", "module_wp", "module_eff_pct", "temp_coeff_pct",
                                                 "noct_c", "module_since", "aging_pct"))}
        return json.dumps([[plane(p) for p in cfg.planes], cfg.efficiency_pct, cfg.ac_limit_kw],
                          sort_keys=True)

    def _config_since(self, now: float) -> int:
        """Stundenbeginn, ab dem die aktuelle Anlagenbeschreibung gilt (0 = schon immer)."""
        sig = self._config_sig()
        try:
            stored = json.loads(self.db.get_meta("forecast.config") or "{}")
        except ValueError:
            stored = {}
        if stored.get("sig") == sig:
            return int(stored.get("since", 0))
        since = int(now) // 3600 * 3600 if stored.get("sig") else 0
        self.db.set_meta("forecast.config", json.dumps({"sig": sig, "since": since}))
        return since

    def log_range(self) -> dict:
        """Zeitraum des Prognose-Protokolls (für die Abfrage beim Speichern)."""
        self._ensure_log()
        r = self.db.query("SELECT MIN(bucket) AS a, MAX(bucket) AS b, COUNT(*) AS n FROM forecast_log")[0]
        if not r["n"]:
            return {"from": None, "to": None, "rows": 0}
        tz = ZoneInfo(self.get_tz())
        return {"from": datetime.fromtimestamp(r["a"], tz).date().isoformat(),
                "to": datetime.fromtimestamp(r["b"], tz).date().isoformat(), "rows": r["n"]}

    async def recalculate(self, date_from: str, date_to: str, now: float | None = None) -> dict:
        """Protokollierte Prognosen eines Zeitraums mit der aktuellen Anlagenbeschreibung neu berechnen.

        Verwendet das damals protokollierte Wetter je Ausrichtung; fehlt es (z. B. neue Ausrichtung oder ältere
        Einträge), werden archivierte Wetterprognosen von Open-Meteo nachgeladen. Je Stunde zählen die Flächen,
        die an diesem Tag gültig waren. Kalibrierfaktor = aktueller Faktor (vorher neu ermittelt).
        """
        try:
            d0, d1 = _date.fromisoformat(date_from), _date.fromisoformat(date_to)
        except (TypeError, ValueError):
            raise ForecastError("Zeitraum im Format JJJJ-MM-TT angeben") from None
        if d1 < d0:
            raise ForecastError("„bis“ liegt vor „von“")
        cfg = self.get_cfg()
        if cfg.latitude is None or cfg.longitude is None:
            raise ForecastError("Standort fehlt")
        tz = ZoneInfo(self.get_tz())
        now = now or time.time()
        start = int(datetime.combine(d0, datetime.min.time(), tz).timestamp())
        end = min(int(datetime.combine(d1 + timedelta(days=1), datetime.min.time(), tz).timestamp()),
                  int(now) // 3600 * 3600)
        if cfg.enabled and cfg.planes:
            try:
                await self.refresh()                # Kalibrierung mit der neuen Beschreibung
            except ForecastError as e:
                log.warning("PV-Prognose vor Neuberechnung: %s", e)
        planes = [p.model_dump() for p in cfg.planes if p.kwp > 0]
        eff = cfg.efficiency_pct / 100.0
        ac = cfg.ac_limit_kw * 1000 if cfg.ac_limit_kw else None
        factor = self.recalc_factor if cfg.calibrate else 1.0

        def load():
            self._ensure_log()
            rows = self.db.query("SELECT kind, bucket FROM forecast_log WHERE bucket >= ? AND bucket < ?", (start, end))
            wx: dict[tuple[str, int], dict[str, tuple]] = {}
            for r in self.db.query("SELECT kind, bucket, orient, gti, temp FROM forecast_wx "
                                   "WHERE bucket >= ? AND bucket < ?", (start, end)):
                wx.setdefault((r["kind"], r["bucket"]), {})[r["orient"]] = (r["gti"], r["temp"])
            return rows, wx
        rows, wx = await self.db.run(load)
        if not rows:
            return {"rows": 0, "skipped": 0, "fetched": 0, "failed": 0, "from": date_from, "to": date_to}

        # fehlendes Wetter je Ausrichtung ermitteln und nachladen
        def needed(r) -> set[str]:
            day = datetime.fromtimestamp(r["bucket"], tz).date().isoformat()
            have = wx.get((r["kind"], r["bucket"]), {})
            return {orient_key(p["tilt"], p["azimuth"]) for p in planes if _plane_valid(p, day)} - set(have)
        missing: dict[str, set[int]] = {}
        for r in rows:
            for key in needed(r):
                missing.setdefault(key, set()).add(r["bucket"])
        archive: dict[str, dict[int, tuple]] = {}
        fetched = failed = 0
        if missing:
            async with self.client_factory() as c:
                for key, buckets in missing.items():
                    tilt, az = (float(x) for x in key.split("/"))
                    lo = datetime.fromtimestamp(min(buckets), timezone_utc()).date()
                    hi = datetime.fromtimestamp(max(buckets) + 3600, timezone_utc()).date()
                    cur = lo
                    while cur <= hi:                # Abschnitte zu 90 Tagen
                        stop = min(hi, cur + timedelta(days=89))
                        data = None
                        for url in (HISTORY_URL, FORECAST_URL):
                            try:
                                data = await self._weather(c, cfg.latitude, cfg.longitude, tilt, az,
                                                           cur.isoformat(), stop.isoformat(), url)
                                break
                            except ForecastError as e:
                                log.info("Wetterarchiv %s %s–%s: %s", key, cur, stop, e)
                        if data:
                            archive.setdefault(key, {}).update(series_to_wx(data))
                            fetched += 1
                        else:
                            failed += 1
                        cur = stop + timedelta(days=1)
        out, skipped = [], 0
        for r in rows:
            have = dict(wx.get((r["kind"], r["bucket"]), {}))
            for key, series in archive.items():
                if key not in have and r["bucket"] in series:
                    have[key] = series[r["bucket"]]
            v = bucket_power(planes, {k: {r["bucket"]: w} for k, w in have.items()}, r["bucket"], eff, ac, tz)
            if v is None:
                skipped += 1
                continue
            out.append((round(v * factor, 1), r["kind"], r["bucket"]))

        def store():
            self.db.executemany("UPDATE forecast_log SET wh = ? WHERE kind = ? AND bucket = ?", out)
            arch = [(r["kind"], r["bucket"], key, series[r["bucket"]][0], series[r["bucket"]][1])
                    for r in rows for key, series in archive.items() if r["bucket"] in series]
            if arch:
                self.db.executemany("INSERT OR IGNORE INTO forecast_wx(kind,bucket,orient,gti,temp) "
                                    "VALUES(?,?,?,?,?)", arch)
        await self.db.run(store)
        log.info("PV-Prognose %s–%s neu berechnet: %d Stunden, %d ohne Wetterdaten", date_from, date_to,
                 len(out), skipped)
        return {"rows": len(out), "skipped": skipped, "fetched": fetched, "failed": failed,
                "from": date_from, "to": date_to}

    def wake(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        await asyncio.sleep(20)
        while True:
            cfg = self.get_cfg()
            if cfg.enabled and cfg.latitude is not None and cfg.planes:
                try:
                    await self.refresh()
                except ForecastError as e:
                    log.warning("PV-Prognose: %s", e)
                except Exception:                       # pragma: no cover
                    log.exception("PV-Prognose fehlgeschlagen")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), REFRESH_S)
            except asyncio.TimeoutError:
                pass

    # -------------------------------------------------------------- Abfragen (schnell, ohne I/O)
    def power_at(self, bucket: int) -> float:
        return self.raw.get(bucket, 0.0) * self.factor

    def band_at(self, bucket: int) -> list | None:
        """Unsicherheitsband (Faktoren für 10 % / 90 %) aus dem GeoSphere-Ensemble, sofern vorhanden."""
        return ((self.sources.get("geosphere") or {}).get("band") or {}).get(bucket)

    def load_at(self, bucket: int) -> float:
        dt = datetime.fromtimestamp(bucket, ZoneInfo(self.get_tz()))
        return self.profile.get((dt.weekday() >= 5, dt.hour), self.get_cfg().base_load_w)

    def day_kwh(self, offset: int, now: float | None = None) -> float:
        tz = ZoneInfo(self.get_tz())
        day = (datetime.fromtimestamp(now or time.time(), tz) + timedelta(days=offset)).date()
        return round(sum(self.power_at(b) for b in self.raw
                         if datetime.fromtimestamp(b, tz).date() == day) / 1000, 2)

    def hours(self, now: float | None = None, span_h: int = 48) -> list[tuple[int, float, float]]:
        now = now or time.time()
        start = int(now) // 3600 * 3600
        return [(b, self.power_at(b), self.load_at(b)) for b in range(start, start + span_h * 3600, 3600)]

    def plan(self, now: float | None = None) -> dict:
        now = now or time.time()
        cfg = self.get_cfg()
        safety = cfg.safety_pct / 100.0
        hours = self.hours(now)
        if getattr(cfg, "plan_low", False):          # unsicheres Wetter: vorsichtigeren der beiden Werte nehmen
            hours = [(b, min(pv * safety, pv * band[0]) if (band := self.band_at(b)) else pv * safety, load)
                     for b, pv, load in hours]
            safety = 1.0
        return plan_battery(hours, now, ZoneInfo(self.get_tz()), safety)

    def status(self, now: float | None = None) -> dict:
        now = now or time.time()
        cfg = self.get_cfg()
        tz = ZoneInfo(self.get_tz())
        start = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
        t0 = int(start.timestamp())
        multi = len(self.sources) > 1
        series = [{"t": b, "pv_w": round(self.power_at(b)), "load_w": round(self.load_at(b)),
                   **({"lo_w": round(self.power_at(b) * band[0]), "hi_w": round(self.power_at(b) * band[1])}
                      if (band := self.band_at(b)) else {}),
                   **({"src": {sid: (round(v * src.get("factor", 1.0)) if (v := src["raw"].get(b)) is not None else None)
                               for sid, src in self.sources.items()}} if multi else {})}
                  for b in range(t0, t0 + 48 * 3600, 3600)] if self.raw else []

        def src_day(src, off):
            day = (start + timedelta(days=off)).date()
            vals = [v for b, v in src["raw"].items() if datetime.fromtimestamp(b, tz).date() == day]
            return round(sum(vals) * src.get("factor", 1.0) / 1000, 2) if vals else None
        sources = [{"id": sid, "name": SOURCE_NAMES.get(sid, sid), "error": src.get("error"),
                    "fetched": src.get("fetched"), "factor": src.get("factor"), "weight": src.get("weight"),
                    "err_pct": src.get("err_pct"), "err_hours": src.get("err_hours", 0),
                    "today_kwh": src_day(src, 0), "tomorrow_kwh": src_day(src, 1)}
                   for sid, src in self.sources.items()]
        attribution = "Wetterdaten: Open-Meteo.com (CC BY 4.0)" if any(s.startswith("om:") for s in self.sources) \
            or not self.sources else ""
        if "geosphere" in self.sources:
            attribution = (attribution + " · " if attribution else "") + "Datenquelle: GeoSphere Austria (CC BY 4.0)"
        if "fsolar" in self.sources:
            attribution = (attribution + " · " if attribution else "") + "PV-Prognose: Forecast.Solar"
        return {
            "enabled": cfg.enabled, "fetched": self.fetched, "error": self.error,
            "factor": self.factor, "calib_hours": self.calib_hours,
            "today_kwh": self.day_kwh(0, now) if self.raw else None,
            "tomorrow_kwh": self.day_kwh(1, now) if self.raw else None,
            "remaining_kwh": round(sum(self.power_at(b) * (1.0 if b >= now else (b + 3600 - now) / 3600)
                                       for b in self.raw if b + 3600 > now
                                       and datetime.fromtimestamp(b, tz).date() == start.date()) / 1000, 2)
            if self.raw else None,
            "plan": self.plan(now) if self.raw else None,
            "series": series, "sources": sources, "multi": multi,
            "attribution": attribution,
        }


def timezone_utc():
    from datetime import timezone
    return timezone.utc


def soc_from_wh(wh: float, capacity_wh: float) -> float:
    return wh / capacity_wh * 100.0 if capacity_wh > 0 else math.inf
