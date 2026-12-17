"""Startpunkt: python -m ems --config /etc/ems/config.yaml"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal

import uvicorn

from .api import create_app
from .config import load_config
from .control.controller import Controller
from .device import Device
from .drivers import create_driver
from .modbus import ConnectionPool

log = logging.getLogger("ems")


def build(cfg):
    pool = ConnectionPool()
    devices = [Device(dc, create_driver(dc, pool, cfg.profile_dirs)) for dc in cfg.devices if dc.enabled]
    return pool, devices, Controller(cfg, devices)


async def amain(config_path: str) -> None:
    cfg = load_config(config_path)
    pool, devices, ctrl = build(cfg)
    for d in devices:
        if not d.driver.verified:
            log.warning("Gerät %s nutzt Profil '%s', das noch nicht an einem echten Gerät verifiziert ist. "
                        "Registeradressen vor dem Aktivieren der Steuerung prüfen!", d.id, d.cfg.driver)

    app = create_app(ctrl, cfg.api.api_key, cfg.profile_dirs)
    server = uvicorn.Server(uvicorn.Config(app, host=cfg.api.host, port=cfg.api.port,
                                           log_level="warning", lifespan="off"))
    server.install_signal_handlers = lambda: None  # Signale selbst behandeln

    tasks = [asyncio.create_task(ctrl.run(), name="controller"),
             asyncio.create_task(server.serve(), name="api")]
    if cfg.mqtt.enabled:
        from .mqtt import run_mqtt
        tasks.append(asyncio.create_task(run_mqtt(cfg.mqtt, ctrl), name="mqtt"))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("EMS läuft – Dashboard: http://%s:%s/", cfg.api.host, cfg.api.port)

    done_wait = asyncio.create_task(stop.wait())
    await asyncio.wait([done_wait, *tasks], return_when=asyncio.FIRST_COMPLETED)
    log.info("Beende EMS ...")
    await ctrl.stop()          # Vorgaben freigeben -> Geräte zurück in Eigenregelung
    server.should_exit = True
    for t in tasks:
        if t.get_name() != "api":
            t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await pool.close_all()


def main() -> None:
    ap = argparse.ArgumentParser(description="Energie-Management-System")
    ap.add_argument("-c", "--config", default="/etc/ems/config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    asyncio.run(amain(args.config))


if __name__ == "__main__":
    main()
