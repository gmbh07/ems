"""Startpunkt und Verwaltungsbefehle.

  ems [-c /etc/ems/config.yaml]           Dienst starten
  ems create-admin USER                  Administrator anlegen bzw. Passwort zurücksetzen
  ems demo on|off|status                 Demo-Modus (wirkt nach Neustart des Dienstes)
  ems https on|off|status                HTTPS (wirkt nach Neustart des Dienstes)
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import signal
import sys

import uvicorn

from .app import EmsApp, load_boot
from .config import Config
from .control.controller import Controller
from .device import Device
from .dbguard import repair
from .drivers import create_driver
from .https import LIMITS
from .modbus import ConnectionPool
from .watchdog import Watchdog

log = logging.getLogger("ems")

WEB_RETRY_S = 15.0


def build(cfg: Config):
    """Regelung direkt aus einer Konfiguration aufbauen (ohne Datenbank, für Tests und Skripte)."""
    pool = ConnectionPool()
    devices = [Device(dc, create_driver(dc, pool, cfg.profile_dirs)) for dc in cfg.devices if dc.enabled]
    return pool, devices, Controller(cfg, devices)


async def amain(config_path: str) -> None:
    from .api import create_app
    boot, raw = load_boot(config_path)
    dog = Watchdog()
    dog.start()
    repaired = repair(boot.database)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    ems = EmsApp(boot, raw)
    await ems.start()
    dog.ctrl = ems.ctrl
    if repaired:
        ems.alerts.event("error", "Datenbank wiederhergestellt", repaired)
    app = create_app(ems)
    servers: list[uvicorn.Server] = []

    async def web() -> None:
        """Weboberfläche. Ist der Port belegt, läuft die Regelung weiter und es wird erneut versucht."""
        while not stop.is_set():
            server = uvicorn.Server(uvicorn.Config(app, host=boot.api.host, port=boot.api.port, **LIMITS))
            server.install_signal_handlers = lambda: None  # Signale selbst behandeln
            servers[:] = [server]
            try:
                await server.serve()
            except SystemExit:                             # uvicorn: Start nicht möglich
                pass
            except Exception:
                log.exception("Weboberfläche")
            if not stop.is_set():
                log.error("Weboberfläche nicht verfügbar (Port %s belegt?) – die Regelung läuft weiter, neuer Versuch in "
                          "%.0f s", boot.api.port, WEB_RETRY_S)
                try:
                    await asyncio.wait_for(stop.wait(), WEB_RETRY_S)
                except asyncio.TimeoutError:
                    pass
    api_task = asyncio.create_task(web(), name="api")
    https_task = asyncio.create_task(ems.https.run(app, stop), name="https")
    log.info("EMS läuft – Oberfläche: http://%s:%s/", boot.api.host, boot.api.port)
    if ems.db.count_users() == 0:
        log.warning("Noch kein Benutzer angelegt – beim ersten Aufruf der Oberfläche wird ein Administrator erstellt")

    await stop.wait()
    log.info("Beende EMS ...")
    for server in servers:
        server.should_exit = True
    await ems.stop()          # Vorgaben freigeben -> Geräte zurück in Eigenregelung
    await asyncio.gather(api_task, https_task, return_exceptions=True)


def _cli(args) -> int:
    from .auth import Auth
    from .db import Database
    boot, _ = load_boot(args.config)
    db = Database(boot.database)
    if args.cmd == "create-admin":
        pw = args.password or getpass.getpass("Passwort (mind. 8 Zeichen): ")
        auth = Auth(db)
        row = db.one("SELECT id FROM users WHERE lower(username)=lower(?)", (args.username,))
        try:
            if row:
                auth.update_user(row["id"], password=pw, role="admin")
                print(f"Passwort von '{args.username}' gesetzt (Rolle: admin).")
            else:
                auth.create_user(args.username, pw, "admin")
                print(f"Administrator '{args.username}' angelegt.")
        except ValueError as exc:
            print(f"Fehler: {exc}", file=sys.stderr)
            return 1
    elif args.cmd == "https":
        web = db.get_settings().get("web", {})
        if args.state != "status":
            web = {**web, "https": args.state == "on", "redirect": False}
            db.set_setting("web", web)
        text = f"ein (Port {web.get('https_port', 443)}{', Oberfläche nur über HTTPS' if web.get('redirect') else ''})"
        print(text if web.get("https") else "aus")
    elif args.cmd == "demo" and args.state == "status":
        print("ein" if db.get_settings().get("system", {}).get("demo") else "aus")
    elif args.cmd == "demo":
        on = args.state == "on"
        sysset = db.get_settings().get("system", {})
        sysset["demo"] = on
        db.set_setting("system", sysset)
        print(f"Demo-Modus {'ein' if on else 'aus'} – wirksam nach: systemctl restart ems")
    db.close()
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Energie-Management-System")
    ap.add_argument("-c", "--config", default="/etc/ems/config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    ca = sub.add_parser("create-admin", help="Administrator anlegen oder Passwort zurücksetzen")
    ca.add_argument("username")
    ca.add_argument("--password", help="ohne Angabe wird nachgefragt")
    dm = sub.add_parser("demo", help="Demo-Modus ein-/ausschalten")
    dm.add_argument("state", choices=["on", "off", "status"])
    hs = sub.add_parser("https", help="HTTPS ein-/ausschalten, z. B. wenn die Oberfläche nicht mehr erreichbar ist")
    hs.add_argument("state", choices=["on", "off", "status"])
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("pymodbus").setLevel(logging.CRITICAL)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.cmd:
        sys.exit(_cli(args))
    asyncio.run(amain(args.config))


if __name__ == "__main__":
    main()
