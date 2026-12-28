"""Lebenszeichen an systemd (WatchdogSec): Bleibt die Regelung hängen, startet systemd das EMS neu.

Ein eigener Thread meldet sich, solange die Regelschleife vorankommt. Während des Starts (auch einer längeren
Datenbank-Rettung) zählt der Prozess als lebendig."""
from __future__ import annotations

import logging
import os
import socket
import threading
import time

log = logging.getLogger(__name__)

STUCK_S = 90.0           # so lange darf ein Regelzyklus höchstens dauern


def notify(msg: str) -> bool:
    """Nachricht an systemd; ohne systemd passiert nichts."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.settimeout(2)
            s.connect("\0" + addr[1:] if addr.startswith("@") else addr)
            s.sendall(msg.encode())
        return True
    except OSError:
        return False


class Watchdog:
    def __init__(self):
        self.ctrl = None                   # Regelung, sobald sie läuft
        self._end = threading.Event()

    def alive(self, now: float | None = None) -> bool:
        if self.ctrl is None or self.ctrl.stopping:
            return True
        return (time.monotonic() if now is None else now) - self.ctrl.alive_at < STUCK_S

    def start(self) -> None:
        usec = os.environ.get("WATCHDOG_USEC")
        if usec and usec.isdigit():
            threading.Thread(target=self._run, args=(max(1.0, int(usec) / 4e6),), daemon=True, name="watchdog").start()

    def _run(self, pause: float) -> None:
        told = False
        while not self._end.is_set():
            if self.alive():
                notify("WATCHDOG=1")
                told = False
            elif not told:
                told = True
                log.critical("Die Regelung hängt seit über %.0f s – systemd startet das EMS neu", STUCK_S)
            self._end.wait(pause)

    def stop(self) -> None:
        self._end.set()
