"""MQTT-Anbindung mit Home-Assistant-Discovery.

Home Assistant legt alle Entitäten automatisch an (MQTT-Integration + Broker, z. B. Mosquitto-Add-on):
  - Anlage: Leistungen, Ladestand, Überschuss, Zählerstände für das HA-Energie-Dashboard
  - je Gerät: alle Messwerte (Leistung, Energie, Temperatur, Ströme, ...), Online-Status,
    bei Wallbox/Heizstab/Schalter die Betriebsart (Auswahl) und die geplante Leistung
  - Steuerung: Betriebsarten PV/Speicher, feste Werte, externe Vorgaben (Zahlenfelder)

Topics (Präfix <p>, Standard "ems"):
  <p>/online                       1/0 (Last Will)
  <p>/ha/site, <p>/ha/device/<id>  Zustand als JSON (für die HA-Entitäten)
  <p>/ha/set/<schlüssel>           Vorgabe aus HA (Zahl; leer = löschen)
  <p>/ha/set/mode/<name>           Betriebsart / fester Wert aus HA
  <p>/ha/device/<id>/mode          Betriebsart Wallbox/Heizstab/Schalter
  <p>/ha/cmd/clear_external        alle externen Vorgaben löschen
Weiterhin (für eigene Automationen, Node-RED, ...):
  <p>/status, <p>/site/<wert>, <p>/device/<id>/<wert>
  <p>/set/<pv_limit_w|pv_limit_pct|export_limit_w|battery_power_w|grid_target_w>  (verfällt nach Timeout)
  <p>/set/mode/<name>
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import TYPE_CHECKING

from . import __version__
from .control.controller import EXTERNAL_KEYS

if TYPE_CHECKING:
    from .app import EmsApp

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------- Beschreibung der Werte
# Schlüssel -> (Name, Einheit, device_class, state_class, Kategorie)
POWER = ("W", "power", "measurement")
METRICS: dict[str, tuple] = {
    "pv_power": ("PV-Leistung", *POWER, None),
    "ac_power": ("AC-Leistung", *POWER, None),
    "grid_power": ("Netzleistung", *POWER, None),
    "power": ("Leistung", *POWER, None),
    "battery_power": ("Speicherleistung", *POWER, None),
    "battery_soc": ("Ladezustand", "%", "battery", "measurement", None),
    "temperature": ("Temperatur", "°C", "temperature", "measurement", None),
    "energy_total_wh": ("Zählerstand", "Wh", "energy", "total_increasing", None),
    "energy_import_wh": ("Zählerstand Bezug", "Wh", "energy", "total_increasing", None),
    "energy_export_wh": ("Zählerstand Einspeisung", "Wh", "energy", "total_increasing", None),
    "session_energy_wh": ("Ladung (Sitzung)", "Wh", "energy", "total_increasing", None),
    "battery_voltage": ("Speicher Spannung", "V", "voltage", "measurement", "diagnostic"),
    "battery_current": ("Speicher Strom", "A", "current", "measurement", "diagnostic"),
    "battery_temperature": ("Speicher Temperatur", "°C", "temperature", "measurement", None),
    "battery_soh": ("Speicher Gesundheit (SOH)", "%", None, "measurement", "diagnostic"),
    "battery_capacity_wh": ("Speicher Kapazität", "Wh", "energy_storage", "measurement", "diagnostic"),
    "battery_charge_wh": ("Speicher geladen gesamt", "Wh", "energy", "total_increasing", None),
    "battery_discharge_wh": ("Speicher entladen gesamt", "Wh", "energy", "total_increasing", None),
    "battery_cell_v_min": ("Zellspannung min.", "V", "voltage", "measurement", "diagnostic"),
    "battery_cell_v_max": ("Zellspannung max.", "V", "voltage", "measurement", "diagnostic"),
    "current_l1": ("Strom L1", "A", "current", "measurement", None),
    "current_l2": ("Strom L2", "A", "current", "measurement", None),
    "current_l3": ("Strom L3", "A", "current", "measurement", None),
    "voltage_l1": ("Spannung L1", "V", "voltage", "measurement", None),
    "voltage_l2": ("Spannung L2", "V", "voltage", "measurement", None),
    "voltage_l3": ("Spannung L3", "V", "voltage", "measurement", None),
    "power_l1": ("Leistung L1", *POWER, None),
    "power_l2": ("Leistung L2", *POWER, None),
    "power_l3": ("Leistung L3", *POWER, None),
    "frequency": ("Frequenz", "Hz", "frequency", "measurement", None),
    "reactive_power": ("Blindleistung", "var", "reactive_power", "measurement", None),
    "power_factor": ("Leistungsfaktor (cos φ)", None, "power_factor", "measurement", None),
    "max_current": ("Ladestrom", "A", "current", "measurement", None),
    "phases": ("Phasen", None, None, "measurement", None),
    "status": ("Status", None, None, None, "diagnostic"),
    "enabled": ("Freigegeben", None, None, None, "diagnostic"),
    "rated_power": ("Nennleistung", *POWER, "diagnostic"),
    "max_charge_w": ("max. Ladeleistung", *POWER, "diagnostic"),
    "max_discharge_w": ("max. Entladeleistung", *POWER, "diagnostic"),
}
SITE_VALUES = {
    "grid_power": "Netzleistung", "pv_power": "PV-Leistung", "battery_power": "Speicherleistung",
    "load_power": "Hausverbrauch", "ev_power": "Wallboxen", "heater_power": "Heizstäbe",
    "switch_power": "Schaltbare Verbraucher", "surplus_w": "PV-Überschuss für Verbraucher",
    "pv_limit_total_w": "PV-Grenze (Vorgabe)", "battery_total_w": "Speicher (Vorgabe)",
    "pv_surplus_w": "PV-Überschuss gesamt",
}
SITE_ENERGY = {
    "grid_import": "Energie Netzbezug", "grid_export": "Energie Einspeisung", "pv": "Energie PV-Erzeugung",
    "battery_charge": "Energie Speicher geladen", "battery_discharge": "Energie Speicher entladen",
    "home": "Energie Hausverbrauch", "ev": "Energie Wallboxen", "heater": "Energie Heizstäbe",
}
DEVICE_ENERGY = {
    "pv": "Energie Erzeugung (EMS)", "charge": "Energie geladen (EMS)", "discharge": "Energie entladen (EMS)",
    "import": "Energie Bezug (EMS)", "export": "Energie Einspeisung (EMS)", "in": "Energie Verbrauch (EMS)",
}

# Betriebsarten: interner Wert -> Anzeige in HA
PV_MODES = {"off": "Aus", "export_limit": "Einspeisebegrenzung", "fixed": "Feste Grenze", "external": "Externe Vorgabe"}
BATTERY_MODES = {"off": "Aus", "self_consumption": "Eigenverbrauch", "fixed": "Feste Leistung",
                 "external": "Externe Vorgabe"}
DEVICE_MODES = {
    "wallbox": {"off": "Aus", "pv": "PV", "minpv": "Min+PV", "now": "Sofort"},
    "heater": {"off": "Aus", "pv": "PV", "on": "Ein"},
    "heatpump": {"lock": "Sperre", "normal": "Normal", "pv": "PV", "on": "Anlauf"},
    "switch": {"off": "Aus", "on": "Ein", "pv": "PV", "manual": "Manuell", "threshold": "Schwellwert"},
}
# Zahlenfelder: Schlüssel -> (Name, min, max, Schritt)
MODE_NUMBERS = {
    "pv_fixed_limit_w": ("PV feste Grenze", 0, 1_000_000, 100),
    "battery_fixed_power_w": ("Speicher feste Leistung", -1_000_000, 1_000_000, 100),
    "grid_target_w": ("Ziel-Netzleistung", -100_000, 100_000, 10),
    "max_export_w": ("Einspeisegrenze", 0, 1_000_000, 100),
    "max_import_w": ("Bezugsgrenze", 0, 1_000_000, 100),
}
EXTERNAL_NUMBERS = {
    "pv_limit_w": ("Vorgabe PV-Grenze", 0, 1_000_000, 100, "W"),
    "pv_limit_pct": ("Vorgabe PV-Grenze %", 0, 100, 1, "%"),
    "export_limit_w": ("Vorgabe Einspeisegrenze", 0, 1_000_000, 100, "W"),
    "battery_power_w": ("Vorgabe Speicherleistung", -1_000_000, 1_000_000, 100, "W"),
    "grid_target_w": ("Vorgabe Ziel-Netzleistung", -100_000, 100_000, 10, "W"),
}


def _slug(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", s).strip("_").lower() or "x"


def _r(v, n=2):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float):
        return round(v, n)
    return v


def _mode_from(payload: str, table: dict[str, str]) -> str:
    """Akzeptiert internen Wert oder Anzeigenamen."""
    p = payload.strip()
    if p in table:
        return p
    for k, label in table.items():
        if label.lower() == p.lower():
            return k
    raise ValueError(f"unbekannte Betriebsart '{payload}' (erlaubt: {', '.join(table.values())})")


# ---------------------------------------------------------------------- Zustände (JSON)
def site_state(app: EmsApp) -> dict:
    st = app.ctrl.status()
    site = st["site"]
    totals = app.recorder.totals()
    ext = app.ctrl.external.to_dict(app.cfg.external.timeout_s)
    out = {k: _r(site.get(k)) for k in SITE_VALUES if k in site}
    out["battery_soc"] = _r(site.get("battery_soc"), 1)
    out["surplus_w"] = _r(st["flex"].get("surplus_w"))
    out["pv_surplus_w"] = _r(st["flex"].get("pv_surplus_w"))
    out["pv_limit_total_w"] = _r(st["targets"].get("pv_limit_total_w"))
    out["battery_total_w"] = _r(st["targets"].get("battery_total_w"))
    out["energy"] = {k: round(totals.get(f"site:{k}", 0.0) / 1000, 3) for k in SITE_ENERGY}
    m = st["modes"]
    out["modes"] = {**{k: _r(m.get(k)) for k in MODE_NUMBERS},
                    "pv_mode": PV_MODES.get(m["pv_mode"], m["pv_mode"]),
                    "battery_mode": BATTERY_MODES.get(m["battery_mode"], m["battery_mode"])}
    out["external"] = {k: (ext[k]["value"] if k in ext and ext[k]["valid"] else None) for k in EXTERNAL_KEYS}
    return out


def device_state(app: EmsApp, d) -> dict:
    totals = app.recorder.totals()
    vals = {k: _r(v) for k, v in d.state.values.items()}
    for m in d.cfg.sensors:
        if m not in vals:
            v = d.driver.last.get(m)
            vals[m] = _r(v) if isinstance(v, (int, float)) else None
    out = {"online": 1 if d.state.online else 0, "values": vals,
           "energy": {k: round(totals.get(f"dev:{d.series_id}:{k}", 0.0) / 1000, 3) for k in DEVICE_ENERGY}}
    if d.kind in DEVICE_MODES:
        flex = d.flex or {}
        mode = flex.get("mode") or getattr(_flex_cfg(d), "mode", None)
        out["mode"] = DEVICE_MODES[d.kind].get(mode, mode)
        out["planned_w"] = flex.get("planned_w")
        out["note"] = flex.get("note") or ""
    return out


def _flex_cfg(d):
    return {"wallbox": d.cfg.loadpoint, "heater": d.cfg.heater, "heatpump": d.cfg.heatpump,
            "switch": d.cfg.switch}.get(d.kind)


# ---------------------------------------------------------------------- Discovery
def discovery(app: EmsApp, instance: str) -> dict[str, dict]:
    """Alle Discovery-Konfigurationen: Topic -> Payload."""
    cfg = app.cfg.mqtt
    p, ha = cfg.topic_prefix.rstrip("/"), cfg.ha_prefix.rstrip("/")
    node = f"ems_{instance}"
    avail = [{"topic": f"{p}/online", "payload_available": "1", "payload_not_available": "0"}]
    main_dev = {"identifiers": [node], "name": f"EMS {app.cfg.site.name}".strip(), "manufacturer": "EMS",
                "model": "Energie-Management-System", "sw_version": __version__}
    out: dict[str, dict] = {}

    def add(component: str, obj: str, payload: dict, device: dict, availability=None) -> None:
        uid = f"{node}_{_slug(obj)}"
        # default_entity_id ersetzt das abgekündigte object_id (HA ab 2025.10; ältere Versionen ignorieren es)
        payload = {"unique_id": uid, "default_entity_id": f"{component}.{uid}", "has_entity_name": True,
                   "device": device,
                   "availability": availability or avail, "availability_mode": "all", **payload}
        out[f"{ha}/{component}/{node}/{_slug(obj)}/config"] = {k: v for k, v in payload.items() if v is not None}

    def sensor_meta(unit, dclass, sclass, cat):
        return {"unit_of_measurement": unit, "device_class": dclass, "state_class": sclass, "entity_category": cat}

    # --- Anlage
    st_site = f"{p}/ha/site"
    for k, name in SITE_VALUES.items():
        add("sensor", f"site_{k}", {"name": name, "state_topic": st_site,
                                     "value_template": f"{{{{ value_json.{k} }}}}", **sensor_meta(*POWER, None)},
            main_dev)
    add("sensor", "site_battery_soc", {"name": "Speicher-Ladestand", "state_topic": st_site,
                                       "value_template": "{{ value_json.battery_soc }}",
                                       **sensor_meta("%", "battery", "measurement", None)}, main_dev)
    for k, name in SITE_ENERGY.items():
        add("sensor", f"site_energy_{k}", {"name": name, "state_topic": st_site,
                                            "value_template": f"{{{{ value_json.energy.{k} }}}}",
                                            "suggested_display_precision": 2,
                                            **sensor_meta("kWh", "energy", "total_increasing", None)}, main_dev)
    for k, table in (("pv_mode", PV_MODES), ("battery_mode", BATTERY_MODES)):
        add("select", f"site_{k}", {"name": "PV-Regelung" if k == "pv_mode" else "Speicher-Regelung",
                                    "state_topic": st_site, "value_template": f"{{{{ value_json.modes.{k} }}}}",
                                    "command_topic": f"{p}/ha/set/mode/{k}", "options": list(table.values()),
                                    "entity_category": "config"}, main_dev)
    for k, (name, lo, hi, step) in MODE_NUMBERS.items():
        add("number", f"site_{k}", {"name": name, "state_topic": st_site,
                                    "value_template": f"{{{{ value_json.modes.{k} }}}}",
                                    "command_topic": f"{p}/ha/set/mode/{k}", "min": lo, "max": hi, "step": step,
                                    "mode": "box", "unit_of_measurement": "W", "device_class": "power",
                                    "entity_category": "config"}, main_dev)
    for k, (name, lo, hi, step, unit) in EXTERNAL_NUMBERS.items():
        add("number", f"ext_{k}", {"name": name, "state_topic": st_site,
                                   "value_template": f"{{{{ value_json.external.{k} }}}}",
                                   "command_topic": f"{p}/ha/set/{k}", "min": lo, "max": hi, "step": step,
                                   "mode": "box", "unit_of_measurement": unit,
                                   "device_class": "power" if unit == "W" else None}, main_dev)
    add("button", "ext_clear", {"name": "Externe Vorgaben löschen", "command_topic": f"{p}/ha/cmd/clear_external",
                                "payload_press": "1"}, main_dev)

    # --- Geräte (eindeutige IDs über series_id: ein Ersatzgerät übernimmt die HA-Entitäten)
    for d in app.devices:
        sid = d.series_id
        dev = {"identifiers": [f"{node}_{_slug(sid)}"], "name": d.name, "via_device": node,
               "manufacturer": d.driver.vendor or None, "model": d.driver.model or d.cfg.driver}
        dav = [*avail, {"topic": f"{p}/device/{d.id}/online", "payload_available": "1",
                        "payload_not_available": "0"}]
        st = f"{p}/ha/device/{d.id}"
        keys = [k for k in d.state.values if k in METRICS]
        for k in keys:
            name, unit, dclass, sclass, cat = METRICS[k]
            label = d.cfg.sensors[k].label if k in d.cfg.sensors and d.cfg.sensors[k].label else name
            add("sensor", f"{sid}_{k}", {"name": label, "state_topic": st,
                                          "value_template": f"{{{{ value_json['values']['{k}'] }}}}",
                                          **sensor_meta(unit, dclass, sclass, cat)}, dev, dav)
        for k, sc in d.cfg.sensors.items():          # zusätzliche Rohwerte, die im Assistenten gewählt wurden
            if k in keys:
                continue
            base = METRICS.get(k)
            unit = sc.unit or (base[1] if base else None)
            dclass = base[2] if base else {"°C": "temperature", "W": "power", "A": "current", "V": "voltage",
                                           "%": None, "Wh": "energy", "kWh": "energy", "Hz": "frequency"}.get(unit)
            sclass = (base[3] if base else None) or ("total_increasing" if dclass == "energy" else "measurement")
            add("sensor", f"{sid}_{k}", {"name": sc.label or (base[0] if base else k), "state_topic": st,
                                          "value_template": f"{{{{ value_json['values']['{k}'] }}}}",
                                          **sensor_meta(unit, dclass, sclass, None)}, dev, dav)
        if d.kind in ("inverter", "hybrid", "ems"):
            ekeys = ["pv"] + (["charge", "discharge"] if "battery_power" in d.state.values else [])
        elif d.kind == "meter":
            ekeys = ["import", "export"]
        else:
            ekeys = ["in"]
        for k in ekeys:
            add("sensor", f"{sid}_energy_{k}", {"name": DEVICE_ENERGY[k], "state_topic": st,
                                                 "value_template": f"{{{{ value_json.energy.{k} }}}}",
                                                 "suggested_display_precision": 2,
                                                 **sensor_meta("kWh", "energy", "total_increasing", None)}, dev, dav)
        add("binary_sensor", f"{sid}_online", {"name": "Verbindung", "state_topic": st,
                                                "value_template": "{{ value_json.online }}",
                                                "payload_on": "1", "payload_off": "0",
                                                "device_class": "connectivity", "entity_category": "diagnostic"},
            dev, avail)
        if d.kind in DEVICE_MODES:
            add("select", f"{sid}_mode", {"name": "Betriebsart", "state_topic": st,
                                          "value_template": "{{ value_json.mode }}",
                                          "command_topic": f"{p}/ha/device/{d.id}/mode",
                                          "options": list(DEVICE_MODES[d.kind].values())}, dev, avail)
            add("sensor", f"{sid}_planned", {"name": "Geplante Leistung", "state_topic": st,
                                             "value_template": "{{ value_json.planned_w }}",
                                             **sensor_meta(*POWER, None)}, dev, dav)
            add("sensor", f"{sid}_note", {"name": "Regelstatus", "state_topic": st,
                                          "value_template": "{{ value_json.note }}", "icon": "mdi:information-outline",
                                          "entity_category": "diagnostic"}, dev, dav)
    return out


# ---------------------------------------------------------------------- Brücke
class MqttBridge:
    def __init__(self, app: EmsApp):
        self.app = app
        self.connected = False
        self.last_error: str | None = None
        self._configs: dict[str, str] = {}
        self._force = True

    @property
    def cfg(self):
        return self.app.cfg.mqtt

    def info(self) -> dict:
        return {"enabled": self.cfg.enabled, "connected": self.connected, "error": self.last_error,
                "ha_entities": len(self._configs)}

    def _instance(self) -> str:
        iid = self.app.db.get_meta("instance_id")
        if not iid:
            iid = uuid.uuid4().hex[:8]
            self.app.db.set_meta("instance_id", iid)
        return iid

    async def run(self) -> None:
        import aiomqtt

        cfg = self.cfg
        p = cfg.topic_prefix.rstrip("/")
        while True:
            try:
                async with aiomqtt.Client(cfg.host, cfg.port, username=cfg.username or None,
                                          password=cfg.password or None, identifier=f"ems-{self._instance()}",
                                          will=aiomqtt.Will(f"{p}/online", "0", retain=True)) as client:
                    log.info("MQTT verbunden: %s:%s", cfg.host, cfg.port)
                    self.connected, self.last_error, self._force = True, None, True
                    await client.publish(f"{p}/online", "1", retain=True)
                    await client.subscribe(f"{p}/set/#")
                    await client.subscribe(f"{p}/ha/set/#")
                    await client.subscribe(f"{p}/ha/device/+/mode")
                    await client.subscribe(f"{p}/ha/cmd/#")
                    await client.subscribe(f"{cfg.ha_prefix.rstrip('/')}/status")
                    pub = asyncio.create_task(self._publisher(client, p))
                    try:
                        async for msg in client.messages:
                            payload = msg.payload.decode(errors="ignore").strip() if msg.payload else ""
                            await self.handle(str(msg.topic), payload)
                            if str(msg.topic).startswith(f"{p}/ha/") or str(msg.topic).startswith(f"{p}/set/"):
                                await self._publish_state(client, p)   # Rückmeldung sofort
                    finally:
                        pub.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected, self.last_error = False, str(exc)
                log.warning("MQTT-Fehler: %s – neuer Versuch in 10 s", exc)
                await asyncio.sleep(10)
            finally:
                self.connected = False

    # ---------------------------------------------------------------- Empfang
    async def handle(self, topic: str, payload: str) -> None:
        app, cfg = self.app, self.cfg
        p = cfg.topic_prefix.rstrip("/")
        ctrl = app.ctrl
        try:
            if topic == f"{cfg.ha_prefix.rstrip('/')}/status":
                if payload == "online":
                    self._force = True               # HA neu gestartet: Discovery erneut senden
                return
            if topic.startswith(f"{p}/set/"):
                key = topic[len(p) + 5:]
                if key in EXTERNAL_KEYS:
                    ctrl.external.set(key, float(payload) if payload else None, "mqtt")
                elif key.startswith("mode/"):
                    self._set_mode(key[5:], payload)
                else:
                    log.debug("Unbekanntes MQTT-Topic %s", topic)
                return
            if topic.startswith(f"{p}/ha/set/"):
                key = topic[len(p) + 8:]
                if key in EXTERNAL_KEYS:
                    val = float(payload) if payload not in ("", "None", "unknown") else None
                    ctrl.external.set(key, val, "homeassistant")
                    if val is not None and not cfg.ha_setpoints_expire:
                        ctrl.external.pin(key)
                elif key.startswith("mode/"):
                    self._set_mode(key[5:], payload)
                return
            m = re.fullmatch(re.escape(p) + r"/ha/device/([^/]+)/mode", topic)
            if m:
                dev = next((d for d in app.devices if d.id == m.group(1)), None)
                if dev is None or dev.kind not in DEVICE_MODES:
                    raise ValueError(f"Gerät {m.group(1)} hat keine Betriebsart")
                await app.set_device_mode(dev.id, _mode_from(payload, DEVICE_MODES[dev.kind]))
                return
            if topic == f"{p}/ha/cmd/clear_external":
                ctrl.external.clear()
                log.info("Externe Vorgaben gelöscht (Home Assistant)")
        except Exception as exc:
            log.warning("Ungültige MQTT-Vorgabe %s=%r: %s", topic, payload, exc)

    def _set_mode(self, name: str, payload: str) -> None:
        if name == "pv_mode":
            val: object = _mode_from(payload, PV_MODES)
        elif name == "battery_mode":
            val = _mode_from(payload, BATTERY_MODES)
        elif name in MODE_NUMBERS:
            val = float(payload) if payload not in ("", "None") else None
            if val is None and name not in ("max_export_w", "max_import_w"):
                raise ValueError("Wert fehlt")
        else:
            raise ValueError(f"unbekannte Einstellung {name}")
        if val is None:
            setattr(self.app.cfg.site, name, None)
        else:
            self.app.ctrl.update_modes(**{name: val})
        self.app.persist_modes()

    # ---------------------------------------------------------------- Senden
    async def _publisher(self, client, p: str) -> None:
        while True:
            try:
                await self._publish_discovery(client)
                await self._publish_state(client, p)
                await self._publish_legacy(client, p)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("MQTT: Senden fehlgeschlagen")
            await asyncio.sleep(max(1.0, self.cfg.publish_interval_s))

    async def _publish_discovery(self, client) -> None:
        db = self.app.db
        old = set(json.loads(db.get_meta("ha_topics") or "[]"))
        want = discovery(self.app, self._instance()) if self.cfg.ha_discovery else {}
        enc = {t: json.dumps(v, ensure_ascii=False, sort_keys=True) for t, v in want.items()}
        changed = [t for t, v in enc.items() if self._force or self._configs.get(t) != v]
        removed = (old | set(self._configs)) - set(enc)
        for t in changed:
            await client.publish(t, enc[t], retain=True)
        for t in removed:
            await client.publish(t, "", retain=True)        # Entität in HA entfernen
        if changed or removed or self._force:
            self._configs = enc
            db.set_meta("ha_topics", json.dumps(sorted(enc)))
            if changed or removed:
                log.info("Home Assistant Discovery: %d Entitäten gesendet, %d entfernt", len(changed), len(removed))
            self._force = False
            if changed:
                await asyncio.sleep(0.5)                     # HA erst Entitäten anlegen lassen

    async def _publish_state(self, client, p: str) -> None:
        await client.publish(f"{p}/ha/site", json.dumps(site_state(self.app), default=str), retain=True)
        for d in self.app.devices:
            await client.publish(f"{p}/device/{d.id}/online", "1" if d.state.online else "0", retain=True)
            await client.publish(f"{p}/ha/device/{d.id}", json.dumps(device_state(self.app, d), default=str),
                                 retain=True)

    async def _publish_legacy(self, client, p: str) -> None:
        st = self.app.ctrl.status()
        await client.publish(f"{p}/status", json.dumps(st, default=str))
        for k, v in st["site"].items():
            if v is not None:
                await client.publish(f"{p}/site/{k}", str(_r(v)))
        for d in st["devices"]:
            for k, v in d["values"].items():
                if v is not None:
                    await client.publish(f"{p}/device/{d['id']}/{k}", str(_r(v)))
