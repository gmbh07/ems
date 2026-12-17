"""MQTT-Anbindung: Status veröffentlichen, externe Vorgaben empfangen.

Veröffentlicht:
  <prefix>/status                 kompletter Status (JSON)
  <prefix>/site/<wert>            einzelne Anlagenwerte
  <prefix>/device/<id>/<wert>     Gerätewerte
Empfängt (Zahl als Payload, leer = löschen):
  <prefix>/set/pv_limit_w | pv_limit_pct | export_limit_w | battery_power_w | grid_target_w
  <prefix>/set/mode/<pv_mode|battery_mode|...>   (Text bzw. Zahl)
"""
from __future__ import annotations

import asyncio
import json
import logging

from .config import MqttConfig
from .control.controller import EXTERNAL_KEYS, Controller

log = logging.getLogger(__name__)


async def run_mqtt(cfg: MqttConfig, ctrl: Controller) -> None:
    import aiomqtt

    p = cfg.topic_prefix.rstrip("/")
    while True:
        try:
            async with aiomqtt.Client(cfg.host, cfg.port, username=cfg.username, password=cfg.password,
                                      will=aiomqtt.Will(f"{p}/online", "0", retain=True)) as client:
                log.info("MQTT verbunden: %s:%s", cfg.host, cfg.port)
                await client.publish(f"{p}/online", "1", retain=True)
                await client.subscribe(f"{p}/set/#")
                pub = asyncio.create_task(_publisher(client, cfg, ctrl, p))
                try:
                    async for msg in client.messages:
                        _handle(ctrl, p, str(msg.topic), msg.payload.decode(errors="ignore").strip())
                finally:
                    pub.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("MQTT-Fehler: %s – neuer Versuch in 10 s", exc)
            await asyncio.sleep(10)


def _handle(ctrl: Controller, p: str, topic: str, payload: str) -> None:
    key = topic[len(p) + len("/set/"):]
    try:
        if key in EXTERNAL_KEYS:
            ctrl.external.set(key, float(payload) if payload else None, "mqtt")
        elif key.startswith("mode/"):
            name = key[5:]
            val: object = payload
            if name.endswith("_w"):
                val = float(payload)
            ctrl.update_modes(**{name: val})
        else:
            log.debug("Unbekanntes MQTT-Topic %s", topic)
    except Exception as exc:
        log.warning("Ungültige MQTT-Vorgabe %s=%r: %s", topic, payload, exc)


async def _publisher(client, cfg: MqttConfig, ctrl: Controller, p: str) -> None:
    while True:
        st = ctrl.status()
        await client.publish(f"{p}/status", json.dumps(st, default=str))
        for k, v in st["site"].items():
            if v is not None:
                await client.publish(f"{p}/site/{k}", str(round(v, 2) if isinstance(v, float) else v))
        for d in st["devices"]:
            await client.publish(f"{p}/device/{d['id']}/online", "1" if d["online"] else "0")
            for k, v in d["values"].items():
                if v is not None:
                    await client.publish(f"{p}/device/{d['id']}/{k}", str(round(v, 2)))
        await asyncio.sleep(cfg.publish_interval_s)
