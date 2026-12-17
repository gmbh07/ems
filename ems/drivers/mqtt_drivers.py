"""Geräte über einen MQTT-Broker: go-e Charger (API v2 über MQTT)."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import aiomqtt

from .base import Driver
from .http_drivers import GOE_KEYS, goe_set, goe_values

log = logging.getLogger(__name__)


class GoeMqtt(Driver):
    """go-e Charger über MQTT. host = Broker; der Charger veröffentlicht <Präfix>/<Seriennummer>/<Schlüssel>.

    In der go-e App: Internet → Erweiterte Einstellungen → MQTT aktivieren, Broker-URL eintragen und
    „Schreiben erlauben“ (ab Firmware 051.5) einschalten.
    """
    vendor = "go-e"
    model = "go-e Charger (MQTT)"
    kind = "wallbox"
    verified = False
    STALE_S = 120

    def __init__(self, host: str, port: int | None = None, options: dict | None = None):
        super().__init__(options)
        self.host, self.port = host, int(port or 1883)
        self.prefix = str(self.options.get("topic_prefix") or "go-eCharger").strip("/")
        self.serial = str(self.options.get("serial") or "").strip()
        self.capabilities = {"charge"}
        self.supports_phase_switch = True
        self.data: dict = {}
        self.updated = 0.0
        self.error: str | None = None
        self._client: aiomqtt.Client | None = None
        self._task: asyncio.Task | None = None
        self._wanted = set(GOE_KEYS.split(","))

    async def setup(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        while True:
            try:
                async with aiomqtt.Client(self.host, self.port, username=self.options.get("username") or None,
                                          password=self.options.get("password") or None,
                                          identifier=f"ems-goe-{id(self) & 0xFFFF:x}") as c:
                    self._client, self.error = c, None
                    await c.subscribe(f"{self.prefix}/{self.serial or '+'}/+")
                    async for m in c.messages:
                        parts = str(m.topic).split("/")
                        if len(parts) < 3 or parts[-1] not in self._wanted:
                            continue
                        if not self.serial:
                            self.serial = parts[-2]          # erster Charger, der sich meldet
                        if parts[-2] != self.serial:
                            continue
                        try:
                            self.data[parts[-1]] = json.loads(m.payload)
                            self.updated = time.time()
                        except (ValueError, TypeError):
                            pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._client, self.error = None, str(exc) or type(exc).__name__
                log.debug("go-e MQTT %s: %s", self.host, exc)
                await asyncio.sleep(10)

    async def read(self) -> dict:
        if self._task is None:
            await self.setup()
        if not self.data or time.time() - self.updated > self.STALE_S:
            why = self.error or "keine Daten vom Charger"
            raise ConnectionError(f"MQTT {self.host}:{self.port}: {why} (Topic {self.prefix}/"
                                  f"{self.serial or '<Seriennummer>'}/…)")
        out = goe_values(self.data)
        self.last = dict(out)
        return out

    async def control(self, name: str, params: dict | None) -> None:
        if name != "charge":
            raise NotImplementedError(name)
        if self._client is None or not self.serial:
            raise ConnectionError("MQTT nicht verbunden")
        for key, val in goe_set(params).items():
            await self._client.publish(f"{self.prefix}/{self.serial}/{key}/set", json.dumps(val))

    def control_refresh_s(self, name: str) -> float:
        return 60.0

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
