"""Kostenstellen: Verbrauch einzelner Geräte (z. B. Heizstab) aus dem Vorteil der Anlage herausrechnen.

Ohne Kostenstelle zählt jede selbst genutzte kWh als vermiedener Netzbezug zum vollen Strompreis. Bei einem Heizstab,
der nur Überschuss verheizt, wäre der Vorteil damit zu hoch: Ohne ihn wäre die Energie eingespeist worden.

* PV-Anteil (auch über den Speicher): Kosten der Kostenstelle = kWh × Einspeisetarif des Monats. Im Vorteil der Anlage
  zählt er mit „credit“ (Standard) zum Einspeisetarif, sonst gar nicht.
* Netzanteil: Kosten = kWh × Bezugspreis der Stunde. Im Vorteil hebt er sich auf (mit und ohne Anlage gleich teuer).

Der Netzanteil je Stunde ist der Anteil des Netzbezugs am gesamten Verbrauch dieser Stunde. Ist der Geräteverbrauch
größer als der Verbrauch der Stunde (Verbrauch nur als Tageswert importiert), gilt höchstens der gemessene Netzbezug
der Stunde; ist auch der nur ein Tageswert, der Anteil des ganzen Tages.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from .history_import import estimated_hours
from .localday import LocalDays

SITE = ("home", "grid_import", "grid_export", "pv", "battery_charge", "battery_discharge")


def device_keys(db, series_id: str) -> list[str]:
    """Schlüssel mit dem Verbrauch eines Geräts: Verbraucher „in“, Zähler „import“."""
    keys = set(db.keys("energy", f"dev:{series_id}:"))
    return [k for k in (f"dev:{series_id}:in", f"dev:{series_id}:import") if k in keys][:1]


def candidates(db, kinds: dict[str, str] | None = None) -> list[dict]:
    """Geräte, die einer Kostenstelle zugeordnet werden können (auch gelöschte mit aufgezeichnetem Verbrauch).
    kinds: Typ der laufenden Geräte (series_id → Typ); in der Datenbank steht nur ein von Hand gewählter."""
    out = []
    for sid, d in db.series_names().items():
        keys = device_keys(db, sid)
        kind = (kinds or {}).get(sid) or d["kind"]
        producer = kind in ("inverter", "hybrid", "ems") or (not kind and db.keys("energy", f"dev:{sid}:pv"))
        if producer or (d["deleted"] and not keys):
            continue
        wh = db.rows("SELECT TOTAL(wh), MIN(bucket) FROM energy WHERE key=?", (keys[0],))[0] if keys else (0.0, None)
        out.append({"series_id": sid, "name": d["name"], "kind": kind, "deleted": d["deleted"],
                    "kwh": round(wh[0] / 1000, 1), "since": wh[1]})
    return sorted(out, key=lambda d: (d["deleted"], d["name"] or ""))


def _balance(e: dict[str, float]) -> tuple[float, float]:
    """(Verbrauch, Netzbezug) einer Stunde in Wh – ohne Verbrauchswert wie in der Kostenrechnung aus der Bilanz."""
    gi = e.get("grid_import", 0.0)
    if "home" in e:
        return e["home"], gi
    own = max(0.0, e.get("pv", 0.0) - e.get("grid_export", 0.0) - e.get("battery_charge", 0.0))
    return gi + own + e.get("battery_discharge", 0.0), gi


def grid_fee_eur(g: dict) -> float:
    """Netzentgelte + Abgaben (€/kWh), die nicht im Bezugspreis stecken und im Vorteil extra gezählt werden."""
    w = g.get("without") or {}
    if g.get("included") or not w.get("kwh"):
        return 0.0
    return (w.get("energy_eur", 0.0) + w.get("loss_eur", 0.0)) / w["kwh"]


def calculate(db, centers, price, tz_name: str, start: float, now: float, gf_months: list[dict],
              window_start: float | None = None) -> dict:
    """Kosten je Kostenstelle und Monat sowie die Änderung des Vorteils: {centers, by_month: {JJJJ-MM: €}, window: €}.
    price(key, ts) -> ct/kWh; window: Änderung ab window_start."""
    res = {"centers": [], "by_month": {}, "window": 0.0}
    if not centers:
        return res
    tz = ZoneInfo(tz_name)
    local_day = LocalDays(tz)
    first = int(start // 3600) * 3600

    def rows(key):
        return db.rows("SELECT bucket, wh FROM energy WHERE key=? AND bucket>=? AND bucket<?", (key, first, now))

    use = {sid: {t: wh for k in device_keys(db, sid) for t, wh in rows(k) if wh > 0} for c in centers for sid in c.devices}
    total: dict[int, float] = defaultdict(float)                # alle zugeordneten Geräte je Stunde
    for vals in use.values():
        for t, wh in vals.items():
            total[t] += wh
    site: dict[int, dict[str, float]] = defaultdict(dict)
    days = {local_day(t) for t in total}
    for k in SITE if total else ():
        for t, wh in rows(f"site:{k}"):
            if local_day(t) in days:
                site[t][k] = wh
    day: dict = defaultdict(lambda: [0.0, 0.0])                 # Verbrauch, Netzbezug je Tag
    for t, e in site.items():
        h, gi = _balance(e)
        day[local_day(t)][0] += h
        day[local_day(t)][1] += gi
    share: dict[int, float] = {}
    estimated = {t for t, wh in total.items() if wh > (_balance(site[t])[0] if t in site else 0.0) * 1.05 + 50}
    daily_import: set[int] = set()                              # Netzbezug nur aus Tages-/Monatswerten verteilt
    if estimated and db.rows("SELECT 1 FROM sqlite_master WHERE name='import_rows'"):
        daily_import = estimated_hours(db, "site:grid_import", min(estimated), max(estimated))
    pv_day: dict = defaultdict(float)
    for t, wh in total.items():
        h, gi = _balance(site[t]) if t in site else (0.0, 0.0)
        if t in estimated and t in daily_import:
            h, gi = day[local_day(t)]
        elif t in estimated:
            h = wh
        share[t] = min(1.0, max(0.0, gi / h)) if h > 0 else 0.0
        pv_day[local_day(t)] += wh * (1 - share[t])
    # Abgezogen wird höchstens, was der Tag an Eigenverbrauch im Vorteil hat (z. B. keine Anlagenwerte → nichts)
    cap = {d: min(1.0, max(0.0, day[d][0] - day[d][1]) / wh) if wh > 0 else 0.0 for d, wh in pv_day.items()}
    fee = {g["month"]: grid_fee_eur(g) for g in gf_months}
    # Einspeisetarif des Monats (€/kWh): Mittel über die Einspeisung, ohne Einspeisung der Wert zur Monatsmitte
    months_used = {d.strftime("%Y-%m") for d in days}
    exported: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for t, wh in rows("site:grid_export") if total else ():
        if wh > 0 and (k := local_day(t).strftime("%Y-%m")) in months_used:
            exported[k][0] += wh
            exported[k][1] += wh * price("grid_export", t) / 100
    feed = {}
    for k in months_used:
        wh, eur = exported[k]
        mid = datetime(int(k[:4]), int(k[5:7]), 15, 12, tzinfo=tz).timestamp()
        feed[k] = eur / wh if wh > 0 else price("grid_export", mid) / 100

    names = db.series_names()
    by_month: dict[str, float] = defaultdict(float)
    imp = {t: price("grid_import", t) / 100 for t in total}
    fields = ("kwh", "pv_kwh", "grid_kwh", "pv_eur", "grid_eur", "total_eur", "effect_eur", "estimated_kwh")
    for c in centers:
        months: dict[str, dict] = {}
        devices = []
        for sid in c.devices:
            years: dict[str, float] = defaultdict(float)
            for t, wh in use[sid].items():
                years[str(local_day(t).year)] += wh / 1000
            devices.append({"series_id": sid, "name": names.get(sid, {}).get("name") or sid,
                            "kwh": round(sum(use[sid].values()) / 1000, 1),
                            "years": {y: round(v, 1) for y, v in sorted(years.items())}})
            for t, wh in use[sid].items():
                d = local_day(t)
                k = d.strftime("%Y-%m")
                kwh = wh / 1000
                grid = kwh * share[t]
                pv = kwh - grid
                full = imp[t] + fee.get(k, 0.0)
                effect = -pv * cap[d] * (full - (feed[k] if c.credit else 0.0))
                m = months.setdefault(k, dict.fromkeys(fields, 0.0))
                for f, v in (("kwh", kwh), ("pv_kwh", pv), ("grid_kwh", grid), ("pv_eur", pv * feed[k]),
                             ("grid_eur", grid * full), ("total_eur", pv * feed[k] + grid * full),
                             ("effect_eur", effect), ("estimated_kwh", kwh if t in estimated else 0.0)):
                    m[f] += v
                by_month[k] += effect
                if window_start is not None and t >= window_start:
                    res["window"] += effect
        res["centers"].append({
            "name": c.name, "credit": c.credit, "devices": devices,
            **{f: round(sum(m[f] for m in months.values()), 2) for f in fields},
            "months": [{"month": k, "feed_ct": round(feed[k] * 100, 4), **{f: round(v, 2) for f, v in months[k].items()}}
                       for k in sorted(months, reverse=True)]})
    res["by_month"] = dict(by_month)
    return res
