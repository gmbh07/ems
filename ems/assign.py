"""Zuordnung: Datenpunkte eines Geräts den Funktionen im EMS zuweisen (Geräte → Zuordnung).

Jeder Treiber liefert von sich aus feste Werte (pv_power, grid_power …). Mit `points` lässt sich je Wert ein anderer
Datenpunkt desselben Geräts wählen, wahlweise mit einem zweiten zum Abziehen (Bezug − Einspeisung, Laden − Entladen).
Die Umsetzung passiert direkt nach dem Lesen – Energiefluss, Statistik, Regelung und Verlauf sehen nur das Ergebnis."""
from __future__ import annotations

import re

from .config import PointMap

GENERATORS = ("inverter", "hybrid", "ems")
LOADS = ("wallbox", "heater", "switch", "heatpump")
POINTS = ("grid_power", "pv_power", "ac_power", "battery_power", "battery_soc", "power", "temperature")
_POWER = ("grid_power", "pv_power", "ac_power", "battery_power", "power")
_FACTOR = {"kw": 1000.0, "mw": 1e6}
_KEY = re.compile(r"[A-Za-z0-9_]{1,64}")


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def apply_points(kind: str, points: dict[str, PointMap], vals: dict, last: dict, meta: dict) -> dict:
    """Zugeordnete Datenpunkte in die Gerätewerte übernehmen. Fehlt ein Datenpunkt, fehlt der Wert (kein Ersatz)."""
    out = dict(vals)

    def get(key: str, metric: str) -> float | None:
        if key in vals:
            return _num(vals[key])
        v = _num(last.get(key))
        if v is None or metric not in _POWER:
            return v
        return v * _FACTOR.get(str((meta.get(key) or {}).get("unit") or "").strip().lower(), 1.0)

    for metric, pm in points.items():
        if pm.source == "-":
            out[metric] = None
            continue
        v = get(pm.source or metric, metric)
        if v is not None and pm.source and pm.minus:
            m = get(pm.minus, metric)
            v = None if m is None else v - m
        out[metric] = -v if v is not None and pm.invert else v
    # Wechselstromseitige Erzeugung (für den Hausverbrauch) passend mitführen, wenn sie nicht selbst zugeordnet ist
    if "ac_power" not in points and ("pv_power" in points or "battery_power" in points):
        pv, bat = _num(out.get("pv_power")), _num(out.get("battery_power"))
        if kind == "ems" or kind == "hybrid" and _num(out.get("ac_power")) is None:
            out["ac_power"] = None if pv is None and bat is None else (pv or 0.0) - (bat or 0.0)
        elif kind == "inverter" and _num(out.get("ac_power")) is None:
            out["ac_power"] = pv
    return out


def counts(kind: str | None, cfg: dict) -> dict[str, bool]:
    """Wofür zählt das Gerät derzeit? Nur die Funktionen, die es für diese Art gibt."""
    flow = cfg.get("function", "flow") != "monitor"
    role = (cfg.get("meter") or {}).get("role") or "sub"
    grid = bool(cfg.get("grid_meter")) or role == "grid"
    if kind == "meter":
        return {"grid": flow and grid, "load": flow and not grid and role != "pv"}
    if kind in GENERATORS:
        return {"grid": flow and grid, "pv": flow and cfg.get("flow_pv", True) is not False,
                "battery": flow and cfg.get("flow_battery", True) is not False}
    return {"load": flow} if kind in LOADS else {}


def _set_role(cfg: dict, role: str) -> None:
    cfg["meter"] = {**(cfg.get("meter") or {}), "role": role}
    cfg["grid_meter"] = role == "grid"


def _set_counts(kind: str, cfg: dict, want: dict[str, bool]) -> None:
    cur = counts(kind, cfg)
    new = {**cur, **{k: bool(v) for k, v in want.items() if k in cur}}
    if new == cur:
        return
    if not any(new.values()):
        cfg["function"] = "monitor"            # Merker bleiben, damit „In Energiefluss aufnehmen“ wie bisher wirkt
        return
    cfg["function"] = "flow"
    if kind == "meter":
        if new["grid"]:                        # ein Zähler hat genau einen Einbauort
            _set_role(cfg, "grid")
        elif (cfg.get("meter") or {}).get("role") in (None, "grid", "pv") or cfg.get("grid_meter"):
            _set_role(cfg, "sub")
    elif kind in GENERATORS:
        cfg["flow_pv"], cfg["flow_battery"] = new["pv"], new["battery"]
        _set_role(cfg, "grid" if new["grid"] else "sub")
        # „PV/Speicher übernehmen“ des Treibers mit einschalten, sonst käme trotz Häkchen kein Wert
        opts = dict(cfg.get("options") or {})
        for fn, opt in (("pv", "use_pv"), ("battery", "use_battery")):
            if new[fn] and not cur[fn] and opt in opts:
                opts[opt] = type(opts[opt])(1) if isinstance(opts[opt], (bool, int, float)) else True
        cfg["options"] = opts


def change_config(kind: str, cfg: dict, ch: dict) -> dict:
    """Änderung aus der Seite „Zuordnung“ in die Gerätekonfiguration übernehmen (Kopie)."""
    cfg = {**cfg}
    if isinstance(ch.get("points"), dict):
        pts = {k: dict(v) for k, v in (cfg.get("points") or {}).items()}
        for metric, pm in ch["points"].items():
            if metric not in POINTS:
                raise ValueError(f"Unbekannte Funktion: {str(metric)[:40]}")
            pm = pm or {}
            src, minus = (str(pm.get(k) or "").strip() or None for k in ("source", "minus"))
            for x in (src, minus):
                if x not in (None, "-") and not _KEY.fullmatch(x):
                    raise ValueError(f"Ungültiger Datenpunkt: {x[:40]}")
            if src in (None, "-") or minus in ("-", src):
                minus = None
            entry = {k: v for k, v in (("source", src), ("minus", minus),
                                       ("invert", bool(pm.get("invert")) and src != "-")) if v}
            if entry:
                pts[metric] = entry
            else:
                pts.pop(metric, None)
        cfg["points"] = pts
    if isinstance(ch.get("counts"), dict):
        _set_counts(kind, cfg, ch["counts"])
    if kind == "meter" and ch.get("role") in ("sub", "consumer") and not cfg.get("grid_meter"):
        _set_role(cfg, ch["role"])
    if "invert_grid" in ch:
        cfg["invert_grid"] = bool(ch["invert_grid"])
    if "parent_meter" in ch:
        cfg["parent_meter"] = str(ch["parent_meter"] or "") or None
    if isinstance(ch.get("pv_excludes"), list):
        cfg["pv_excludes"] = [str(x) for x in ch["pv_excludes"]]
    if isinstance(ch.get("sensors"), dict):
        sensors = dict(cfg.get("sensors") or {})
        for k, sc in ch["sensors"].items():
            if not _KEY.fullmatch(str(k)) or not isinstance(sc, dict):
                raise ValueError(f"Ungültiger Datenpunkt: {str(k)[:40]}")
            sensors[k] = {"label": str(sc.get("label") or "").strip()[:60] or None,
                          "unit": str(sc.get("unit") or "").strip()[:12] or None,
                          "record": bool(sc.get("record")), "dashboard": bool(sc.get("dashboard"))}
        cfg["sensors"] = sensors
    return cfg


def view(row: dict, rt) -> dict:
    """Ein Gerät für die Seite „Zuordnung“: Einstellungen, automatische Werte und alle Datenpunkte."""
    cfg = row["config"]
    kind = row["kind"] or (rt.kind if rt else None)
    out = {"id": row["id"], "name": row["name"], "kind": kind, "driver": row["driver"],
           "enabled": cfg.get("enabled", True), "online": bool(rt and rt.state.online), "counts": counts(kind, cfg),
           "role": (cfg.get("meter") or {}).get("role") or ("grid" if cfg.get("grid_meter") else "sub"),
           "invert_grid": bool(cfg.get("invert_grid")), "parent_meter": cfg.get("parent_meter"),
           "pv_excludes": cfg.get("pv_excludes") or [], "points": cfg.get("points") or {},
           "sensors": cfg.get("sensors") or {}, "values": {}, "auto": {}, "sources": []}
    if rt is None:
        return out
    meta = getattr(rt.driver, "point_meta", {}) or {}
    auto = rt.auto_values
    raw = {**{k: None for k in meta}, **rt.driver.last, **auto}
    out["values"] = {k: _num(rt.v(k)) for k in POINTS}
    out["auto"] = {k: _num(auto.get(k)) for k in POINTS}
    out["sources"] = [{"key": k, "label": (meta.get(k) or {}).get("label"), "unit": (meta.get(k) or {}).get("unit"),
                       "value": _num(v)} for k, v in raw.items()
                      if _KEY.fullmatch(k) and (_num(v) is not None or v is None and k in meta)]
    return out
