"""Treiber-Fabrik und Katalog aller unterstützten Geräte (für Auswahl-Menüs in der Oberfläche)."""
from __future__ import annotations

from ..config import DeviceConfig
from ..modbus import ConnectionPool
from .base import Driver
from .http_drivers import HTTP_DRIVERS
from .profile_driver import ProfileDriver, find_profile, list_profiles, load_profile
from .sunspec import SunSpecDriver

SUNSPEC_ENTRY = {
    "id": "sunspec", "name": "SunSpec (automatische Erkennung)", "vendor": "SunSpec",
    "kind": "inverter", "protocol": "modbus", "port": 502, "unit_id": 1, "verified": True,
    "source": "SunSpec-Standard",
    "hint": "Fronius, SolarEdge, SMA (Unit 126), Kostal (Port 1502, Unit 71), KACO, ABB/FIMER, "
            "Fronius Smart Meter (Unit 200)",
    "params": {}, "phase_switch": False, "controls": ["pv_limit", "battery_power"],
}


def catalog(profile_dirs: list[str] | None = None) -> list[dict]:
    """Alle Treiber mit Metadaten für die Geräteauswahl."""
    out = [SUNSPEC_ENTRY]
    for name, p in list_profiles(profile_dirs).items():
        d = p.get("defaults") or {}
        out.append({
            "id": name, "name": p.get("name", name), "vendor": p.get("vendor", ""),
            "kind": p.get("kind", "inverter"), "protocol": "modbus",
            "port": int(d.get("port", 502)), "unit_id": int(d.get("unit_id", 1)),
            "verified": bool(p.get("verified", False)), "source": p.get("source", ""),
            "hint": p.get("hint", ""), "params": p.get("params") or {},
            "phase_switch": bool(p.get("phase_switch", False)),
            "controls": sorted((p.get("controls") or {}).keys()),
        })
    for name, h in HTTP_DRIVERS.items():
        out.append({
            "id": name, "name": h["name"], "vendor": h["vendor"], "kind": h["kind"], "protocol": "http",
            "port": h["port"], "unit_id": None, "verified": h["verified"], "source": h["source"],
            "hint": h.get("hint", ""), "params": h.get("params") or {},
            "phase_switch": h.get("phase_switch", False),
            "controls": h.get("controls", []),
        })
    return sorted(out, key=lambda e: (e["kind"], e["vendor"].lower(), e["name"].lower()))


def create_driver(cfg: DeviceConfig, pool: ConnectionPool, profile_dirs: list[str] | None = None) -> Driver:
    if cfg.driver in HTTP_DRIVERS:
        return HTTP_DRIVERS[cfg.driver]["cls"](cfg.host, cfg.port or HTTP_DRIVERS[cfg.driver]["port"], cfg.options)
    if cfg.driver == "sunspec":
        delay = (cfg.request_delay_ms or 0) / 1000
        conn = pool.get(cfg.host, cfg.port or 502, cfg.timeout_s, delay)
        return SunSpecDriver(conn, cfg.unit_id if cfg.unit_id is not None else 1, cfg.options)
    profile = load_profile(find_profile(cfg.driver, profile_dirs))
    d = profile.get("defaults") or {}
    delay_ms = cfg.request_delay_ms if cfg.request_delay_ms is not None else d.get("request_delay_ms", 0)
    conn = pool.get(cfg.host, cfg.port or int(d.get("port", 502)), cfg.timeout_s, delay_ms / 1000)
    unit = cfg.unit_id if cfg.unit_id is not None else int(d.get("unit_id", 1))
    return ProfileDriver(conn, unit, cfg.options, profile)
