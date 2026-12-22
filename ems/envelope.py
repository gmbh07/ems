"""Hüllkurve: zeitabhängige Einspeisegrenze nach Jahreszeit (netzneutrale Betriebsweise mit Einspeisung in Randzeiten).

Je Jahreszeit vier Zeitpunkte a–d und eine Tagesleistung Pmax,Tag (in % der netzwirksamen Leistung):
vor a und ab d volle Einspeisung (100 %), von a bis b linear auf Pmax,Tag, von b bis c Pmax,Tag,
von c bis d linear zurück auf 100 %.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

SEASONS = ("summer", "trans1", "trans2", "winter")
SEASON_LABELS = {"summer": "Sommer", "trans1": "Übergang 1", "trans2": "Übergang 2", "winter": "Winter"}


def _min(hhmm: str | None) -> int | None:
    if not hhmm:
        return None
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def season_for(cfg, month: int) -> str:
    if cfg.season != "auto":
        return cfg.season
    for key in SEASONS:
        if month in cfg.seasons[key].months:
            return key
    return "summer"                       # nicht zugeordnet: die strengste Kurve


def pct_at(s, minute: float) -> float:
    """Erlaubte Einspeisung in % zur Minute des Tages für eine Jahreszeit."""
    a, b, c, d = (_min(s.a), _min(s.b), _min(s.c), _min(s.d))
    day = s.day_pct
    if day >= 100 or None in (a, b, c, d):
        return 100.0
    if minute < a or minute >= d:
        return 100.0
    if minute < b:
        return 100.0 + (day - 100.0) * (minute - a) / max(1, b - a)
    if minute < c:
        return day
    return day + (100.0 - day) * (minute - c) / max(1, d - c)


def reference_w(cfg_all) -> float | None:
    """Bezugsgröße für 100 %: eingestellter Wert, sonst die netzwirksame Leistung aus dem NAK."""
    env, nak = cfg_all.envelope, cfg_all.nak
    if env.reference_w:
        return float(env.reference_w)
    if nak.contract_kva:
        return float(nak.contract_kva) * 1000
    return None


def evaluate(cfg_all, now: datetime | None = None) -> dict | None:
    """→ {season, label, pct, limit_w, reference_w} oder None (Hüllkurve aus)."""
    env = cfg_all.envelope
    if not env.enabled:
        return None
    try:
        tz = ZoneInfo(cfg_all.site.timezone)
    except Exception:
        tz = None
    now = now or datetime.now(tz)
    key = season_for(env, now.month)
    pct = pct_at(env.seasons[key], now.hour * 60 + now.minute + now.second / 60)
    ref = reference_w(cfg_all)
    limit = None
    if pct < 100:
        limit = ref * pct / 100 if ref else 0.0     # ohne Bezugsgröße auf der sicheren Seite: keine Einspeisung
    elif ref:
        limit = ref
    return {"season": key, "label": SEASON_LABELS[key], "pct": round(pct, 1),
            "limit_w": None if limit is None else round(limit), "reference_w": ref,
            "no_reference": pct > 0 and pct < 100 and not ref}


def day_curve(cfg_all, season: str, step_min: int = 15) -> list[tuple[float, float]]:
    s = cfg_all.envelope.seasons[season]
    return [(m / 60, round(pct_at(s, m), 1)) for m in range(0, 24 * 60 + 1, step_min)]
