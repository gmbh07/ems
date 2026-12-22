"""Strahlung auf die Modulebene aus der Globalstrahlung (waagrecht) – veröffentlichte Standardmodelle:

* Sonnenstand: NOAA-Näherung (Spencer/Meeus), je Stunde über zwölf Zeitpunkte gemittelt, weil Stundenwerte der
  Wettermodelle Mittelwerte über die Stunde sind
* Aufteilung direkt/diffus: Erbs et al. (1982) aus dem Klarheitsindex kt = G / G0
* Modulebene: Hay-Davies (diffus mit Zirkumsolaranteil) plus Bodenreflexion (Albedo)

Konvention wie in der Anlagenbeschreibung: Ausrichtung 0° = Süd, −90° = Ost, 90° = West; Neigung 0° = waagrecht.
"""
from __future__ import annotations

import math

SOLAR_CONST = 1361.0          # W/m²
ALBEDO = 0.2
SAMPLES = 12


def sun_position(ts: float, lat: float, lon: float) -> tuple[float, float]:
    """(cos Zenitwinkel, Azimut der Sonne in Grad: 0 = Süd, negativ = Ost, positiv = West) zum Zeitpunkt ts (UTC)."""
    jd = ts / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0
    l0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360
    m = math.radians(357.52911 + t * (35999.05029 - 0.0001537 * t))
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    c = (math.sin(m) * (1.914602 - t * (0.004817 + 0.000014 * t)) + math.sin(2 * m) * (0.019993 - 0.000101 * t)
         + math.sin(3 * m) * 0.000289)
    omega = math.radians(125.04 - 1934.136 * t)
    app_long = math.radians(l0 + c - 0.00569 - 0.00478 * math.sin(omega))
    eps0 = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    eps = math.radians(eps0 + 0.00256 * math.cos(omega))
    decl = math.asin(math.sin(eps) * math.sin(app_long))
    y = math.tan(eps / 2) ** 2
    l0r = math.radians(l0)
    eqtime = 4 * math.degrees(y * math.sin(2 * l0r) - 2 * e * math.sin(m) + 4 * e * y * math.sin(m) * math.cos(2 * l0r)
                              - 0.5 * y * y * math.sin(4 * l0r) - 1.25 * e * e * math.sin(2 * m))
    tst = ((ts % 86400) / 60.0 + eqtime + 4 * lon) % 1440
    ha = math.radians(tst / 4 - 180)
    phi = math.radians(lat)
    cosz = math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha)
    az = math.degrees(math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi) - math.tan(decl) * math.cos(phi)))
    return max(-1.0, min(1.0, cosz)), az


def extraterrestrial(ts: float) -> float:
    doy = (ts / 86400.0) % 365.25
    return SOLAR_CONST * (1 + 0.033 * math.cos(2 * math.pi * doy / 365.25))


def erbs(kt: float) -> float:
    """Diffusanteil kd aus dem Klarheitsindex kt."""
    if kt <= 0.22:
        return 1.0 - 0.09 * kt
    if kt <= 0.80:
        return 0.9511 - 0.1604 * kt + 4.388 * kt ** 2 - 16.638 * kt ** 3 + 12.336 * kt ** 4
    return 0.165


def hour_geometry(start: float, lat: float, lon: float) -> list[tuple[float, float]]:
    """Sonnenstand an zwölf Zeitpunkten der Stunde ab start."""
    return [sun_position(start + (i + 0.5) * 3600 / SAMPLES, lat, lon) for i in range(SAMPLES)]


def tilted(ghi: float | None, start: float, lat: float, lon: float, tilt: float, azimuth: float,
           geom: list[tuple[float, float]] | None = None) -> float | None:
    """Mittlere Einstrahlung (W/m²) auf die Modulebene in der Stunde ab start aus der mittleren Globalstrahlung."""
    if ghi is None:
        return None
    if ghi <= 0:
        return 0.0
    geom = geom or hour_geometry(start, lat, lon)
    cz = [max(0.0, c) for c, _ in geom]
    czm = sum(cz) / len(cz)
    if czm < 0.01:                              # Sonne knapp am Horizont: nur diffus (isotrop)
        return ghi * (1 + math.cos(math.radians(tilt))) / 2
    g0h = extraterrestrial(start) * czm
    kt = min(1.0, ghi / g0h) if g0h > 0 else 1.0
    dhi = ghi * erbs(kt)
    bhi = max(0.0, ghi - dhi)
    b, g = math.radians(tilt), math.radians(azimuth)
    cos_inc = [max(0.0, c * math.cos(b) + math.sqrt(max(0.0, 1 - c * c)) * math.sin(b) * math.cos(math.radians(a) - g))
               for (c, a) in geom if c > 0]
    rb = min(10.0, (sum(cos_inc) / len(cz)) / czm)
    ai = min(1.0, bhi / g0h) if g0h > 0 else 0.0      # Anisotropie-Index (Hay-Davies)
    diffuse = dhi * (ai * rb + (1 - ai) * (1 + math.cos(b)) / 2)
    ground = ghi * ALBEDO * (1 - math.cos(b)) / 2
    return max(0.0, bhi * rb + diffuse + ground)
