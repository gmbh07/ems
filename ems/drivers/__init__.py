"""Treiber-Fabrik."""
from __future__ import annotations

from ..config import DeviceConfig
from ..modbus import ConnectionPool
from .base import Driver
from .profile_driver import ProfileDriver, find_profile, load_profile
from .sunspec import SunSpecDriver


def create_driver(cfg: DeviceConfig, pool: ConnectionPool, profile_dirs: list[str] | None = None) -> Driver:
    if cfg.driver == "sunspec":
        delay = (cfg.request_delay_ms or 0) / 1000
        conn = pool.get(cfg.host, cfg.port, cfg.timeout_s, delay)
        return SunSpecDriver(conn, cfg.unit_id if cfg.unit_id is not None else 1, cfg.options)
    profile = load_profile(find_profile(cfg.driver, profile_dirs))
    d = profile.get("defaults") or {}
    delay_ms = cfg.request_delay_ms if cfg.request_delay_ms is not None else d.get("request_delay_ms", 0)
    conn = pool.get(cfg.host, cfg.port, cfg.timeout_s, delay_ms / 1000)
    unit = cfg.unit_id if cfg.unit_id is not None else int(d.get("unit_id", 1))
    return ProfileDriver(conn, unit, cfg.options, profile)
