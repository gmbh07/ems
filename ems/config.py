"""Konfigurationsmodelle.

Seit Version 0.2 liegen Einstellungen und Geräte in der Datenbank und werden über die
Weboberfläche gepflegt. Die YAML-Datei (/etc/ems/config.yaml) enthält nur noch den
Start-Teil (Port, Datenbankpfad). Ältere YAML-Dateien mit Geräten werden beim ersten Start
automatisch in die Datenbank übernommen.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


def _yaml_off(v):
    """YAML 1.1 liest ein unquotiertes `off` als False – das als "off" behandeln."""
    return "off" if v is False else v


# ============================================================================ Geräte
class BatteryConfig(BaseModel):
    min_soc: float = 10.0          # % – unterhalb wird nicht mehr entladen
    max_soc: float = 100.0         # % – oberhalb wird nicht mehr geladen
    max_charge_w: float | None = None     # überschreibt den Gerätewert
    max_discharge_w: float | None = None
    capacity_wh: float | None = None


class DeviceControl(BaseModel):
    active: bool = True            # Regelung freigegeben? Neue Geräte starten mit False (nur Messwerte)
    pv_limit: bool = True          # darf das EMS die PV-/Wirkleistung begrenzen?
    battery: bool = True           # darf das EMS die Batterie steuern?


class LoadpointConfig(BaseModel):
    """Wallbox-Regelung mit den Lademodi Aus, PV, Min+PV und Sofort."""
    mode: Literal["off", "now", "minpv", "pv"] = "pv"
    _off = field_validator("mode", mode="before")(_yaml_off)
    min_current: float = 6.0
    max_current: float = 16.0
    phases: Literal[1, 3] = 3                  # angeschlossene Phasen
    phase_switching: bool = False              # automatische 1p/3p-Umschaltung (falls Wallbox kann)
    priority: int = 5                          # höher = bekommt Überschuss zuerst, wird zuletzt abgeschaltet
    enable_threshold_w: float = 0.0            # zusätzlicher Überschuss zum Starten (PV-Modus)
    disable_threshold_w: float = 0.0           # erlaubter Netzbezug, bevor gestoppt wird (PV-Modus)
    enable_delay_s: float = 60.0
    disable_delay_s: float = 180.0
    voltage: float = 230.0


class HeaterConfig(BaseModel):
    mode: Literal["off", "pv", "on"] = "pv"
    _off = field_validator("mode", mode="before")(_yaml_off)
    max_power_w: float = 3000.0
    min_power_w: float = 0.0
    stages_w: list[float] = Field(default_factory=list)   # Relais-Heizstab: Leistung je Stufe
    priority: int = 3
    max_temp_c: float | None = None            # Abschalten bei Erreichen (Wassertemperatur)
    enable_delay_s: float = 30.0
    disable_delay_s: float = 60.0
    export_offset_w: float = 0.0               # so viel Überschuss bleibt fürs Netz, nur der Rest geht in den Heizstab
    deadband_w: float = 20.0                   # stufenlos: neue Vorgabe erst ab dieser Änderung schreiben
    step_w: float = 0.0                        # stufenlos: Vorgabe auf Vielfache davon runden (0 = 1 W)
    gain: float = 1.0                          # stufenlos: Anteil der Abweichung, der je Regelzyklus ausgeglichen wird


class HeatPumpConfig(BaseModel):
    """Wärmepumpe mit SG-Ready-Eingängen (zwei Relais)."""
    mode: Literal["pv", "normal", "on", "lock"] = "pv"
    _off = field_validator("mode", mode="before")(_yaml_off)
    recommend_w: float = 1500.0                # Überschuss für Zustand 3 (Einschaltempfehlung)
    force_w: float = 3000.0                    # Überschuss für Zustand 4 (Einschaltbefehl)
    force_min_soc: float = 0.0                 # Zustand 4 erst ab diesem Speicher-SOC
    power_w: float = 1500.0                    # erwartete Mehrleistung in Zustand 3/4 (ohne eigenen Zähler)
    min_state_s: float = 600.0                 # Mindestdauer je Zustand (schont den Verdichter)
    priority: int = 2


class SwitchConfig(BaseModel):
    mode: Literal["off", "on", "pv", "manual", "threshold"] = "manual"
    # Schwellwertsteuerung: ein ab on_above, aus unter off_below (Hysterese = Abstand der beiden Werte)
    threshold_source: Literal["battery_soc", "surplus", "grid_export", "grid_import", "pv_power"] = "battery_soc"
    on_above: float = 90.0
    off_below: float = 80.0
    _off = field_validator("mode", mode="before")(_yaml_off)
    power_w: float = 1000.0                    # erwartete Leistung im eingeschalteten Zustand
    priority: int = 1
    min_on_s: float = 300.0
    min_off_s: float = 300.0
    sheddable: bool = True                     # darf vom Lastmanagement abgeschaltet werden


class MeterConfig(BaseModel):
    role: Literal["grid", "sub", "pv", "consumer"] = "sub"
    # grid     = Netzanschlusspunkt
    # sub      = Unterverteilung / Teilbereich (kann eigene Grenze haben)
    # pv       = Erzeugungszähler
    # consumer = einzelner Verbraucher
    limit_w: float | None = None               # Lastmanagement: max. Leistung durch diesen Zähler
    limit_a: float | None = None               # Lastmanagement: max. Strom je Phase
    hysteresis_w: float = 300.0


class SensorConfig(BaseModel):
    label: str | None = None
    unit: str | None = None
    record: bool = True                        # Verlauf aufzeichnen
    dashboard: bool = False                    # auf dem Dashboard anzeigen


class DeviceConfig(BaseModel):
    id: str
    name: str | None = None
    driver: str                    # "sunspec", Profilname oder HTTP-Treiber
    host: str
    port: int | None = None        # None = Vorgabe des Treibers
    unit_id: int | None = None     # None = Vorgabe aus dem Profil
    enabled: bool = True
    timeout_s: float = 3.0
    request_delay_ms: float | None = None   # Pause zwischen Anfragen (z. B. Huawei)
    kind: Literal["inverter", "hybrid", "meter", "wallbox", "heater", "switch", "heatpump"] | None = None
    parent_meter: str | None = None         # Zähler, hinter dem dieses Gerät hängt (Bereich)
    grid_meter: bool = False       # Kurzform für meter.role = "grid" (Kompatibilität)
    invert_grid: bool = False      # Vorzeichen der Zählerleistung umdrehen
    rated_power_w: float | None = None      # Nennleistung überschreiben
    max_power_w: float | None = None        # fixe Obergrenze für dieses Gerät (W)
    control: DeviceControl = Field(default_factory=DeviceControl)
    battery: BatteryConfig = Field(default_factory=BatteryConfig)
    meter: MeterConfig = Field(default_factory=MeterConfig)
    loadpoint: LoadpointConfig = Field(default_factory=LoadpointConfig)
    heater: HeaterConfig = Field(default_factory=HeaterConfig)
    heatpump: HeatPumpConfig = Field(default_factory=HeatPumpConfig)
    switch: SwitchConfig = Field(default_factory=SwitchConfig)
    sensors: dict[str, SensorConfig] = Field(default_factory=dict)
    options: dict = Field(default_factory=dict)  # treiberspezifisch (Profil-Parameter)
    values_confirmed: bool = False # Anwender hat die Messwerte eines unbestätigten Profils geprüft

    @model_validator(mode="after")
    def _grid(self):
        if self.grid_meter:
            self.meter.role = "grid"
        self.grid_meter = self.meter.role == "grid"
        return self


# ============================================================================ Anlage
class SiteConfig(BaseModel):
    name: str = "Meine Anlage"
    control_interval_s: float = 2.0
    max_export_w: float | None = None   # Einspeisegrenze am Netzanschluss (0 = Nulleinspeisung)
    max_import_w: float | None = None   # Bezugsgrenze (Peak Shaving durch Batterie)
    timezone: str = "Europe/Berlin"
    priority_soc: float = 0.0           # bis zu diesem SOC lädt der Hausspeicher allen Überschuss (Phase 1)
    buffer_soc: float = 100.0           # ab diesem SOC darf der Speicher Wallboxen im PV-Modus stützen
    surplus_offset_w: float = 0.0       # Mindesteinspeisung ab priority_soc: wird vom Überschuss abgezogen
    control_point_w: float = 20.0       # Regelpunkt: so viel Einspeisung wird gehalten, um Netzbezug zu vermeiden
    priority_soc_hysteresis: float = 2.0  # Rückfall in Phase 1 erst unter priority_soc - Hysterese


class PvControlConfig(BaseModel):
    mode: Literal["off", "fixed", "external", "export_limit"] = "off"
    _off = field_validator("mode", mode="before")(_yaml_off)
    fixed_limit_w: float | None = None   # Modus "fixed": Gesamtgrenze aller steuerbaren PV-WR
    gain: float = 0.7                    # Reglerverstärkung (0..1) im Modus export_limit
    ramp_up_w: float = 300.0             # max. Zusatz-Spielraum je Zyklus für Speicher/Verbraucher
    failsafe_limit_w: float | None = None  # Grenze bei Ausfall des Netzzählers (None = max_export_w)
    deadband_w: float = 50.0
    refresh_s: float = 30.0              # Vorgabe spätestens nach dieser Zeit erneut schreiben


class BatteryControlConfig(BaseModel):
    mode: Literal["off", "self_consumption", "fixed", "external"] = "off"
    _off = field_validator("mode", mode="before")(_yaml_off)
    fixed_power_w: float = 0.0           # Modus "fixed": + laden / - entladen
    grid_target_w: float = 0.0           # Modus self_consumption: Ziel-Netzleistung
    gain: float = 0.7
    track_w: float = 1500.0              # Anti-Windup: max. Abweichung Vorgabe <-> Messung
    deadband_w: float = 50.0
    refresh_s: float = 30.0
    balance_soc: bool = True             # SOC-Ausgleich zwischen mehreren Speichern
    # Netzdienliches Laden: morgens erst ab dieser Uhrzeit laden (Einspeisung zur Mittagsspitze in den Speicher)
    charge_delay_until: str | None = None    # "HH:MM", leer = aus
    charge_delay_min_soc: float = 20.0       # darunter normal laden
    charge_delay_export_w: float | None = None  # Einspeisung über diesem Wert wird trotzdem geladen (z. B. 70 %-Regel)
    # Dynamischer Tarif: Netzladen in den günstigsten Stunden
    tariff: Literal["none", "awattar_at", "awattar_de", "manual"] = "none"
    tariff_manual: str = "22:00-06:00"       # nur bei tariff = manual: Niedertarif-Zeiten
    grid_charge_hours: float = 0.0           # Anzahl günstigster Stunden (0 = aus)
    grid_charge_max_price_ct: float | None = None  # zusätzlich immer laden, wenn Preis darunter (ct/kWh)
    grid_charge_target_soc: float = 50.0
    grid_charge_power_w: float = 3000.0


class ExternalConfig(BaseModel):
    timeout_s: float = 120.0             # externe Vorgabe verfällt nach dieser Zeit
    fallback: Literal["hold", "release", "fixed"] = "fixed"


class ApiConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    api_key: str | None = None           # Header X-API-Key für externe Systeme (Vorgaben)


class MqttConfig(BaseModel):
    enabled: bool = False
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    topic_prefix: str = "ems"
    publish_interval_s: float = 5.0
    ha_discovery: bool = True            # Home Assistant: Entitäten automatisch anlegen (MQTT Discovery)
    ha_prefix: str = "homeassistant"     # Discovery-Präfix in Home Assistant
    ha_setpoints_expire: bool = False    # Vorgaben aus HA verfallen wie andere externe Vorgaben (Timeout)


class NotifyConfig(BaseModel):
    ntfy_enabled: bool = False
    ntfy_url: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str | None = None
    telegram_enabled: bool = False
    telegram_token: str = ""
    telegram_chat_id: str = ""
    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = ""
    email_to: str = ""
    webhook_enabled: bool = False
    webhook_url: str = ""
    notify_offline: bool = True          # Meldung, wenn ein Gerät länger offline ist
    offline_after_s: float = 300.0


class SystemConfig(BaseModel):
    history_days: int = 730              # Aufbewahrung der 5-Minuten-Verläufe (Energiewerte unbegrenzt)
    public_metrics: bool = False         # /metrics ohne Anmeldung erreichbar
    demo: bool = False                   # Demo-Modus mit eingebautem Simulator
    demo_port: int = 5020                # Port des eingebauten Simulators (nur 127.0.0.1)
    api_key: str | None = None           # Schlüssel für externe Systeme (Header X-API-Key)


# ============================================================================ Strompreise
class PriceSource(BaseModel):
    """Preisquelle für Bezug oder Einspeisung. Ergebnis immer in ct/kWh (brutto, wie abgerechnet)."""
    source: Literal["fixed", "url", "spot"] = "fixed"
    fixed_ct: float = 30.0               # fester Preis bzw. Rückfallwert, ct/kWh
    url: str | None = None               # Seite oder JSON-API mit dem aktuellen Preis
    anchor: str | None = None            # Text auf der Seite, hinter dem der Preis steht (z. B. "Energiepreis")
    pattern: str | None = None           # regulärer Ausdruck (1. Gruppe = Zahl) oder "json:pfad.zum.wert"
    unit: Literal["ct_kwh", "eur_kwh", "eur_mwh"] = "ct_kwh"
    factor: float = 1.0                  # z. B. 1.2 für 20 % USt., wenn die Quelle netto angibt
    add_ct: float = 0.0                  # Aufschlag ct/kWh (z. B. Netzentgelte, Abgaben, Händleraufschlag)
    market: Literal["awattar_at", "awattar_de"] = "awattar_at"   # nur source = spot
    # Auswahl aus mehreren Preisen auf einer Seite („Preis auswählen“): Tarifname, Umgebungstext, Position
    pick_heading: str | None = None
    pick_context: str | None = None
    pick_index: int | None = None

    @field_validator("url")
    @classmethod
    def _url(cls, v):
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("Link muss mit http:// oder https:// beginnen")
        return v or None


class PriceConfig(BaseModel):
    currency: str = "€"
    check_hours: float = Field(6.0, ge=0.5, le=168)       # Link alle N Stunden prüfen
    grid_import: PriceSource = Field(default_factory=PriceSource)
    grid_export: PriceSource = Field(default_factory=lambda: PriceSource(fixed_ct=8.0))


INVEST_CATEGORIES = ("pv", "battery", "ems", "wallbox", "heatpump", "heater", "other")


class Investment(BaseModel):
    """Eine Investition (Erstanlage oder Erweiterung). Spätere Erweiterungen einfach mit ihrem Datum ergänzen."""
    date: str                                              # JJJJ-MM-TT, ab wann die Ausgabe zählt
    label: str = ""
    category: Literal["pv", "battery", "ems", "wallbox", "heatpump", "heater", "other"] = "other"
    amount: float = Field(0.0, ge=0)                       # Kosten brutto
    subsidy: float = Field(0.0, ge=0)                      # Förderung / Zuschuss

    @field_validator("date")
    @classmethod
    def _date(cls, v: str) -> str:
        from datetime import date
        try:
            return date.fromisoformat(str(v)[:10]).isoformat()
        except ValueError as exc:
            raise ValueError("Datum im Format JJJJ-MM-TT angeben") from exc


class TariffPeriod(BaseModel):
    """Preis in ct/kWh, gültig ab Datum bis zum nächsten Eintrag."""
    date: str
    ct: float = Field(..., ge=-100, le=300)

    _date = field_validator("date")(Investment._date.__func__)


class EconomyConfig(BaseModel):
    investments: list[Investment] = Field(default_factory=list)
    # Stromtarif für die Wirtschaftlichkeit: leer = Preise aus „Strompreise“ (Link, fest, Börse)
    import_prices: list[TariffPeriod] = Field(default_factory=list)
    # Einspeisetarif: eigene Angabe, wird bewusst NICHT aus „Strompreise“ übernommen
    #   manual: Tarifperioden export_prices
    #   market: Marktpreis je Quartal (E-Control, Ökostrom-Marktpreis) × market_share_pct, je Quartal per Hand
    #           überschreibbar mit dem tatsächlich ausbezahlten Wert (export_actual, Datum = Quartalsbeginn)
    export_source: Literal["manual", "market"] = "manual"
    export_prices: list[TariffPeriod] = Field(default_factory=list)
    market_url: str = "https://www.e-control.at/de/marktteilnehmer/oeko-energie/marktpreis"
    market_share_pct: float = Field(60.0, ge=0, le=200)
    market_check_hours: float = Field(24.0, ge=1, le=720)
    export_actual: list[TariffPeriod] = Field(default_factory=list)

    @field_validator("market_url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not str(v).startswith(("http://", "https://")):
            raise ValueError("Link muss mit http:// oder https:// beginnen")
        return v

    @field_validator("export_actual")
    @classmethod
    def _quarter(cls, v: list[TariffPeriod]) -> list[TariffPeriod]:
        from datetime import date
        out = {}
        for p in v:                                         # auf Quartalsbeginn setzen, je Quartal ein Wert
            d = date.fromisoformat(p.date)
            q = date(d.year, (d.month - 1) // 3 * 3 + 1, 1).isoformat()
            out[q] = TariffPeriod(date=q, ct=p.ct)
        return [out[k] for k in sorted(out)]
    annual_costs: float = Field(0.0, ge=0)                 # Wartung, Versicherung, Zählermiete … je Jahr
    benefit_before: float = 0.0                            # Vorteil vor Beginn der Aufzeichnung (€)
    expected_benefit: float | None = Field(None, ge=0)     # erwarteter Vorteil je Jahr; leer = aus Messdaten
    price_increase_pct: float = Field(0.0, ge=-10, le=20)  # Strompreisänderung je Jahr für die Prognose
    lifetime_years: int = Field(20, ge=5, le=40)           # Betrachtungszeitraum


class Config(BaseModel):
    site: SiteConfig = Field(default_factory=SiteConfig)
    pv_control: PvControlConfig = Field(default_factory=PvControlConfig)
    battery_control: BatteryControlConfig = Field(default_factory=BatteryControlConfig)
    external: ExternalConfig = Field(default_factory=ExternalConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    mqtt: MqttConfig = Field(default_factory=MqttConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    system: SystemConfig = Field(default_factory=SystemConfig)
    prices: PriceConfig = Field(default_factory=PriceConfig)
    economy: EconomyConfig = Field(default_factory=EconomyConfig)
    profile_dirs: list[str] = Field(default_factory=list)  # zusätzliche Profilverzeichnisse
    database: str = "/var/lib/ems/ems.db"
    devices: list[DeviceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self):
        ids = [d.id for d in self.devices]
        if len(ids) != len(set(ids)):
            raise ValueError("Geräte-IDs müssen eindeutig sein")
        if self.pv_control.mode == "export_limit" and self.site.max_export_w is None:
            raise ValueError("pv_control.mode=export_limit benötigt site.max_export_w")
        return self


# Abschnitte, die in der Datenbank gespeichert und über die Oberfläche geändert werden
SETTINGS_SECTIONS = {
    "site": SiteConfig, "pv_control": PvControlConfig, "battery_control": BatteryControlConfig,
    "external": ExternalConfig, "mqtt": MqttConfig, "notify": NotifyConfig, "system": SystemConfig,
    "prices": PriceConfig, "economy": EconomyConfig,
}


def load_config(path: str | Path) -> Config:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Config.model_validate(data)
