"""Pflichtangaben je Gerät: Ohne sie wird die Regelung nicht freigegeben.

Gelesen wird ein Gerät auch ohne diese Angaben – sonst ließen sich Werte und Verbindung nicht prüfen. Verlangt wird nur,
was die Regelung braucht und das Gerät nicht selbst meldet:

  Speicher steuerbar            max. Lade- und Entladeleistung
  PV-Leistung begrenzbar        Nennleistung
  Heizstab                      maximale Leistung
  Profiloption "required"       z. B. Leistungen, die das Profil in Register schreibt
"""
from __future__ import annotations

BATTERY = (("battery.max_charge_w", "max_charge_w", "Max. Ladeleistung"),
           ("battery.max_discharge_w", "max_discharge_w", "Max. Entladeleistung"))
RATED = ("rated_power_w", "rated_power", "Nennleistung")
BATTERY_CONTROLS = {"battery_power", "battery_mode"}


def _pos(v) -> bool:
    try:
        return v is not None and float(v) > 0
    except (TypeError, ValueError):
        return False


def missing(cfg, driver, values: dict | None = None, capabilities=()) -> list[dict]:
    """Fehlende Pflichtangaben als [{path, label}]. values: zuletzt gelesene Werte, capabilities: am Gerät erkannte
    Steuerungen (SunSpec kennt sie erst nach dem Verbinden)."""
    caps = set(driver.capabilities) | set(capabilities)
    kind = cfg.kind or driver.kind
    use_battery = bool(caps & BATTERY_CONTROLS) and cfg.control.battery
    use_pv = "pv_limit" in caps and cfg.control.pv_limit
    profile = getattr(driver, "profile", None) or {}
    params = getattr(driver, "params", None) or {}
    exprs = profile.get("values") or {}
    out = []

    def supplied(key: str) -> bool:
        ex = str(exprs.get(key, "")).strip()
        if ex in params:                       # Wert kommt aus einer Geräteoption, nicht vom Gerät
            return _pos(params[ex])
        return _pos(ex) or _pos((values or {}).get(key))

    if use_battery or use_pv or caps - BATTERY_CONTROLS - {"pv_limit"}:
        out += [{"path": f"options.{k}", "label": p.get("label") or k}
                for k, p in (profile.get("params") or {}).items() if p.get("required") and not _pos(params.get(k))]
    if use_battery and kind in ("hybrid", "ems"):
        for path, key, label in BATTERY:
            own = str(exprs.get(key, "")).strip()
            if own in params and any(m["path"] == f"options.{own}" for m in out):
                continue                       # steht schon als fehlende Geräteoption in der Liste
            if not _pos(getattr(cfg.battery, key)) and not supplied(key):
                out.append({"path": path, "label": label})
    if use_pv:
        own = str(exprs.get(RATED[1], "")).strip()
        if not (own in params and any(m["path"] == f"options.{own}" for m in out)) \
                and not _pos(cfg.rated_power_w) and not _pos(cfg.max_power_w) and not supplied(RATED[1]):
            out.append({"path": RATED[0], "label": RATED[2]})
    if kind == "heater" and "power" in caps and not _pos(cfg.heater.max_power_w):
        out.append({"path": "heater.max_power_w", "label": "Maximale Leistung"})
    return out


def text(items: list[dict]) -> str:
    return ", ".join(i["label"] for i in items)
