"""Wirkungsgrad je Speicher: Verhältnis von entladener zu geladener Energie.

Grundlage sind die aufgezeichneten Lade- und Entlademengen des Geräts (dev:<series_id>:charge/discharge).
Ändert sich der Ladestand zwischen Anfang und Ende des Zeitraums, steckt ein Teil der geladenen Energie noch im
Speicher (oder es wurde zusätzlich aus dem Vorrat entladen) – mit bekannter Kapazität wird das herausgerechnet:

    Wirkungsgrad = (entladen + (SOC Ende − SOC Anfang) × Kapazität) / geladen

Zusätzlich, falls das Gerät eigene Gesamtzähler liefert (battery_charge_wh / battery_discharge_wh), deren Verhältnis.
"""
from __future__ import annotations

import time

from .db import Database

WINDOWS = (("30d", "Letzte 30 Tage", 30), ("365d", "Letzte 12 Monate", 365), ("all", "Gesamt", None))
MIN_WH = 5000.0          # darunter keine Angabe (zu wenig Ladung für eine verlässliche Zahl)
SOC_GAP_S = 3600         # SOC-Wert höchstens so weit vom Zeitraumrand entfernt


def _soc_near(db: Database, key: str, ts: int, after: bool) -> float | None:
    if after:
        r = db.query("SELECT avg FROM series WHERE key=? AND ts>=? AND ts<? AND avg IS NOT NULL ORDER BY ts LIMIT 1",
                     (key, ts, ts + SOC_GAP_S))
    else:
        r = db.query("SELECT avg FROM series WHERE key=? AND ts<? AND ts>=? AND avg IS NOT NULL ORDER BY ts DESC LIMIT 1",
                     (key, ts, ts - SOC_GAP_S))
    return float(r[0]["avg"]) if r else None


def efficiency(db: Database, series_id: str, capacity_wh: float | None = None, now: float | None = None,
               counters: tuple[float | None, float | None] | None = None) -> dict | None:
    """Wirkungsgrad eines Speichers je Zeitraum; None, wenn das Gerät nie geladen hat."""
    p = f"dev:{series_id}:"
    first = db.query("SELECT MIN(bucket) AS b FROM energy WHERE key=? AND wh>0", (p + "charge",))
    if not first or first[0]["b"] is None:
        return None
    end = int((now if now is not None else time.time()) // 3600 * 3600)
    cap = capacity_wh if capacity_wh and capacity_wh > 0 else None
    out = {"capacity_wh": cap, "periods": []}
    for wid, name, days in WINDOWS:
        start = int(first[0]["b"]) if days is None else end - days * 86400
        if start >= end or (days is not None and start <= int(first[0]["b"])):
            continue     # Aufzeichnung kürzer als der Zeitraum: steckt in „Gesamt“, nicht doppelt zeigen
        sums = {r["key"]: r["wh"] or 0.0 for r in db.query(
            "SELECT key, SUM(wh) AS wh FROM energy WHERE key IN (?, ?) AND bucket>=? AND bucket<? GROUP BY key",
            (p + "charge", p + "discharge", start, end))}
        ch, dis = sums.get(p + "charge", 0.0), sums.get(p + "discharge", 0.0)
        row = {"id": wid, "name": name, "from": start, "to": end, "charge_wh": round(ch, 1),
               "discharge_wh": round(dis, 1), "stored_wh": None, "loss_wh": None, "eff_pct": None, "note": None}
        if ch < max(MIN_WH, 2 * (cap or 0)):
            row["note"] = "zu wenig geladen für eine verlässliche Angabe"
            out["periods"].append(row)
            continue
        stored = 0.0
        if cap:
            a = _soc_near(db, p + "m:battery_soc", start, True)
            b = _soc_near(db, p + "m:battery_soc", end, False)
            if a is not None and b is not None:
                stored = (b - a) / 100 * cap
                row["stored_wh"] = round(stored, 1)
            elif cap / ch > 0.01:      # sonst ändert die Korrektur höchstens 1 Prozentpunkt
                row["note"] = "ohne Ladestand-Korrektur (SOC am Zeitraumrand fehlt)"
        else:
            row["note"] = "ohne Ladestand-Korrektur (Kapazität unbekannt)"
        eff = 100 * (dis + stored) / ch
        row["eff_pct"] = round(eff, 1)
        row["loss_wh"] = round(ch - dis - stored, 1)
        if eff > 102:
            row["note"] = "über 100 % – Messung oder Vorzeichen der Speicherleistung prüfen"
        out["periods"].append(row)
    if counters:
        ch, dis = counters
        if isinstance(ch, (int, float)) and isinstance(dis, (int, float)) and ch >= max(MIN_WH, 2 * (cap or 0)):
            out["counter"] = {"charge_wh": ch, "discharge_wh": dis, "eff_pct": round(100 * dis / ch, 1)}
    return out
