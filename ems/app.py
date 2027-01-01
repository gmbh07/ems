"""Anwendungskern: verbindet Datenbank, Geräte, Regelung, Aufzeichnung, Alarme und Demo-Simulator.

Geräte und Einstellungen liegen in der Datenbank und können zur Laufzeit geändert werden
(ohne Neustart). Die Regelung wird dafür kurz zwischen zwei Zyklen angehalten.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import ValidationError

from . import assign, dbguard, required
from .auth import Auth
from .config import SETTINGS_SECTIONS, Config, DeviceConfig
from .control.controller import Controller
from .db import Database
from .eco_cache import EconomyCache
from .device import Device
from .discovery import Discovery
from .drivers import create_driver
from .modbus import ConnectionPool
from .notify import Alerts, Notifier
from .recorder import Recorder

log = logging.getLogger(__name__)

# Fahrzeug-Geräte der Demo-Anlage (eingebauter Simulator auf 127.0.0.1)
DEMO_DEVICES = [
    {"id": "demo_pv", "name": "PV-Wechselrichter (Demo)", "driver": "sunspec", "unit_id": 1},
    {"id": "demo_hybrid", "name": "Hybrid-WR mit Speicher (Demo)", "driver": "sim_hybrid", "unit_id": 2,
     "battery": {"min_soc": 5, "max_soc": 95, "capacity_wh": 10000}},
    {"id": "demo_grid", "name": "Netzzähler (Demo)", "driver": "eastron_sdm630", "unit_id": 3,
     "meter": {"role": "grid"}},
    {"id": "demo_garage", "name": "Unterverteilung Garage (Demo)", "driver": "siemens_pac2200", "unit_id": 6,
     "meter": {"role": "sub", "limit_a": 25}},
    {"id": "demo_wallbox", "name": "Wallbox (Demo)", "driver": "sim_wallbox", "unit_id": 4,
     "parent_meter": "demo_garage",
     "loadpoint": {"mode": "pv", "phases": 3, "phase_switching": True, "enable_delay_s": 20,
                   "disable_delay_s": 60}},
    {"id": "demo_heater", "name": "Heizstab Warmwasser (Demo)", "driver": "fronius_ohmpilot", "unit_id": 5,
     "parent_meter": "demo_garage", "heater": {"mode": "pv", "max_power_w": 3500, "max_temp_c": 75},
     "sensors": {"temperature": {"label": "Wassertemperatur", "unit": "°C", "dashboard": True}}},
]

GUARD_START_S = 600.0            # erste Sicherung erst nach dem Hochlauf

_RUNTIME_KEYS = ("driver", "host", "port", "unit_id", "timeout_s", "request_delay_ms", "options", "enabled", "kind")


class EmsApp:
    def __init__(self, boot: Config, boot_raw: dict | None = None):
        self.boot = boot
        self.boot_raw = boot_raw or {}
        from .modbus_scan import custom_dir
        self.custom_profile_dir = custom_dir(boot.database)
        self.db = Database(boot.database)
        self.auth = Auth(self.db)
        self.pool = ConnectionPool()
        self.lost_settings: list[str] = []           # Abschnitte, die beim Start nicht gültig waren (Standardwerte)
        self.cfg = self._load_settings()
        self.devices: list[Device] = []
        self.errors: dict[str, str] = {}
        self.ctrl = Controller(self.cfg, self.devices)
        self.notifier = Notifier(self.cfg.notify, self.cfg.site.name)
        self.alerts = Alerts(self.db, self.notifier, lambda: self.cfg.notify)
        self.recorder = Recorder(self.db, self.cfg.system.history_days)
        self.ctrl.hooks += [self._remember_hook, self.recorder.hook, self.alerts.hook]
        self._setpoints: dict[str, list[str]] = json.loads(self.db.get_meta("active_setpoints") or "{}")
        self._setpoints_at = 0.0
        self._stage = json.loads(self.db.get_meta("grid_operator_stage") or "null")
        if self._stage is not None and self.cfg.grid_operator.enabled:
            self.ctrl.gridop.restore(self._stage)
        self.ctrl.gridop.on_change = self._grid_operator_changed
        self.ctrl.on_grid_violation = self._grid_operator_violation
        self.ctrl.on_island = self._island_changed
        self.ctrl.on_self_charge = self._battery_self_charge
        self._self_charge_at: dict[str, float] = {}
        from .modbus_scan import ModbusScanner
        self.discovery = Discovery(self.profile_dirs, self.db)
        self.scanner = ModbusScanner(lambda host, port: self.pool._conns.get((host, port)))
        from .market import MarketService
        from .prices import PriceService
        self.prices = PriceService(self.db, lambda: self.cfg.prices, lambda: self.cfg.site.timezone)
        self.market = MarketService(self.db, lambda: self.cfg.economy, lambda: self.cfg.site.timezone)
        from .egaustria import EgAustriaService

        async def save_communities(comms):
            await self.set_settings("economy", {**self.cfg.economy.model_dump(), "communities": comms})
        self.egaustria = EgAustriaService(self.db, lambda: self.cfg.economy, lambda: self.cfg.site.timezone,
                                          save_communities)
        from .eginfo import EgInfoService
        self.eginfo = EgInfoService(self.db, lambda: self.cfg.economy, lambda: self.cfg.site.timezone, save_communities)
        from . import documents as _docs                 # Abrechnungen aus den Portalen ins Belegarchiv

        def archive_eeg(data, items, filename, community, number, source):
            return _docs.archive_eeg(self.db, data, items, filename, community, number, source)
        self.egaustria.archive = self.eginfo.archive = archive_eeg
        from .smart1 import Smart1Service
        self.smart1 = Smart1Service(self.db, lambda: self.cfg.site.timezone)
        from .forecast import ForecastService
        self.forecast = ForecastService(self.db, lambda: self.cfg.forecast, lambda: self.cfg.site.timezone)
        self.ctrl.forecast = self.forecast
        from .https import HttpsServer
        self.https = HttpsServer(Path(boot.database).resolve().parent / "tls", lambda: self.cfg.web, boot.api, self.alerts.event)
        from .updater import Updater
        self.updater = Updater()
        self.started_at = time.time()
        self._tasks: list[asyncio.Task] = []
        self._reserve_wake = asyncio.Event()
        self._mqtt_task: asyncio.Task | None = None
        from .mqtt import MqttBridge
        self.mqtt = MqttBridge(self)
        from .logic import LogicEngine
        from .modbus_server import ModbusRelay
        self.modbus_server = ModbusRelay(self)
        from .loxone import LoxoneBridge
        self.loxone = LoxoneBridge(self)
        self.logic = LogicEngine(self)
        self.ctrl.logic = self.logic
        from .ocpp import SERVER as OCPP
        from .vehicles import VehicleManager
        self.vehicles = VehicleManager(self)
        self.ctrl.flex_ctl.overrides = self.vehicles.overrides
        from .gridfees import GridFeeService
        self.gridfees = GridFeeService(self.db, lambda: self.cfg.grid_fees, lambda: self.cfg.site.timezone)
        self.economy = EconomyCache(self)
        self.prices.grid_fn = self.gridfees.kwh_ct
        self.gridfees.communities_fn = lambda: self.cfg.economy.communities
        self.gridfees.auto_included = lambda: (self.cfg.prices.grid_import.grid_auto or any(
            p.grid_auto for p in self.cfg.economy.import_tariffs))
        self.ctrl.quarter.on_complete = self._quarter_done
        self.ctrl.hooks.append(self.vehicles.hook)
        OCPP.authorize = lambda token, typ, cp_id: self.vehicles.authorize(token, typ, self._cp_name(cp_id))
        OCPP.require_card = lambda: self.vehicles.settings.get("auth_mode") == "list"
        self._demo = None            # (server, physics-task, plant)
        self._s1_config = None       # zuletzt eingelesene smart1-Konfiguration (Übernahme-Vorschläge)

    def _quarter_done(self, ts: int, import_kw: float, home_kw: float, covered: float) -> None:
        """Abgeschlossene Viertelstunde in die Statistik (Netzentgelt: höchste Viertelstunde je Monat)."""
        from .gridfees import Q15_HOME, Q15_IMPORT
        rows = [(Q15_IMPORT, ts, import_kw, import_kw, import_kw), (Q15_HOME, ts, home_kw, home_kw, home_kw)]
        try:
            self.db._pool.submit(self.db.executemany, "INSERT OR REPLACE INTO series(key,ts,avg,min,max) "
                                 "VALUES(?,?,?,?,?)", rows)
        except RuntimeError:
            self.db.executemany("INSERT OR REPLACE INTO series(key,ts,avg,min,max) VALUES(?,?,?,?,?)", rows)

    def _load_month_peak(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from .gridfees import Q15_IMPORT
        try:
            tz = ZoneInfo(self.cfg.site.timezone)
        except Exception:
            tz = None
        now = datetime.now(tz)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        r = self.db.one("SELECT ts, avg FROM series WHERE key=? AND ts>=? ORDER BY avg DESC LIMIT 1",
                        (Q15_IMPORT, int(start)))
        self.ctrl.quarter.set_peak(now.strftime("%Y-%m"), r["avg"] if r else 0.0, r["ts"] if r else None)

    async def _gridfee_loop(self) -> None:
        await asyncio.sleep(60)
        while True:
            if self.cfg.grid_fees.enabled and self.cfg.grid_fees.auto_update:
                await self.gridfees.refresh()
            await asyncio.sleep(86400)

    def _cp_name(self, cp_id: str) -> str:
        d = next((d for d in self.devices if getattr(d.driver, "cp_id", None) == cp_id),
                 None)
        return d.name if d else cp_id

    @property
    def profile_dirs(self) -> list[str]:
        # eigene Profile aus dem Modbus-Scanner (Präfix „eigen_“, überdecken nie mitgelieferte)
        return [*self.boot.profile_dirs, str(self.custom_profile_dir)]

    # ------------------------------------------------------------------ Einstellungen
    def _load_settings(self) -> Config:
        stored = self.db.get_settings()
        data = {}
        for section in SETTINGS_SECTIONS:
            if section in stored:
                data[section] = stored[section]
        base = {"api": self.boot.api.model_dump(), "database": self.boot.database, "profile_dirs": self.boot.profile_dirs}
        try:
            return Config.model_validate({**data, **base})
        except ValidationError as exc:               # z. B. gerettete Datenbank: Rest übernehmen statt nicht zu starten
            log.error("Gespeicherte Einstellungen unvollständig: %s", exc.errors()[0]["msg"])
        good: dict = {}
        for section, value in data.items():
            try:
                Config.model_validate({**good, section: value, **base})
                good[section] = value
            except ValidationError:
                self.lost_settings.append(section)
        return Config.model_validate({**good, **base})

    # ------------------------------------------------------------------ Netzbetreibervorgaben
    @staticmethod
    def _grid_text(st: dict | None) -> str:
        if st is None or st.get("free"):
            return "keine Einschränkung" + (f" ({st['label']})" if st else "")
        parts = []
        if st.get("limit_w") is not None:
            what = "Einspeisung" if st["target"] == "feed_in" else "Erzeugung"
            pct = f"{st['pct']:.0f} % = " if st.get("pct") is not None else ""
            parts.append(f"{what} höchstens {pct}{st['limit_w'] / 1000:.2f} kW")
        if st.get("import_w") is not None:
            parts.append(f"Bezug höchstens {st['import_w'] / 1000:.2f} kW")
        if st.get("block_loads"):
            parts.append("steuerbare Verbraucher gesperrt")
        if st.get("no_rated"):
            parts.append(f"{st['pct']:.0f} % (Anlagenleistung unbekannt)")
        return f"{st['label']}: " + ", ".join(parts)

    def _grid_operator_changed(self, old: dict | None, new: dict | None, reason: str) -> None:
        level = "info" if new is None or new.get("free") else "warning"
        self.alerts.event(level, "Netzbetreibervorgabe: " + self._grid_text(new),
                          f"vorher {self._grid_text(old)} · Auslöser: {reason}", notify=level != "info")

    def _island_changed(self, names: list[str] | None) -> None:
        if names is not None:
            who = (f"{' und '.join(names)} {'versorgen' if len(names) > 1 else 'versorgt'} das Haus ohne Netz." if names
                   else "Das Netz fehlt, derzeit gibt kein Wechselrichter Leistung ab.")
            self.alerts.event("warning", "Stromausfall: Inselbetrieb",
                              f"{who} PV-Begrenzung und Speichervorgabe sind "
                              "freigegeben, " + ("Wallboxen und Heizstäbe sind abgeschaltet."
                                                 if self.cfg.site.island_shed_loads else "Überschussladen ist aus."))
        else:
            self.alerts.event("info", "Inselbetrieb beendet", "Die Regelung läuft wieder normal.")

    def _battery_self_charge(self, d, power: float) -> None:
        if time.monotonic() - self._self_charge_at.get(d.id, -1e9) < 6 * 3600:      # höchstens alle 6 Stunden melden
            return
        self._self_charge_at[d.id] = time.monotonic()
        soc, low = d.v("battery_soc"), d.cfg.battery.min_soc
        self.alerts.event("warning", f"{d.name} lädt von selbst aus dem Netz",
                          f"{power / 1000:.1f} kW".replace(".", ",") + (f" bei {soc:.0f} % Ladestand" if soc is not None else "")
                          + ". Das EMS hat das nicht vorgegeben" + (
                              f", meist ist es der Tiefentladeschutz des Geräts. Abhilfe: „Speicher nicht entladen unter“ höher stellen, z. B. auf {low + 5:.0f} % "
                              "(Geräte → Bearbeiten)." if soc is not None and soc < low + 10 else "."), d.id)

    def _grid_operator_violation(self, st: dict, measured: float | None) -> None:
        what = "Einspeisung" if st["target"] == "feed_in" else "Erzeugung"
        self.alerts.event("error", "Netzbetreibervorgabe wird nicht eingehalten",
                          f"{what} {(measured or 0) / 1000:.2f} kW, erlaubt {st['limit_w'] / 1000:.2f} kW "
                          f"({st['label']}). Steuerbare Wechselrichter und deren Regelung prüfen.")

    def _remember_hook(self, ctrl, dt: float) -> None:
        """Für die Zeit nach einem Absturz oder Stromausfall merken, welche Geräte eine Vorgabe des EMS halten und welche
        Stufe des Netzbetreibers gilt. Neue Vorgaben gleich, freigegebene höchstens einmal je Minute (wenig Schreiben)."""
        now = {d.id: names for d in self.devices if (names := d.active_setpoints)}
        if now != self._setpoints:
            new = any(set(v) - set(self._setpoints.get(k, ())) for k, v in now.items())
            if new or time.monotonic() - self._setpoints_at >= 60:
                self.db.set_meta("active_setpoints", json.dumps(now))
                if new:
                    self.db.sync()
                self._setpoints, self._setpoints_at = now, time.monotonic()
        if ctrl.gridop.saved_stage != self._stage:
            self._stage = ctrl.gridop.saved_stage
            self.db.set_meta("grid_operator_stage", json.dumps(self._stage))
            self.db.sync()

    def settings(self) -> dict:
        return {s: getattr(self.cfg, s).model_dump() for s in SETTINGS_SECTIONS}

    async def set_settings(self, section: str, data: dict) -> dict:
        if section not in SETTINGS_SECTIONS:
            raise KeyError(section)
        if section == "system":
            data = {**data, "api_key": None}                 # API-Keys liegen in einer eigenen Tabelle
        model = SETTINGS_SECTIONS[section].model_validate(data)
        # Gesamtkonfiguration prüfen (z. B. Einspeisebegrenzung braucht eine Grenze)
        Config.model_validate({**self.settings(), section: model.model_dump()})
        old = getattr(self.cfg, section)
        if section == "system" and model.demo != old.demo:
            await self.set_demo(model.demo, save=False)
        self.db.set_setting(section, model.model_dump())     # zuerst speichern: scheitert es, gilt weiter das Bisherige
        setattr(self.cfg, section, model)
        if section == "notify":
            self.notifier.cfg = model
        if section == "site":
            self.notifier.site_name = model.name
        if section == "system":
            self.recorder.history_days = model.history_days
        if section == "web":
            self.https.changed.set()
        if section == "mqtt":
            self._restart_mqtt()
        if section == "economy" and (old.import_tariffs != model.import_tariffs or
                                     old.export_tariffs != model.export_tariffs or old.market_url != model.market_url):
            self._tasks.append(asyncio.create_task(self.market.check_all()))   # neue Online-Tarife gleich laden
        if section == "forecast" and model != old:
            self.forecast.wake()                         # Prognose mit neuem Standort/Flächen gleich laden
        if section == "prices":
            for k in ("grid_import", "grid_export"):     # geänderte Quelle gleich übernehmen
                self._tasks.append(asyncio.create_task(self.prices.check(k)))
        log.info("Einstellungen '%s' gespeichert", section)
        return model.model_dump()

    def persist_modes(self) -> None:
        """Nach Laufzeitänderungen der Betriebsarten (REST/MQTT/Oberfläche) dauerhaft speichern."""
        for s in ("site", "pv_control", "battery_control"):
            self.db.set_setting(s, getattr(self.cfg, s).model_dump())

    # ------------------------------------------------------------------ Start / Stopp
    async def start(self) -> None:
        if self.db.get_meta("initialized") is None:
            self._first_start_import()
        self._migrate_driver_ids()
        if self.cfg.system.api_key:                          # früher gab es nur einen API-Key in den Einstellungen
            self.auth.adopt_key(self.cfg.system.api_key)
            await self.set_settings("system", self.cfg.system.model_dump())
        for row in self.db.list_devices():
            self._spawn(row)
        if self.cfg.system.demo:
            await self.set_demo(True, save=False)
        elif any(r["demo"] for r in self.db.list_devices(include_deleted=True)):
            await self.set_demo(False, save=False)    # z. B. nach "ems demo off"
        self._load_month_peak()
        self._tasks.append(asyncio.create_task(self.ctrl.run(), name="controller"))
        self._tasks.append(asyncio.create_task(self._gridfee_loop(), name="gridfees"))
        self._tasks.append(asyncio.create_task(self.prices.run(), name="prices"))
        self._tasks.append(asyncio.create_task(self.market.run(), name="market"))
        self._tasks.append(asyncio.create_task(self.egaustria.run(), name="egaustria"))
        self._tasks.append(asyncio.create_task(self.eginfo.run(), name="eginfo"))
        self._tasks.append(asyncio.create_task(self.smart1.run(), name="smart1"))
        self._tasks.append(asyncio.create_task(self.forecast.run(), name="forecast"))
        self._tasks.append(asyncio.create_task(self.modbus_server.run(), name="modbus_server"))
        self._tasks.append(asyncio.create_task(self.loxone.run(), name="loxone"))
        self._tasks.append(asyncio.create_task(self.economy.run(), name="economy"))
        self._tasks.append(asyncio.create_task(self._reserve_loop(), name="backup_reserve"))
        self._tasks.append(asyncio.create_task(self._submeter_loop(), name="submeter_sign"))
        self._tasks.append(asyncio.create_task(self._guard_loop(), name="db_guard"))
        self._restart_mqtt()
        for d in self.devices:
            if not d.driver.verified and not d.cfg.values_confirmed:
                log.warning("Gerät %s nutzt Profil '%s', das noch nicht an einem echten Gerät verifiziert ist.",
                            d.id, d.cfg.driver)
        self.alerts.event("info", "EMS gestartet", f"{len(self.devices)} Geräte", notify=False)
        if self.lost_settings:
            self.alerts.event("error", "Einstellungen prüfen", "Diese gespeicherten Einstellungen sind ungültig, es gelten die "
                              f"Standardwerte: {', '.join(self.lost_settings)}. Bitte unter Einstellungen bzw. Regelung neu setzen.")

    def _migrate_driver_ids(self) -> None:
        """Umbenannte Registerkarten: frühere Treiber-ID mit Präfix (z. B. "<präfix>_solax") auf die neue ID
        ohne Präfix umstellen, wenn es die alte Karte nicht mehr gibt."""
        from .drivers import catalog
        known = {e["id"] for e in catalog(self.profile_dirs)}
        for row in self.db.list_devices(include_deleted=True):
            drv = str(row["config"].get("driver") or "")
            base, _, alias = drv.partition("@")
            if drv in known or base in known or "_" not in base:
                continue
            new = base.split("_", 1)[1] + (f"@{alias}" if alias else "")
            if new.split("@")[0] in known:
                self.db.update_device(row["id"], {**row["config"], "driver": new})
                log.info("Gerät %s: Treiber %s → %s umgestellt", row["id"], drv, new)

    async def stop(self) -> None:
        await self.ctrl.stop()
        for t in [*self._tasks, *([self._mqtt_task] if self._mqtt_task else [])]:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.modbus_server.stop()
        self.logic.save_state(force=True)
        self._setpoints_at = -1e9
        self._remember_hook(self.ctrl, 0.0)
        self.recorder.flush(series=True)
        for d in self.devices:
            await d.close()
        await self.pool.close_all()
        await self._stop_sim()
        self.db.close()

    def _restart_mqtt(self) -> None:
        if self._mqtt_task:
            self._mqtt_task.cancel()
            self._mqtt_task = None
        if self.cfg.mqtt.enabled:
            self._mqtt_task = asyncio.create_task(self.mqtt.run(), name="mqtt")

    def _first_start_import(self) -> None:
        """Erster Start: Einstellungen und Geräte aus einer vorhandenen config.yaml übernehmen."""
        raw = self.boot_raw
        for section in SETTINGS_SECTIONS:
            if section in raw:
                model = getattr(self.boot, section)
                self.db.set_setting(section, model.model_dump())
        for dc in self.boot.devices:
            if not self.db.get_device(dc.id):
                self.db.add_device(dc.model_dump(exclude_none=True))
        if self.boot.devices:
            log.info("%d Geräte aus der Konfigurationsdatei übernommen", len(self.boot.devices))
        self.db.set_meta("initialized", time.time())
        new = self._load_settings()
        for section in SETTINGS_SECTIONS:       # Objekt behalten (Regelung hält eine Referenz)
            setattr(self.cfg, section, getattr(new, section))
        self.notifier.cfg = self.cfg.notify
        self.notifier.site_name = self.cfg.site.name

    # ------------------------------------------------------------------ Geräte
    def _spawn(self, row: dict) -> Device | None:
        try:
            dc = DeviceConfig.model_validate(row["config"])
        except ValidationError as exc:
            self.errors[row["id"]] = f"Ungültige Konfiguration: {exc.errors()[0]['msg']}"
            return None
        if not dc.enabled:
            self.errors.pop(dc.id, None)
            return None
        try:
            drv = create_driver(dc, self.pool, self.profile_dirs)
        except Exception as exc:
            self.errors[dc.id] = f"Treiber kann nicht erstellt werden: {exc}"
            log.error("Gerät %s: %s", dc.id, exc)
            return None
        self.errors.pop(dc.id, None)
        dev = Device(dc, drv, row["series_id"])
        dev.adopt_setpoints(self._setpoints.get(dc.id, ()))
        if dc.battery.backup_auto:
            dev.reserve_advice = (self._reserve_state(dc.id) or {}).get("soc")
        self.devices.append(dev)
        return dev

    def _runtime(self, dev_id: str) -> Device | None:
        return next((d for d in self.devices if d.id == dev_id), None)

    async def _remove_runtime(self, dev_id: str) -> None:
        d = self._runtime(dev_id)
        if d:
            await d.release_all()
            await d.close()
            self.devices.remove(d)
            self.ctrl.flex_ctl.state.pop(dev_id, None)

    def validate_device(self, data: dict, dev_id: str) -> DeviceConfig:
        data = {k: v for k, v in data.items() if k not in ("id",)}
        heater = data.get("heater")
        if isinstance(heater, dict) and "max_power_w" in heater and not heater["max_power_w"]:
            # leer = fehlt (Pflichtangabe), nicht Standardwert; bei Relaisstufen ergibt sie sich aus der Summe
            try:
                data["heater"] = {**heater, "max_power_w": sum(float(w) for w in heater.get("stages_w") or [])}
            except (TypeError, ValueError):
                raise ValueError("Leistungsstufen: bitte Zahlen in Watt eingeben")
        if not str(data.get("host") or "").strip():
            raise ValueError("Bitte IP-Adresse bzw. Hostnamen angeben")
        dc = DeviceConfig.model_validate({**data, "id": dev_id})
        for ref in (dc.parent_meter,):
            if ref and ref == dev_id:
                raise ValueError("Ein Gerät kann nicht hinter sich selbst hängen")
        create_driver(dc, ConnectionPool(), self.profile_dirs)   # Treiber/Profil vorhanden?
        return dc

    async def add_device(self, data: dict, replace_id: str | None = None) -> str:
        dev_id = self.db.new_id()
        # Heizstab: Ohne Angabe keine Leistung annehmen, sondern als fehlende Pflichtangabe führen
        data = {**data, "heater": {"max_power_w": None, **(data.get("heater") or {})}}
        dc = self.validate_device(data, dev_id)
        dc.values_confirmed = False          # neues Gerät: Werte erst prüfen lassen
        # Jedes neue Gerät (auch ein Ersatzgerät) startet als „Nur Monitoring“ ohne Regelung – unabhängig von der
        # Anfrage. Erst nach Prüfung von Werten und Verbindung: Energiefluss, dann Regelung freigeben.
        dc.function = "monitor"
        dc.control.active = False
        dc.points = {}                       # Datenpunkte gehören zum Gerät: neu zuordnen (Geräte → Zuordnung)
        series_id = dev_id
        async with self.ctrl.lock:
            if replace_id:
                old = self.db.get_device(replace_id)
                if not old or old["deleted_at"]:
                    raise ValueError("Zu ersetzendes Gerät nicht gefunden")
                series_id = old["series_id"]     # Statistik läuft nahtlos weiter
                await self._remove_runtime(replace_id)
                self.db.delete_device(replace_id)
                # Bezüge anderer Geräte auf das alte Gerät übernehmen
                for r in self.db.list_devices():
                    if r["config"].get("parent_meter") == replace_id:
                        self.db.update_device(r["id"], {**r["config"], "parent_meter": dev_id})
                        rt = self._runtime(r["id"])
                        if rt:
                            rt.cfg.parent_meter = dev_id
                self._replace_pv_exclude(replace_id, dev_id)
            self.db.add_device(dc.model_dump(exclude_none=True), series_id)
            self._spawn(self.db.get_device(dev_id))
        old_name = f" (ersetzt {replace_id})" if replace_id else ""
        self.alerts.event("info", f"Gerät hinzugefügt: {dc.name or dev_id}{old_name}", "", dev_id, notify=False)
        return dev_id

    def _replace_pv_exclude(self, old: str, new: str | None) -> None:
        """Verweise „nicht in der PV-Summe enthalten“ auf das Ersatzgerät umhängen bzw. entfernen."""
        for r in self.db.list_devices():
            ex = r["config"].get("pv_excludes") or []
            if old in ex:
                ex = [new if x == old else x for x in ex if new or x != old]
                self.db.update_device(r["id"], {**r["config"], "pv_excludes": ex})
                rt = self._runtime(r["id"])
                if rt:
                    rt.cfg.pv_excludes = ex

    async def update_device(self, dev_id: str, data: dict) -> None:
        row = self.db.get_device(dev_id)
        if not row or row["deleted_at"]:
            raise KeyError(dev_id)
        dc = self.validate_device(data, dev_id)
        if dc.driver != row["config"].get("driver"):
            dc.values_confirmed = False       # anderes Profil: Bestätigung gilt nicht mehr
            dc.points = {}                    # und die Datenpunkte heißen anders
        self._check_required(dev_id, row["config"], dc)
        async with self.ctrl.lock:
            self.db.update_device(dev_id, dc.model_dump(exclude_none=True))
            rt = self._runtime(dev_id)
            same = rt is not None and all(getattr(rt.cfg, k) == getattr(dc, k) for k in _RUNTIME_KEYS)
            if same:
                rt.cfg = dc          # nur Regelparameter geändert: Verbindung bleibt bestehen
            else:
                await self._remove_runtime(dev_id)
                self._spawn(self.db.get_device(dev_id))
        if dc.battery.backup and dc.battery.backup_auto:
            self._reserve_wake.set()

    def _check_required(self, dev_id: str, old: dict, dc: DeviceConfig) -> None:
        """Ohne Pflichtangaben keine Freigabe der Regelung. Schon freigegebene Geräte mit Lücken (z. B. aus früheren
        Versionen) laufen weiter und lassen sich bearbeiten, solange keine weitere Angabe entfällt."""
        if not dc.control.active:
            return
        rt = self._runtime(dev_id)
        known = rt if rt and rt.cfg.driver == dc.driver else None       # gelesene Werte gelten nur für dasselbe Profil
        values = {**known.driver.last, **known.state.values} if known else {}
        caps = known.driver.capabilities if known else ()

        def check(cfg):
            return required.missing(cfg, create_driver(cfg, ConnectionPool(), self.profile_dirs), values, caps)
        lack = check(dc)
        if not lack:
            return
        had = None
        try:
            prev = DeviceConfig.model_validate({**old, "id": dev_id})
            if prev.control.active:
                had = {m["path"] for m in check(prev)} if prev.driver == dc.driver else set()
        except (ValueError, FileNotFoundError):
            prev = None
        if had is None or any(m["path"] not in had for m in lack):
            raise ValueError(f"Regelung nicht möglich – Pflichtangaben fehlen: {required.text(lack)}. "
                             "Bitte unter Geräte → Bearbeiten eintragen oder die Regelung sperren.")
        if prev.function == "monitor" and dc.function != "monitor":
            dc.control.active = False         # bisher nur gelesen: im Energiefluss erst nach Ergänzung regeln
            self.alerts.event("info", f"Regelung gesperrt: {dc.name or dev_id}",
                              f"Pflichtangaben fehlen: {required.text(lack)}", dev_id, notify=False)

    async def set_device_control(self, dev_id: str, active: bool) -> None:
        """Regelung eines Geräts freigeben oder sperren (Messwerte laufen in beiden Fällen weiter)."""
        row = self.db.get_device(dev_id)
        if not row or row["deleted_at"]:
            raise KeyError(dev_id)
        cfg = dict(row["config"])
        cfg["control"] = {**(cfg.get("control") or {}), "active": bool(active)}
        await self.update_device(dev_id, cfg)
        rt = self._runtime(dev_id)
        if rt and not active:
            async with self.ctrl.lock:
                await rt.release_all()       # laufende Vorgaben sofort zurücknehmen
        name = cfg.get("name") or dev_id
        self.alerts.event("info", f"Regelung {'freigegeben' if active else 'gesperrt'}: {name}", "", dev_id,
                          notify=False)

    async def set_device_function(self, dev_id: str, function: str, flow_pv: bool | None = None,
                                  flow_battery: bool | None = None) -> None:
        """Funktion im EMS: Energiefluss oder nur Monitoring (Messwerte laufen in beiden Fällen weiter)."""
        row = self.db.get_device(dev_id)
        if not row or row["deleted_at"]:
            raise KeyError(dev_id)
        cfg = dict(row["config"])
        old = cfg.get("function", "flow")
        cfg["function"] = function
        if flow_pv is not None:
            cfg["flow_pv"] = bool(flow_pv)
        if flow_battery is not None:
            cfg["flow_battery"] = bool(flow_battery)
        await self.update_device(dev_id, cfg)
        rt = self._runtime(dev_id)
        if rt and function == "monitor":
            async with self.ctrl.lock:
                await rt.release_all()       # ein Monitoring-Gerät wird nicht geregelt: Vorgaben zurücknehmen
        if old != function:
            name = cfg.get("name") or dev_id
            self.alerts.event("info", f"{name}: {'nur Monitoring' if function == 'monitor' else 'im Energiefluss'}",
                              "", dev_id, notify=False)

    def assignments(self) -> dict:
        """Geräte → Zuordnung: alle Geräte mit Datenpunkten und den Funktionen, für die sie zählen."""
        return {"devices": [assign.view(r, self._runtime(r["id"])) for r in self.db.list_devices()],
                "site": self.ctrl.site, "warnings": self.ctrl.flow_warnings(), "smart1": self.smart1.info()}

    async def save_assignments(self, changes: list[dict]) -> None:
        """Zuordnungen mehrerer Geräte speichern – erst alle prüfen, dann übernehmen."""
        rows = {r["id"]: r for r in self.db.list_devices()}
        todo = []
        for ch in changes:
            row = rows.get(str(ch.get("id")))
            if not row:
                raise KeyError(ch.get("id"))
            rt = self._runtime(row["id"])
            cfg = assign.change_config(row["kind"] or (rt.kind if rt else ""), row["config"], ch)
            for ref in (cfg.get("parent_meter"), *(cfg.get("pv_excludes") or [])):
                if ref and ref not in rows and ref not in (row["config"].get("parent_meter"),
                                                           *(row["config"].get("pv_excludes") or [])):
                    raise ValueError("Gerät nicht gefunden")
            self.validate_device(cfg, row["id"])
            todo.append((row, cfg))
        for row, cfg in todo:
            await self.update_device(row["id"], cfg)
            rt = self._runtime(row["id"])
            if rt and cfg.get("function") == "monitor" and row["config"].get("function", "flow") != "monitor":
                async with self.ctrl.lock:
                    await rt.release_all()   # zählt nicht mehr im Energiefluss: Vorgaben zurücknehmen
        if todo:
            self.alerts.event("info", "Zuordnung geändert", ", ".join(r["name"] or r["id"] for r, _ in todo), None,
                              notify=False)

    async def delete_device(self, dev_id: str) -> None:
        row = self.db.get_device(dev_id)
        if not row or row["deleted_at"]:
            raise KeyError(dev_id)
        async with self.ctrl.lock:
            await self._remove_runtime(dev_id)
            if row["demo"]:
                self.db.purge_device(dev_id)
            else:
                self.db.delete_device(dev_id)
            for r in self.db.list_devices():
                if r["config"].get("parent_meter") == dev_id:
                    self.db.update_device(r["id"], {**r["config"], "parent_meter": None})
                    rt = self._runtime(r["id"])
                    if rt:
                        rt.cfg.parent_meter = None
            self._replace_pv_exclude(dev_id, None)
        self.errors.pop(dev_id, None)
        self.alerts.event("info", f"Gerät entfernt: {row['name']}", "Messdaten bleiben im Archiv", dev_id,
                          notify=False)

    async def set_device_mode(self, dev_id: str, mode: str) -> None:
        row = self.db.get_device(dev_id)
        if not row:
            raise KeyError(dev_id)
        cfg = row["config"]
        kind = cfg.get("kind") or (self._runtime(dev_id).kind if self._runtime(dev_id) else None)
        section = {"wallbox": "loadpoint", "heater": "heater", "switch": "switch", "heatpump": "heatpump"}.get(kind)
        if not section:
            raise ValueError("Gerät hat keine Betriebsart")
        cfg[section] = {**(cfg.get(section) or {}), "mode": mode}
        await self.update_device(dev_id, cfg)

    def devices_view(self, include_deleted: bool = False) -> list[dict]:
        out = []
        for r in self.db.list_devices(include_deleted):
            rt = self._runtime(r["id"])
            out.append({
                "id": r["id"], "name": r["name"], "driver": r["driver"], "kind": r["kind"] or (rt.kind if rt else None),
                "series_id": r["series_id"], "demo": bool(r["demo"]), "config": r["config"],
                "created_at": r["created_at"], "deleted_at": r["deleted_at"],
                "error": self.errors.get(r["id"]),
                "enabled": r["config"].get("enabled", True),
                "live": rt.to_dict() if rt else None,
                "storage_eff": self._storage_eff(r, rt),
            })
        return out

    def _reserve_state(self, dev_id: str) -> dict | None:
        try:
            return json.loads(self.db.get_meta(f"backup.auto.{dev_id}") or "null")
        except ValueError:
            return None

    async def update_reserves(self) -> None:
        """Automatische Notstromreserve: Empfehlung neu berechnen und übernehmen."""
        from . import backup as bk
        for d in list(self.devices):
            if not (d.cfg.battery.backup and d.cfg.battery.backup_auto):
                continue
            try:
                soc = (await self.backup_advice(d.id))["soc"]
                if soc is None:                      # Speicherkapazität unbekannt: bisheriger Wert gilt weiter
                    continue
                old = self._reserve_state(d.id)
                today = datetime.now(ZoneInfo(self.cfg.site.timezone)).date().isoformat()
                new = bk.next_advice(old, soc, today)
                before, d.reserve_advice = d.backup_reserve, new["soc"]
                if new != old:
                    self.db.set_meta(f"backup.auto.{d.id}", json.dumps(new))
                if d.backup_reserve != before:
                    self.alerts.event("info", f"Notstromreserve angepasst: {d.name}",
                                      f"{before:g} % → {d.backup_reserve:g} % (Empfehlung {new['soc']:g} %)", d.id, notify=False)
            except Exception:                        # noqa: BLE001 – bisheriger Wert gilt weiter
                log.exception("Notstromreserve %s", d.id)

    async def _submeter_loop(self) -> None:
        await asyncio.sleep(30)
        while True:
            try:
                await self.fix_submeter_sign()
            except Exception as exc:                 # noqa: BLE001
                log.warning("Vorzeichen der Unterzähler: %s", exc)
            await asyncio.sleep(600)

    async def fix_submeter_sign(self) -> None:
        """Fronius Smart Meter im Verbrauchszweig melden Verbrauch negativ, das EMS zählt ihn sonst als Einspeisung.

        Erkannt an der gemessenen Energie (fast nur „Einspeisung“). Jeder Zähler wird einmal entschieden, danach gilt, was
        in den Geräteeinstellungen steht."""
        done = set(json.loads(self.db.get_meta("submeter_sign") or "[]"))
        todo = [d for d in self.devices if d.cfg.driver == "fronius_smart_meter" and d.id not in done
                and d.cfg.meter.role in ("sub", "consumer")]
        if not todo:
            return
        totals = self.recorder.totals()
        for d in todo:
            imp, exp = (totals.get(f"dev:{d.series_id}:{k}", 0.0) for k in ("import", "export"))
            if imp + exp < 20 and not d.cfg.invert_grid:
                continue                             # noch zu wenig gemessen
            row = self.db.get_device(d.id)
            if row and not d.cfg.invert_grid and exp > 10 * imp:
                await self.update_device(d.id, {**row["config"], "invert_grid": True})
                self.db.add_event("info", f"{d.name}: Vorzeichen umgedreht",
                                  "Der Zähler meldet Verbrauch als negative Leistung. Das EMS zeigt ihn ab jetzt positiv und zählt ihn als "
                                  "Bezug. Ändern: Geräte → Bearbeiten → Vorzeichen umdrehen.", d.id)
            done.add(d.id)
        self.db.set_meta("submeter_sign", json.dumps(sorted(done)))

    async def _reserve_loop(self) -> None:
        await asyncio.sleep(20)                      # erst Messwerte und Prognose laden lassen
        while True:
            self._reserve_wake.clear()
            await self.update_reserves()
            try:
                await asyncio.wait_for(self._reserve_wake.wait(), 3600)
            except asyncio.TimeoutError:
                pass

    async def _guard_loop(self) -> None:
        """Tägliche Sicherung der Datenbank und Warnung bei knappem Speicherplatz."""
        await asyncio.sleep(GUARD_START_S)
        told: str | None = None
        while True:
            try:
                res, free = await asyncio.to_thread(dbguard.daily_backup, self.db.path), dbguard.low_space(self.db.path)
                msg = None
                if free is not None or res == "space":
                    msg = ("warning", "Speicherplatz wird knapp", f"Nur noch {free} MB frei. "
                           "Ist der Datenträger voll, kann das EMS nichts mehr aufzeichnen; die Regelung läuft weiter."
                           if free is not None else "Der Platz reicht nicht für die tägliche Sicherung der Datenbank.")
                elif res not in ("ok", "fresh"):
                    msg = ("error", "Datenbank beschädigt", f"Prüfung der Datenbank: {res}. Die letzten guten Sicherungen "
                           "bleiben erhalten. Datenträger prüfen und eine Sicherung zurückspielen.")
                if msg and msg[1] != told:
                    self.alerts.event(*msg)
                told = msg[1] if msg else None
            except Exception:                        # noqa: BLE001 – die Sicherung darf nichts anderes stören
                log.exception("Tägliche Sicherung")
            await asyncio.sleep(3600)

    def tariff_price(self):
        """Preisfunktion (ct/kWh) mit den Tarifen der Wirtschaftlichkeit; ohne Bezugstarif gelten die Strompreise."""
        from .economy import load_data, tariff_price
        return tariff_price(self.cfg.economy, self.prices.price, self.cfg.site.timezone, load_data(self.db, self.cfg.economy),
                            getattr(self.gridfees, "kwh_ct", None), self.prices.grid_part)

    def charging_price(self, start: float, end: float):
        """Preisfunktion für Ladevorgänge im Zeitraum: Tarife, Netzbezug samt Energiegemeinschaften."""
        from .economy import community_price
        return community_price(self.cfg.economy, self.db, self.tariff_price(), self.cfg.site.timezone, start, end, self.gridfees)

    async def backup_advice(self, dev_id: str, capacity_wh: float | None = None, max_soc: float | None = None,
                            soc: float | None = None) -> dict:
        """Empfehlung für die Notstromreserve eines Speichers. Angaben aus dem Formular haben Vorrang."""
        from . import backup as bk
        row = self.db.get_device(dev_id)
        if not row or row["deleted_at"]:
            raise KeyError(dev_id)
        rt = self._runtime(dev_id)
        dc = DeviceConfig.model_validate({**row["config"], "id": dev_id})
        cache = self.__dict__.setdefault("_backup_cache", {})
        hit = cache.get(dev_id)
        if not hit or time.monotonic() - hit[0] > 600:
            inv = [d for d in self.devices if d.kind in ("inverter", "hybrid")]
            rated = rt.rated_power if rt else dc.rated_power_w
            planner = bk.BackupPlanner(self.db, self.cfg, self.forecast)
            base = await asyncio.to_thread(planner.compute, row["series_id"], rated, sum(d.rated_power or 0 for d in inv) or None)
            hit = cache[dev_id] = (time.monotonic(), base)
        base = {**hit[1]}
        hours = base.pop("hours")
        cap = capacity_wh or dc.battery.capacity_wh or (
            (rt.v("battery_capacity_wh") or rt.driver.last.get("battery_capacity_wh")) if rt else None)
        top = max_soc if max_soc is not None else dc.battery.max_soc
        out = {**base, "capacity_wh": cap, "soc": None, "cover_max_h": bk.COVER_MAX_H,
               "battery_soc": rt.v("battery_soc") if rt else None, "shed": self.cfg.site.island_shed_loads}
        if cap:
            out["soc"], out["enough"] = bk.recommend(base["need_wh"], cap, top)
            out["night_soc"], out["night_enough"] = bk.recommend(base["night_wh"], cap, top)
            out["months"] = [bk.recommend(n, cap, top)[0] for n in base["months"]]
            out["cover_h"] = bk.cover_hours(out["soc"], cap, hours, base["start_hour"])
            set_soc = soc if soc is not None else rt.backup_reserve if rt else dc.battery.backup_reserve()
            out["cover_set_h"] = None if set_soc is None else bk.cover_hours(set_soc, cap, hours, base["start_hour"])
        else:
            out["months"] = None
        return out

    def _storage_eff(self, row: dict, rt) -> dict | None:
        """Wirkungsgrad Laden → Entladen je Speicher (zwischengespeichert, alle 15 Minuten neu)."""
        kind = row["kind"] or (rt.kind if rt else None)
        if kind not in ("hybrid", "ems", "inverter"):
            return None
        cache = self.__dict__.setdefault("_eff_cache", {})
        sid = row["series_id"]
        hit = cache.get(sid)
        if hit and time.monotonic() - hit[0] < 900:
            return hit[1]
        from .storage_eff import efficiency
        def val(k):
            if rt is None:
                return None
            v = rt.v(k)
            return v if v is not None else rt.driver.last.get(k)
        cap = (row["config"].get("battery") or {}).get("capacity_wh") or val("battery_capacity_wh")
        try:
            res = efficiency(self.db, sid, cap, counters=(val("battery_charge_wh"), val("battery_discharge_wh")))
        except Exception:      # Anzeige darf die Geräteliste nie blockieren
            log.exception("Speicher-Wirkungsgrad")
            res = None
        cache[sid] = (time.monotonic(), res)
        return res

    # ------------------------------------------------------------------ Demo
    async def _start_sim(self) -> None:
        if self._demo:
            return
        from sim.simulator import Plant, serve
        plant = Plant()
        try:
            srv, task = await serve(self.cfg.system.demo_port, plant, "127.0.0.1", quiet=True)
        except OSError as exc:
            log.error("Demo-Simulator konnte nicht starten (Port %s): %s", self.cfg.system.demo_port, exc)
            return
        self._demo = (srv, task, plant)
        log.info("Demo-Simulator läuft auf 127.0.0.1:%s", self.cfg.system.demo_port)

    async def _stop_sim(self) -> None:
        if self._demo:
            srv, task, _ = self._demo
            task.cancel()
            srv.close()
            self._demo = None

    async def set_demo(self, on: bool, save: bool = True) -> None:
        if on:
            await self._start_sim()
            async with self.ctrl.lock:
                for d in DEMO_DEVICES:
                    if self.db.get_device(d["id"]):
                        continue
                    data = {**d, "host": "127.0.0.1", "port": self.cfg.system.demo_port}
                    dc = DeviceConfig.model_validate(data)
                    self.db.add_device(dc.model_dump(exclude_none=True), demo=True)
                    self._spawn(self.db.get_device(d["id"]))
            if not self.db.get_meta("demo_since"):
                self.db.set_meta("demo_since", time.time())
                if self.cfg.pv_control.mode == "off" and self.cfg.battery_control.mode == "off":
                    self.cfg.site.max_export_w = 0.0
                    self.cfg.pv_control.mode = "export_limit"
                    self.cfg.battery_control.mode = "self_consumption"
                    self.persist_modes()
                self.alerts.event("info", "Demo-Modus eingeschaltet", "", notify=False)
        else:
            async with self.ctrl.lock:
                for r in self.db.list_devices(include_deleted=True):
                    if r["demo"]:
                        await self._remove_runtime(r["id"])
                        self.db.purge_device(r["id"])
                since = float(self.db.get_meta("demo_since", 0) or 0)
                self.db.set_meta("demo_since", "")
                if since:
                    # Demo-Werte aus der Anlagenstatistik entfernen
                    self.db.execute("DELETE FROM energy WHERE key LIKE 'site:%' AND bucket >= ?",
                                    (int(since // 3600) * 3600,))
                    self.db.execute("DELETE FROM series WHERE key LIKE 'site:%' AND ts >= ?", (since,))
                self.recorder.reset()
            await self._stop_sim()
            if since:
                self.alerts.event("info", "Demo-Modus ausgeschaltet", "Demo-Geräte und Demo-Messwerte entfernt",
                                  notify=False)
        if save:
            self.cfg.system.demo = on
            self.db.set_setting("system", self.cfg.system.model_dump())

    @property
    def demo_plant(self):
        return self._demo[2] if self._demo else None


def load_boot(path: str | None) -> tuple[Config, dict]:
    raw: dict = {}
    if path and Path(path).exists():
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    return Config.model_validate(raw), raw
