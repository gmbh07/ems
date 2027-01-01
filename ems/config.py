"""Konfigurationsmodelle.

Seit Version 0.2 liegen Einstellungen und Geräte in der Datenbank und werden über die
Weboberfläche gepflegt. Die YAML-Datei (/etc/ems/config.yaml) enthält nur noch den
Start-Teil (Port, Datenbankpfad). Ältere YAML-Dateien mit Geräten werden beim ersten Start
automatisch in die Datenbank übernommen.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel as _BaseModel, ConfigDict, Field, field_validator, model_validator


def _yaml_off(v):
    """YAML 1.1 liest ein unquotiertes `off` als False – das als "off" behandeln."""
    return "off" if v is False else v


# ============================================================================ Geräte
class BaseModel(_BaseModel):
    """Zahlen müssen endlich sein: NaN übersteht jede Grenzprüfung und käme sonst bis in die Regelung."""
    model_config = ConfigDict(allow_inf_nan=False)


class BatteryConfig(BaseModel):
    min_soc: float = 10.0          # % – unterhalb wird nicht mehr entladen
    max_soc: float = 100.0         # % – oberhalb wird nicht mehr geladen
    max_charge_w: float | None = None     # überschreibt den Gerätewert
    max_discharge_w: float | None = None
    capacity_wh: float | None = None
    backup: bool = False           # versorgt das Haus bei Stromausfall (Notstrom): andere Speicher zuerst entladen
    backup_soc: float | None = Field(None, ge=0, le=100)   # % – Notstromreserve, bei vorhandenem Netz nicht unterschreiten
    backup_auto: bool = False      # Reserve folgt der Empfehlung, innerhalb der beiden Grenzen
    backup_auto_min: float = Field(30.0, ge=0, le=100)
    backup_auto_max: float = Field(80.0, ge=0, le=100)

    @model_validator(mode="after")
    def _auto_range(self):
        if self.backup and self.backup_auto and self.backup_auto_min > self.backup_auto_max:
            raise ValueError("Notstromreserve: „mindestens“ liegt über „höchstens“")
        return self

    def backup_reserve(self, advice: float | None = None) -> float | None:
        """Geltende Notstromreserve (None = keine). advice: Empfehlung für den automatischen Betrieb; solange sie
        fehlt, gilt der eingetragene Wert bzw. die untere Grenze."""
        if not self.backup:
            return None
        if not self.backup_auto:
            return self.backup_soc
        want = advice if advice is not None else self.backup_soc if self.backup_soc is not None else self.backup_auto_min
        return min(max(want, self.backup_auto_min), self.backup_auto_max)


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


class PointMap(BaseModel):
    """Zuordnung eines Datenpunkts zu einem Gerätewert (Geräte → Zuordnung)."""
    source: str | None = None                  # None = automatisch (Treiber), "-" = nicht verwenden
    minus: str | None = None                   # zweiter Datenpunkt, der abgezogen wird (Bezug − Einspeisung)
    invert: bool = False                       # Vorzeichen umdrehen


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
    min_write_s: float | None = Field(None, ge=0, le=300)   # Mindestabstand zwischen Regelbefehlen; None = Vorgabe
    kind: Literal["inverter", "hybrid", "meter", "wallbox", "heater", "switch", "heatpump", "ems"] | None = None
    parent_meter: str | None = None         # Zähler, hinter dem dieses Gerät hängt (Bereich)
    # Funktion im EMS: flow = zählt im Energiefluss (Anzeige, Statistik, Regelung, Logik über Anlagenwerte),
    # monitor = nur Messwerte am Gerät (z. B. Wechselrichter, deren Summe schon ein anderes Gerät liefert)
    function: Literal["flow", "monitor"] = "flow"
    flow_pv: bool = True           # Erzeugung dieses Geräts im Energiefluss zählen
    flow_battery: bool = True      # Speicher dieses Geräts im Energiefluss zählen
    # Fremd-EMS: Geräte-IDs der Wechselrichter, die in dessen PV-Summe NICHT enthalten sind (zählen zusätzlich)
    pv_excludes: list[str] = Field(default_factory=list)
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
    points: dict[str, PointMap] = Field(default_factory=dict)   # Gerätewert → zugeordneter Datenpunkt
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
    export_limit_va: bool = False       # Einspeisegrenze als Scheinleistung (VA): P ≤ √(S² − Q²)
    export_pf_min: float = Field(0.9, ge=0.5, le=1.0)  # cos φ für die Umrechnung, wenn Q nicht gemessen wird
    max_import_w: float | None = None   # Bezugsgrenze (Peak Shaving durch Batterie)
    timezone: str = "Europe/Berlin"
    priority_soc: float = 0.0           # bis zu diesem SOC lädt der Hausspeicher allen Überschuss (Phase 1)
    buffer_soc: float = 100.0           # ab diesem SOC darf der Speicher Wallboxen im PV-Modus stützen
    surplus_offset_w: float = 0.0       # Mindesteinspeisung ab priority_soc: wird vom Überschuss abgezogen
    control_point_w: float = 20.0       # Regelpunkt: so viel Einspeisung wird gehalten, um Netzbezug zu vermeiden
    priority_soc_hysteresis: float = 2.0  # Rückfall in Phase 1 erst unter priority_soc - Hysterese
    # Peak Shaving nach Viertelstundenmittel (Netzentgelt: höchste Viertelstunde im Monat zählt)
    peak_quarter: bool = True           # Bezugsgrenze auf den 15-Minuten-Mittelwert statt auf jeden Augenblick
    peak_auto_raise: bool = True        # Grenze auf die bisherige Monatsspitze anheben (darunter bringt nichts mehr)
    island_shed_loads: bool = True      # Stromausfall: Wallboxen und Heizstäbe im Inselbetrieb abschalten


class PvControlConfig(BaseModel):
    mode: Literal["off", "fixed", "external", "export_limit"] = "off"
    _off = field_validator("mode", mode="before")(_yaml_off)
    fixed_limit_w: float | None = None   # Modus "fixed": Gesamtgrenze aller steuerbaren PV-WR
    gain: float = 0.7                    # Reglerverstärkung (0..1) im Modus export_limit
    ramp_up_w: float = 300.0             # max. Zusatz-Spielraum je Zyklus für Speicher/Verbraucher
    failsafe_limit_w: float | None = None  # Grenze bei Ausfall des Netzzählers (None = max_export_w)
    # Ausfall des Netzzählers: so lange die letzte Grenze behalten, danach sichere Grenze oder weiter halten
    meter_loss_wait_s: float = Field(0.0, ge=0, le=3600)
    meter_loss_action: Literal["limit", "hold"] = "limit"
    deadband_w: float = 50.0
    refresh_s: float = 30.0              # Vorgabe spätestens nach dieser Zeit erneut schreiben
    # Beim Beenden des EMS: Wechselrichter freigeben oder auf die sichere Grenze setzen (Einspeisebegrenzung)
    stop_action: Literal["release", "failsafe"] = "release"


class BatteryControlConfig(BaseModel):
    mode: Literal["off", "self_consumption", "fixed", "external"] = "off"
    _off = field_validator("mode", mode="before")(_yaml_off)
    fixed_power_w: float = 0.0           # Modus "fixed": + laden / - entladen
    grid_target_w: float = 0.0           # Modus self_consumption: Ziel-Netzleistung
    gain: float = 0.7
    track_w: float = 1500.0              # bleibende Abweichung Vorgabe <-> Messung, die höchstens ausgeglichen wird
    deadband_w: float = 50.0
    refresh_s: float = 30.0
    # Ausfall des Netzzählers (Eigenverbrauch): Wartezeit mit letztem Wert, danach Ersatzwert oder weiter halten
    meter_loss_wait_s: float = Field(0.0, ge=0, le=3600)
    meter_loss_action: Literal["fixed", "hold"] = "fixed"
    meter_loss_power_w: float = 0.0      # Ersatzwert: + laden / - entladen
    balance_soc: bool = True             # SOC-Ausgleich zwischen mehreren Speichern
    backup_share_pct: float = Field(20.0, ge=0, le=100)  # Anteil notstromfähiger Speicher am Entladen, solange andere können
    backup_charge_pct: float = Field(70.0, ge=0, le=100)  # über der Reserve: zuerst mit diesem Anteil der Ladeleistung laden …
    backup_charge_soc: float = Field(90.0, ge=0, le=100)  # … bis zu diesem Ladestand, danach alle Speicher gemeinsam
    low_first_pct: float = Field(5.0, ge=0, le=50)       # fast leere Speicher zuerst laden: bis so viele %-Punkte über dem Mindest-SOC (0 = aus)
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


class PeakConfig(BaseModel):
    """Vorlage „Netzspitze 2027“: Netzbezug im Viertelstundenmittel begrenzen, Speicherreserve für Spitzen halten und
    langsam aus dem Netz nachladen (höchstens Grenze − Verbrauch)."""
    enabled: bool = False
    limit_w: float = Field(2000.0, ge=500, le=1_000_000)
    reserve_soc: float = Field(15.0, ge=1, le=100)     # darunter deckt der Speicher nur noch Spitzen über der Grenze
    recharge_soc: float = Field(12.0, ge=0, le=100)    # ab hier aus dem Netz nachladen, bis reserve_soc erreicht ist
    floor_soc: float = Field(10.0, ge=0, le=100)       # auch bei Spitzen nicht tiefer entladen
    auto_raise: bool = False                           # Grenze auf die bisherige Monatsspitze anheben

    @model_validator(mode="after")
    def _order(self):
        if not self.floor_soc < self.recharge_soc < self.reserve_soc:
            raise ValueError("Reihenfolge: Entladegrenze < Nachladen ab < Reserve")
        return self


# ============================================================================ PV-Prognose
class PvPlane(BaseModel):
    name: str = "Dach"
    kwp: float = Field(default=0.0, ge=0, le=10000)
    tilt: float = Field(default=30.0, ge=0, le=90)          # Neigung (0 = flach, 90 = senkrecht)
    azimuth: float = Field(default=0.0, ge=-180, le=180)    # Ausrichtung: 0 = Süd, -90 = Ost, 90 = West
    # Gültigkeit (JJJJ-MM-TT, jeweils einschließlich; leer = unbegrenzt), z. B. bei Modultausch
    valid_from: str | None = None
    valid_to: str | None = None
    # Angaben zu den Modulen laut Datenblatt (alle optional; leer = typische Werte)
    module_type: str = Field(default="", max_length=80)                         # Hersteller/Typ, nur zur Anzeige
    module_count: int | None = Field(default=None, ge=1, le=100000)
    module_wp: float | None = Field(default=None, gt=0, le=2000)                # mit Anzahl: kWp wird berechnet
    module_eff_pct: float | None = Field(default=None, ge=3, le=40)             # Modulwirkungsgrad
    temp_coeff_pct: float | None = Field(default=None, ge=-1, le=0)             # Pmax je °C
    noct_c: float | None = Field(default=None, ge=30, le=70)                    # Zelltemperatur NOCT/NMOT
    module_since: str | None = None                                             # Inbetriebnahme (für die Alterung)
    aging_pct: float | None = Field(default=None, ge=0, le=5)                   # Leistungsverlust je Jahr

    @field_validator("valid_from", "valid_to", "module_since")
    @classmethod
    def _valid_date(cls, v):
        return None if v in (None, "") else _iso(v)

    @field_validator("temp_coeff_pct", mode="before")
    @classmethod
    def _negative(cls, v):
        try:
            return None if v in (None, "") else -abs(float(v))       # „0,35“ ist wie „−0,35“ gemeint
        except (TypeError, ValueError):
            return v

    @model_validator(mode="after")
    def _kwp_from_modules(self):
        if self.module_count and self.module_wp:
            self.kwp = round(self.module_count * self.module_wp / 1000, 3)
        return self

    @model_validator(mode="after")
    def _valid_range(self):
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError(f"Dachfläche „{self.name}“: „gültig bis“ liegt vor „gültig ab“")
        return self

    def valid_on(self, day: str) -> bool:
        """day = JJJJ-MM-TT (lokales Datum)."""
        return (not self.valid_from or day >= self.valid_from) and (not self.valid_to or day <= self.valid_to)


# Wettermodelle über Open-Meteo (kostenlos, ohne Schlüssel); „best_match“ = Auswahl von Open-Meteo je Standort
FORECAST_MODELS = ("best_match", "icon_d2", "icon_eu", "ecmwf_ifs025", "gfs_seamless", "meteofrance_seamless",
                   "ukmo_seamless")


class ForecastConfig(BaseModel):
    enabled: bool = False
    models: list[str] = Field(default_factory=lambda: ["best_match"])   # je Modell eine eigene Prognose
    forecast_solar: bool = False            # zusätzlich Forecast.Solar (öffentlicher Zugang ohne Schlüssel)
    geosphere: bool = False                 # GeoSphere Austria (C-LAEF, 1 km, mit Unsicherheitsband), nur Alpenraum
    plan_low: bool = False                  # bei unsicherem Wetter mit dem unteren Wert (10 %) planen
    address: str = ""
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    planes: list[PvPlane] = Field(default_factory=list)
    efficiency_pct: float = Field(default=86.0, ge=30, le=100)   # Systemwirkungsgrad (Kabel, WR, Verschmutzung)
    ac_limit_kw: float | None = Field(default=None, ge=0)       # Wechselrichter-Höchstleistung gesamt
    calibrate: bool = True                   # an gemessener PV-Erzeugung angleichen
    base_load_w: float = Field(default=400.0, ge=0)   # Verbrauch, solange noch kein Profil gemessen wurde
    safety_pct: float = Field(default=80.0, ge=10, le=150)  # Anteil der Prognose, mit dem geplant wird
    # Regelstrategie
    adapt_grid_charge: bool = True          # Netzladen: Platz für erwarteten PV-Überschuss freihalten
    adapt_charge_delay: bool = False        # Laden verzögern, solange der restliche Überschuss den Speicher füllt
    delay_margin_pct: float = Field(default=30.0, ge=0, le=200)  # Reserve: Überschuss muss Speicherlücke + x % sein

    @field_validator("models")
    @classmethod
    def _models(cls, v):
        out = [m for m in dict.fromkeys(v or []) if m in FORECAST_MODELS]
        return out

    @model_validator(mode="after")
    def _some_source(self):
        if not self.models and not self.forecast_solar and not self.geosphere:
            self.models = ["best_match"]
        return self


class ExternalConfig(BaseModel):
    timeout_s: float = 120.0             # externe Vorgabe verfällt nach dieser Zeit
    fallback: Literal["hold", "release", "fixed"] = "fixed"


# ============================================================================ Netzbetreibervorgaben
class GridOperatorInput(BaseModel):
    """Digitaler Eingang (z. B. Relais eines Rundsteuerempfängers) als EMS-Wert: dev:<messreihe>:<wert>,
    blk:<baustein>[.<ausgang>], logic:<baustein> oder site:<wert>. Wert ≠ 0 = Kontakt geschlossen."""
    source: str = Field("", max_length=200)
    label: str = Field("", max_length=60)
    invert: bool = False                   # Öffner: offener Kontakt = aktiv


class GridOperatorStage(BaseModel):
    """Stufe: passt, wenn jeder Eingang dem Muster entspricht (on/off/any). Die erste passende Stufe gilt."""
    label: str = Field("", max_length=60)
    when: list[Literal["on", "off", "any"]] = Field(default_factory=list)
    power_pct: float | None = Field(None, ge=0, le=100)    # Wirkleistung in % der Anlagenleistung
    power_w: float | None = Field(None, ge=0)              # oder als feste Grenze in W
    import_w: float | None = Field(None, ge=0)             # Bezugsgrenze am Netzanschluss
    block_loads: bool = False                              # steuerbare Verbraucher sperren (EVU-Sperre)
    ev_max_w: float | None = Field(None, ge=0)             # Wallboxen gesamt auf diese Ladeleistung (S_red)


class GridOperatorConfig(BaseModel):
    """Leistungsvorgaben des Netzbetreibers über digitale Eingänge. Aktiv hat diese Funktion immer
    die höchste Priorität: keine andere Vorgabe (Modus, extern, Logik, Überschuss) kann sie lockern."""
    enabled: bool = False
    target: Literal["feed_in", "generation"] = "feed_in"   # Grenze gilt für Einspeisung oder Erzeugung
    rated_w: float | None = Field(None, ge=0)              # Bezugsgröße für %; leer = Summe der Wechselrichter
    inputs: list[GridOperatorInput] = Field(default_factory=list, max_length=8)
    stages: list[GridOperatorStage] = Field(default_factory=list, max_length=16)
    debounce_s: float = Field(2.0, ge=0, le=60)            # Eingang muss so lange stabil sein
    release_delay_s: float = Field(0.0, ge=0, le=3600)     # Lockerung erst nach dieser Zeit übernehmen
    fallback: Literal["hold", "stage", "release"] = "hold"  # Eingang nicht lesbar: halten | Stufe | freigeben
    fallback_stage: int = Field(0, ge=0)
    block_devices: list[str] = Field(default_factory=list)  # leer = alle steuerbaren Verbraucher
    check_s: float = Field(60.0, ge=10, le=3600)           # Meldung, wenn die Grenze so lange überschritten ist

    @model_validator(mode="after")
    def _check(self):
        n = len(self.inputs)
        for i, st in enumerate(self.stages):
            if len(st.when) < n:
                st.when = [*st.when, *(["any"] * (n - len(st.when)))]
            elif len(st.when) > n:
                st.when = st.when[:n]
            if not st.label:
                st.label = f"Stufe {i + 1}"
        if self.enabled:
            if not self.inputs or any(not i.source for i in self.inputs):
                raise ValueError("Netzbetreibervorgaben: jeder Eingang braucht eine Quelle")
            if not self.stages:
                raise ValueError("Netzbetreibervorgaben: mindestens eine Stufe anlegen")
        if self.fallback == "stage" and self.fallback_stage >= max(1, len(self.stages)):
            raise ValueError("Netzbetreibervorgaben: Ersatzstufe gibt es nicht")
        return self


_HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class EnvelopeSeason(BaseModel):
    months: list[int] = Field(default_factory=list)
    a: str | None = Field(None, pattern=_HHMM)   # ab hier wird die Einspeisung reduziert
    b: str | None = Field(None, pattern=_HHMM)   # ab hier gilt Pmax,Tag
    c: str | None = Field(None, pattern=_HHMM)   # ab hier steigt die Einspeisung wieder
    d: str | None = Field(None, pattern=_HHMM)   # ab hier wieder volle Einspeisung
    day_pct: float = Field(100.0, ge=0, le=100)  # Pmax,Tag in % der netzwirksamen Leistung

    @field_validator("months")
    @classmethod
    def _months(cls, v):
        return sorted({int(m) for m in v if 1 <= int(m) <= 12})

    @model_validator(mode="after")
    def _order(self):
        t = [self.a, self.b, self.c, self.d]
        if all(t) and not (t[0] <= t[1] <= t[2] <= t[3]):
            raise ValueError("Zeitpunkte müssen in der Reihenfolge a ≤ b ≤ c ≤ d liegen")
        return self


def _env_default() -> dict:
    return {"summer": EnvelopeSeason(months=[4, 5, 6, 7, 8, 9], a="06:00", b="08:00", c="16:00", d="18:00", day_pct=0),
            "trans1": EnvelopeSeason(months=[3, 10], a="07:00", b="09:00", c="15:00", d="17:00", day_pct=33),
            "trans2": EnvelopeSeason(months=[2, 11], a="09:00", b="11:00", c="14:00", d="16:00", day_pct=67),
            "winter": EnvelopeSeason(months=[1, 12], day_pct=100)}


class EnvelopeConfig(BaseModel):
    """Hüllkurve des Netzbetreibers: Einspeisegrenze nach Tageszeit und Jahreszeit."""
    enabled: bool = False
    season: Literal["auto", "summer", "trans1", "trans2", "winter"] = "auto"   # auto = nach Monat umschalten
    reference_w: float | None = Field(None, ge=0)   # 100 % = diese Leistung (leer: netzwirksame Leistung aus dem NAK)
    seasons: dict[str, EnvelopeSeason] = Field(default_factory=_env_default)

    @field_validator("seasons")
    @classmethod
    def _seasons(cls, v):
        base = _env_default()
        base.update({k: x for k, x in v.items() if k in base})
        return base


NAK_DOCS = ("schema", "completion", "nak_signed", "install_doc", "inverter_params", "ev_techdata", "na_protection")
NAK_CURVES = ("qu_ua", "qu_ub", "qu_uc", "qu_ud", "qu_q", "pu_ua", "pu_ub", "lfsm_f", "lfsm_droop", "lfsm_t",
              "trip_ov2_u", "trip_ov2_t", "trip_ov1_u", "trip_ov1_t", "trip_uv1_u", "trip_uv1_t", "trip_uv2_u",
              "trip_uv2_t", "trip_of_f", "trip_of_t", "trip_uf_f", "trip_uf_t")


class NakConfig(BaseModel):
    """Vorgaben aus dem Netzanschlusskonzept (NAK) des Netzbetreibers – Grundlage der NAK-Prüfung."""
    enabled: bool = False
    valid_until: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    max_capacity_kva: float | None = Field(None, ge=0, le=100000)  # Maximalkapazität (Summe der WR)
    contract_kva: float | None = Field(None, ge=0, le=100000)      # netzwirksame Leistung / Vertragsleistung
    contract_unit: Literal["kVA", "kW"] = "kVA"
    inverter_limit: bool = False            # Einspeisebegrenzung zusätzlich im Wechselrichter eingestellt
    relay_required: bool = True             # NAK verlangt Abschaltung über einen Kontakt (Smart-Meter-Relais)
    # Ladeeinrichtung (eigenes NAK für die Wallbox)
    ev_max_kw: float | None = Field(None, ge=0, le=1000)   # genehmigte Ladeleistung
    ev_contact_required: bool = False       # Ansteuerung durch den Netzbetreiber (Kontakt bzw. Schnittstelle)
    curves: dict[str, float] = Field(default_factory=dict)          # Kennlinienwerte laut NAK (zur Dokumentation)
    qu_ok: bool = False                     # Q(U) im Wechselrichter eingestellt und belegt
    pu_ok: bool = False                     # P(U)
    lfsm_ok: bool = False                   # LFSM-O
    protection_ok: bool = False             # Schutzeinstellungen (Spannung/Frequenz)
    docs: dict[str, bool] = Field(default_factory=dict)
    notes: str = Field("", max_length=2000)

    @model_validator(mode="after")
    def _check(self):
        self.curves = {k: float(v) for k, v in self.curves.items() if k in NAK_CURVES and v is not None}
        self.docs = {k: bool(v) for k, v in self.docs.items() if k in NAK_DOCS}
        return self


_S = Field("", max_length=200)


class PartyInfo(BaseModel):
    """Kontaktdaten für Formulare des Netzbetreibers (Netzbenutzer bzw. Errichter) – bleiben lokal."""
    salutation: Literal["", "Frau", "Herr", "Firma"] = ""
    title_pre: str = _S
    title_post: str = _S
    first_name: str = _S
    last_name: str = _S
    company: str = _S
    uid: str = _S
    register_no: str = _S                 # Firmenbuchnummer
    birth_date: str = _S
    street: str = _S                      # Straße, Hausnummer, Tür
    zip_city: str = _S                    # Postleitzahl, Ort
    phone: str = _S
    email: str = _S


class PlantInfo(BaseModel):
    """Angaben zur Anlage für Formulare (Installationsdokument, Fertigstellungsmeldung …)."""
    street: str = _S
    zip_city: str = _S
    location: str = _S                    # Grundstücksnummer, Katastralgemeinde, nähere Standortangabe
    system_no: str = _S                   # Anlagennummer beim Netzbetreiber
    metering_point: str = _S              # Zählpunkt der Erzeugungsanlage
    feed_mode: Literal["surplus", "full"] = "surplus"
    start_date: str = _S                  # gewünschter Beginn der Einspeisung
    annual_kwh: float | None = Field(None, ge=0, le=1e9)
    module_kwp: float | None = Field(None, ge=0, le=1e6)
    storage_coupling: Literal["", "AC", "DC"] = ""
    island: bool = False                  # inselbetriebsfähig (Notstrom)
    inverter_types: str = _S              # leer = aus den Geräten im EMS
    inverter_serials: str = _S


class OperatorConfig(BaseModel):
    """Zuständiger Netzbetreiber: Name (aus seinen Unterlagen erkannt), Netzebene, Hüllkurven-Bereich, Stammdaten."""
    name: str = _S
    grid_level: Literal[5, 6, 7] = 7
    area_id: int | None = Field(None, ge=0, le=999)     # Nahbereichs-ID der Hüllkurve
    owner: PartyInfo = Field(default_factory=PartyInfo)
    installer: PartyInfo = Field(default_factory=PartyInfo)
    plant: PlantInfo = Field(default_factory=PlantInfo)


class ApiConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    api_key: str | None = None           # Header X-API-Key für externe Systeme (Vorgaben)
    trusted_hosts: list[str] = Field(default_factory=list)   # eigene Internet-Namen des EMS (z. B. hinter einem Reverse-Proxy)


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


class WebConfig(BaseModel):
    """HTTPS für die Weboberfläche (https.py). HTTP bleibt für Geräte und Programme immer in Betrieb."""
    https: bool = False
    https_port: int = Field(443, ge=1, le=65535)
    redirect: bool = False               # Oberfläche und Anmeldung nur über HTTPS

    @model_validator(mode="after")
    def _only_with_https(self):
        if not self.https:
            self.redirect = False
        return self


class SystemConfig(BaseModel):
    history_days: int = 730              # Aufbewahrung der 5-Minuten-Verläufe (Energiewerte unbegrenzt)
    public_metrics: bool = False         # /metrics ohne Anmeldung erreichbar
    demo: bool = False                   # Demo-Modus mit eingebautem Simulator
    demo_port: int = 5020                # Port des eingebauten Simulators (nur 127.0.0.1)
    api_key: str | None = None           # nur noch zur Übernahme aus früheren Versionen (jetzt Tabelle api_keys)
    colors: dict[str, str] = Field(default_factory=dict)   # eigene Farben der Datenpunkte (Schlüssel -> #rrggbb)

    @field_validator("colors")
    @classmethod
    def _colors(cls, v):
        out = {}
        for k, c in (v or {}).items():
            if not re.fullmatch(r"[a-z_]{1,32}", k) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c or ""):
                raise ValueError(f"Ungültige Farbe für {k}: {c}")
            out[k] = c.lower()
        return out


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
    grid_auto: bool = False              # Bezug: Netzentgelte + Abgaben je kWh automatisch (Wirtschaftlichkeit → Netzentgelte)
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


def _iso(v) -> str:
    from datetime import date
    try:
        return date.fromisoformat(str(v)[:10]).isoformat()
    except ValueError as exc:
        raise ValueError("Datum im Format JJJJ-MM-TT angeben") from exc


class TariffPlan(BaseModel):
    """Ein Tarif für einen Zeitraum (von – bis einschließlich; ohne „bis“ unbefristet). Mehrere Tarife lassen sich
    hintereinander kombinieren, z. B. 4 Monate Marktpreis, 2 Monate Börse, 1 Monat Fixpreis. Überschneiden sich
    Zeiträume, gilt der später begonnene."""
    from_date: str
    to_date: str | None = None
    label: str = ""
    provider: str = ""                                      # Auswahl im Menü (Online-Quelle oder manuell)
    # fixed: manueller Preis · market: Marktpreis E-Control (Quartal) · spot: Börse je Stunde (aWATTar)
    # url: Preis von einer Tarifseite (täglich geprüft) · prices: wie unter „Strompreise“ (nur Bezug)
    kind: Literal["fixed", "market", "spot", "url", "prices"] = "fixed"
    url: str | None = None
    anchor: str | None = None                               # url: Suchtext vor dem Preis
    ct: float = Field(0.0, ge=-100, le=300)                # fixed: Preis je kWh
    share_pct: float = Field(60.0, ge=0, le=200)           # market: Anteil vom Quartals-Marktpreis (60-%-Regel)
    market: Literal["awattar_at", "awattar_de"] = "awattar_at"   # spot: Börsenpreis je Stunde
    factor: float = Field(1.0, ge=0, le=5)                 # spot: Börsenpreis × Faktor + Aufschlag
    add_ct: float = Field(0.0, ge=-100, le=100)
    energy_ct: float | None = Field(None, ge=-100, le=300)  # Bezug: davon reiner Energiepreis (für Gemeinschaften)
    grid_auto: bool = False                                 # Bezug: Netzentgelte + Abgaben je kWh automatisch dazu
    grid_included: bool = False                             # Bezug: Preis enthält Netzentgelte + Abgaben (Gesamtpreis)

    @field_validator("from_date")
    @classmethod
    def _from(cls, v):
        return _iso(v)

    @field_validator("to_date")
    @classmethod
    def _to(cls, v):
        return None if v in (None, "") else _iso(v)

    @field_validator("url")
    @classmethod
    def _link(cls, v):
        if v in (None, ""):
            return None
        if not str(v).startswith(("http://", "https://")):
            raise ValueError("Link muss mit http:// oder https:// beginnen")
        return v

    @model_validator(mode="after")
    def _order(self):
        if self.kind == "url" and not self.url:
            raise ValueError(f"Tarif „{self.label or self.from_date}“: Link zur Tarifseite fehlt")
        if self.to_date and self.to_date < self.from_date:
            raise ValueError(f"Tarif „{self.label or self.from_date}“: „bis“ liegt vor „von“")
        return self


class ZeroPrice(BaseModel):
    """Preis für verschenkte Energie (Zero), den der Empfänger zahlt – netto, ohne USt. Gültig von – bis
    (einschließlich; ohne „bis“ unbefristet). Überschneiden sich Zeiträume, gilt der später begonnene."""
    from_date: str
    to_date: str | None = None
    ct: float = Field(0.0, ge=0, le=300)
    label: str = Field("", max_length=100)

    _from = field_validator("from_date")(TariffPlan._from.__func__)
    _to = field_validator("to_date")(TariffPlan._to.__func__)

    @model_validator(mode="after")
    def _order(self):
        if self.to_date and self.to_date < self.from_date:
            raise ValueError(f"Zero-Tarif „{self.label or self.from_date}“: „bis“ liegt vor „von“")
        return self


class CommunityMonth(BaseModel):
    """Monatswerte einer Energiegemeinschaft laut Portal bzw. Abrechnung."""
    month: str                                              # JJJJ-MM
    import_kwh: float = Field(0.0, ge=0)                   # Bezug aus der Gemeinschaft
    import_eur: float | None = Field(None, ge=0)           # dafür bezahlt (leer = kWh × Preis)
    export_kwh: float = Field(0.0, ge=0)                   # Einspeisung an die Gemeinschaft (gesamt)
    export_free_kwh: float = Field(0.0, ge=0)              # davon verschenkt (Tarif „Zero“, 0 ct)
    export_eur: float | None = None                        # Gutschrift laut Abrechnung (leer = berechnet)
    refs: list[str] = Field(default_factory=list)          # übernommene Rechnungs-/Gutschriftnummern
    # Herkunft; das Portal überschreibt nur eigene Werte; meter = Messdaten des Netzbetreibers (Import)
    source: Literal["manual", "pdf", "portal", "meter"] = "manual"

    @field_validator("month")
    @classmethod
    def _m(cls, v):
        return _iso(f"{str(v)[:7]}-01")[:7]


class EnergyCommunity(BaseModel):
    name: str
    kind: Literal["eeg_local", "eeg_regional", "beg", "other"] = "eeg_local"
    from_date: str
    to_date: str | None = None
    import_ct: float = Field(0.0, ge=0, le=300)             # Energiepreis für Bezug aus der Gemeinschaft (netto)
    export_ct: float = Field(0.0, ge=0, le=300)             # Vergütung für Einspeisung an die Gemeinschaft (netto)
    import_fee_ct: float = Field(0.0, ge=0, le=50)          # Servicegebühr je bezogener kWh
    export_fee_ct: float = Field(0.0, ge=0, le=50)          # Servicegebühr je eingespeister kWh
    vat_pct: float = Field(0.0, ge=0, le=30)                # USt. auf Bezug und Gebühren (BEG meist 20 %, EEG oft 0)
    export_vat_pct: float = Field(0.0, ge=0, le=30)         # USt. auf die Einspeisevergütung (z. B. 13 % pauschaliert, § 22 UStG)
    # Ersparnis Netzentgelte je bezogener kWh brutto; leer/0 = automatisch aus Wirtschaftlichkeit → Netzentgelte
    grid_saving_ct: float | None = Field(None, ge=0, le=100)
    # Bereich der gemeinsamen Energienutzung für die Netzentgelt-Reduktion; auto = aus der Art (EEG lokal/regional)
    grid_scope: Literal["auto", "local", "regional", "site", "none"] = "auto"
    annual_fee: float = Field(0.0, ge=0)                    # Mitgliedsbeitrag je Jahr
    portal_id: int | None = None                            # Gemeinschaft im EG-Austria-Portal
    eginfo_id: int | None = None                            # Gemeinschaft auf eg.info (energiegemeinschaft.info)
    meter_ids: list[str] = Field(default_factory=list)      # Gemeinschafts-IDs in den Smart-Meter-Daten (Import)
    # Weiterverrechnung der verschenkten Energie (Zero) an den Empfänger
    zero_recipient: str = Field("", max_length=200)          # Name/Anschrift des Empfängers (für die Aufstellung)
    zero_prices: list[ZeroPrice] = Field(default_factory=list)  # Zero-Tarif je Zeitraum (ohne USt.)
    months: list[CommunityMonth] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _migrate_zero(cls, v):
        # früher ein einzelner Preis (zero_ct) ohne Zeitraum
        if isinstance(v, dict) and v.get("zero_ct") is not None and not v.get("zero_prices"):
            v = {**v, "zero_prices": [{"from_date": v.get("from_date") or "2020-01-01", "ct": v["zero_ct"]}]}
        return v

    _from = field_validator("from_date")(TariffPlan._from.__func__)
    _to = field_validator("to_date")(TariffPlan._to.__func__)

    @field_validator("months")
    @classmethod
    def _uniq(cls, v):
        return sorted({m.month: m for m in v}.values(), key=lambda m: m.month)


def drop_duplicate_imports(plans: list[TariffPlan]) -> list[TariffPlan]:
    """Rechnung vor Tarifdatei: importierte Tarife („Import: …“) gelten nur an Tagen, für die es keinen Tarif aus
    einer Rechnung („Rechnung …“) gibt – der Rechnungspreis ist der tatsächlich verrechnete. Ganz abgedeckte
    Import-Tarife fallen weg, teilweise abgedeckte werden auf die Tage ohne Rechnung gekürzt."""
    from datetime import date, timedelta
    end_of_time = date(9999, 12, 31)
    bills = sorted(((date.fromisoformat(p.from_date), date.fromisoformat(p.to_date) if p.to_date else end_of_time)
                    for p in plans if p.kind == "fixed" and p.label.startswith("Rechnung")))
    if not bills:
        return plans
    out, changed = [], False
    for p in plans:
        if not (p.kind == "fixed" and p.label.startswith("Import:")):
            out.append(p)
            continue
        lo = date.fromisoformat(p.from_date)
        hi = date.fromisoformat(p.to_date) if p.to_date else end_of_time
        pieces, day = [], lo
        for a, b in bills:
            if b < day or a > hi:
                continue
            if a > day:
                pieces.append((day, a - timedelta(days=1)))
            day = max(day, b + timedelta(days=1))
            if day > hi:
                break
        if day <= hi:
            pieces.append((day, hi))
        if pieces == [(lo, hi)]:
            out.append(p)
            continue
        changed = True
        for a, b in pieces:
            out.append(p.model_copy(update={"from_date": a.isoformat(),
                                            "to_date": None if b == end_of_time else b.isoformat()}))
    return out if changed else plans


class CostCenter(BaseModel):
    """Kostenstelle (z. B. Heizung): Der Verbrauch ihrer Geräte zählt nicht als Ersparnis der Anlage."""
    name: str = Field(..., min_length=1, max_length=60)
    devices: list[str] = Field(default_factory=list)        # series_id der Geräte
    # PV-Anteil der Anlage zum Einspeisetarif gutschreiben (als hätte sie ihn eingespeist); sonst zählt er gar nicht
    credit: bool = True

    @field_validator("name", mode="before")
    @classmethod
    def _name(cls, v) -> str:
        return str(v or "").strip()

    @field_validator("devices")
    @classmethod
    def _unique(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))


class EconomyConfig(BaseModel):
    investments: list[Investment] = Field(default_factory=list)
    # Bezug: Tarife mit Zeitraum; ohne passenden Tarif gelten die Preise aus „Strompreise“
    import_tariffs: list[TariffPlan] = Field(default_factory=list)
    # Einspeisung: Tarife mit Zeitraum – bewusst NICHT aus „Strompreise“; ohne passenden Tarif 0 ct
    export_tariffs: list[TariffPlan] = Field(default_factory=list)
    # tatsächlich ausbezahlte Einspeisevergütung je Monat (Datum = Monatsbeginn), ersetzt den Rechenwert
    export_actual: list[TariffPeriod] = Field(default_factory=list)
    market_url: str = "https://www.e-control.at/de/marktteilnehmer/oeko-energie/marktpreis"
    market_check_hours: float = Field(24.0, ge=1, le=720)
    communities: list[EnergyCommunity] = Field(default_factory=list)
    eg_austria_sync: bool = True                           # Monatswerte regelmäßig aus dem EG-Austria-Portal holen
    eg_austria_hours: float = Field(24.0, ge=6, le=720)
    eg_austria_pdfs: bool = True        # Rechnungs-PDFs aus dem Portal laden und auswerten
    eg_info_sync: bool = True                              # Monatswerte und Rechnungen regelmäßig von eg.info holen
    eg_info_hours: float = Field(24.0, ge=6, le=720)
    cost_centers: list[CostCenter] = Field(default_factory=list)   # Verbrauch, der nicht zur Amortisation zählt
    annual_costs: float = Field(0.0, ge=0)                 # Wartung, Versicherung, Zählermiete … je Jahr
    benefit_before: float = 0.0                            # Vorteil vor Beginn der Aufzeichnung (€)
    expected_benefit: float | None = Field(None, ge=0)     # erwarteter Vorteil je Jahr; leer = aus Messdaten
    price_increase_pct: float = Field(0.0, ge=-10, le=20)  # Strompreisänderung je Jahr für die Prognose
    lifetime_years: int = Field(20, ge=5, le=40)           # Betrachtungszeitraum

    @model_validator(mode="before")
    @classmethod
    def _migrate(cls, data):
        """Ältere Einstellungen (Preise ab Datum, Marktpreis-Schalter) in Tarife mit Zeitraum umwandeln."""
        if not isinstance(data, dict):
            return data
        from datetime import date, timedelta

        def plans(periods, **extra):
            rows = sorted(periods, key=lambda p: str(p.get("date") if isinstance(p, dict) else p.date))
            out = []
            for i, p in enumerate(rows):
                d = p.get("date") if isinstance(p, dict) else p.date
                ct = p.get("ct") if isinstance(p, dict) else p.ct
                nxt = rows[i + 1] if i + 1 < len(rows) else None
                to = None
                if nxt is not None:
                    nd = nxt.get("date") if isinstance(nxt, dict) else nxt.date
                    to = (date.fromisoformat(str(nd)[:10]) - timedelta(days=1)).isoformat()
                out.append({"from_date": str(d)[:10], "to_date": to, "kind": "fixed", "ct": ct, **extra})
            return out
        data = dict(data)
        if "import_tariffs" not in data and data.get("import_prices"):
            data["import_tariffs"] = plans(data["import_prices"])
        if "export_tariffs" not in data:
            if data.get("export_source") == "market":
                data["export_tariffs"] = [{"from_date": "2000-01-01", "kind": "market", "label": "Marktpreis",
                                           "share_pct": data.get("market_share_pct", 60.0)}]
            elif data.get("export_prices"):
                data["export_tariffs"] = plans(data["export_prices"])
        for k in ("import_prices", "export_prices", "export_source", "market_share_pct"):
            data.pop(k, None)
        return data

    @model_validator(mode="after")
    def _kinds(self):
        self.import_tariffs = drop_duplicate_imports(self.import_tariffs)
        self.export_tariffs = drop_duplicate_imports(self.export_tariffs)
        if any(t.kind == "market" for t in self.import_tariffs):
            raise ValueError("Marktpreis (E-Control) gibt es nur für die Einspeisung")
        if any(t.kind == "prices" for t in self.export_tariffs):
            raise ValueError("Die Einspeisung wird nicht aus „Strompreise“ übernommen – eigenen Tarif wählen")
        names = [c.name.lower() for c in self.cost_centers]
        if len(names) != len(set(names)):
            raise ValueError("Jede Kostenstelle braucht einen eigenen Namen")
        devs = [d for c in self.cost_centers for d in c.devices]
        if len(devs) != len(set(devs)):
            raise ValueError("Ein Gerät kann nur einer Kostenstelle zugeordnet sein")
        return self

    @field_validator("market_url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not str(v).startswith(("http://", "https://")):
            raise ValueError("Link muss mit http:// oder https:// beginnen")
        return v

    @field_validator("export_actual")
    @classmethod
    def _month(cls, v: list[TariffPeriod]) -> list[TariffPeriod]:
        from datetime import date
        out = {}
        for p in v:                                         # auf Monatsbeginn setzen, je Monat ein Wert
            d = date.fromisoformat(p.date)
            q = date(d.year, d.month, 1).isoformat()
            out[q] = TariffPeriod(date=q, ct=p.ct)
        return [out[k] for k in sorted(out)]


class GridFeeConfig(BaseModel):
    """Netzentgelte (Österreich, Netzebene 7) nach SNE-G-V / SNE-T-V ab 2027."""
    enabled: bool = False
    postcode: str = ""                       # Postleitzahl des Anschlusses (aus der Adresse ermittelt)
    area: str | None = None                  # Netzbereich (Schlüssel der Tariftabelle)
    new_system: bool = False                 # neue Netzentgelte (Leistungspreis, höchste Viertelstunde) gelten
    new_system_from: str | None = None       # ab Datum; leer = Ende des Übergangszeitraums laut Tabelle
    measured: bool = False                   # Übergangszeit: leistungsgemessener Kunde (sonst Pauschale)
    snap: bool = True                        # Nieder-Arbeitspreis SNAP/WiNAP (braucht Viertelstundenwerte)
    included_in_import: bool = False         # Bezugspreis enthält die arbeitsabhängigen Netzentgelte schon
    vat_pct: float = Field(20.0, ge=0, le=50)
    meter_fee_eur_month: float = Field(0.0, ge=0, le=100)   # Messentgelt je Monat (netto), falls bekannt
    # Abgaben je kWh (netto): Elektrizitätsabgabe + Erneuerbaren-Förderbeitrag Arbeit und Verlust (Rechnung 2026)
    levies_ct: float | None = Field(None, ge=0, le=20)     # leer = Wert der Tariftabelle je Zeitraum
    auto_update: bool = True                 # Tariftabelle regelmäßig aus dem Projekt aktualisieren
    # eigene Werte (ct netto); leer = Wert aus der Tariftabelle
    lp_low_ct: float | None = Field(None, ge=0)        # Monatsleistungspreis bis 10 kW, ct/kW
    lp_high_ct: float | None = Field(None, ge=0)       # Monatsleistungspreis über 10 kW, ct/kW
    ap_ct: float | None = Field(None, ge=0)            # Arbeitspreis ct/kWh
    ap_low_ct: float | None = Field(None, ge=0)        # SNAP/WiNAP ct/kWh
    loss_ct: float | None = Field(None, ge=0)          # Netzverlustentgelt ct/kWh
    flat_eur_year: float | None = Field(None, ge=0)    # Übergangszeit, nicht gemessen: Pauschale €/Jahr
    transition_lp_ct: float | None = Field(None, ge=0)  # Übergangszeit, gemessen: ct/kW je Monat
    transition_ap_ct: float | None = Field(None, ge=0)
    transition_ap_low_ct: float | None = Field(None, ge=0)
    snap_old: bool = False                   # 2026: Sommer-Nieder-Arbeitspreis beim Netzbetreiber beantragt
    old_ap_ct: float | None = Field(None, ge=0)        # bis 2026 (SNE-V 2018): Arbeitspreis ct/kWh
    old_flat_eur_year: float | None = Field(None, ge=0)  # bis 2026: Leistungspauschale €/Jahr

    @field_validator("new_system_from")
    @classmethod
    def _from(cls, v):
        return _iso(v) if v else None


class Config(BaseModel):
    site: SiteConfig = Field(default_factory=SiteConfig)
    pv_control: PvControlConfig = Field(default_factory=PvControlConfig)
    battery_control: BatteryControlConfig = Field(default_factory=BatteryControlConfig)
    peak: PeakConfig = Field(default_factory=PeakConfig)
    external: ExternalConfig = Field(default_factory=ExternalConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    mqtt: MqttConfig = Field(default_factory=MqttConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    system: SystemConfig = Field(default_factory=SystemConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    prices: PriceConfig = Field(default_factory=PriceConfig)
    economy: EconomyConfig = Field(default_factory=EconomyConfig)
    forecast: ForecastConfig = Field(default_factory=ForecastConfig)
    grid_fees: GridFeeConfig = Field(default_factory=GridFeeConfig)
    grid_operator: GridOperatorConfig = Field(default_factory=GridOperatorConfig)
    nak: NakConfig = Field(default_factory=NakConfig)
    envelope: EnvelopeConfig = Field(default_factory=EnvelopeConfig)
    operator: OperatorConfig = Field(default_factory=OperatorConfig)
    profile_dirs: list[str] = Field(default_factory=list)  # zusätzliche Profilverzeichnisse
    database: str = "/var/lib/ems/ems.db"
    devices: list[DeviceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self):
        ids = [d.id for d in self.devices]
        if len(ids) != len(set(ids)):
            raise ValueError("Geräte-IDs müssen eindeutig sein")
        if self.pv_control.mode == "export_limit" and self.site.max_export_w is None and not self.envelope.enabled:
            raise ValueError("pv_control.mode=export_limit benötigt site.max_export_w oder die Hüllkurve")
        return self


# Abschnitte, die in der Datenbank gespeichert und über die Oberfläche geändert werden
SETTINGS_SECTIONS = {
    "site": SiteConfig, "pv_control": PvControlConfig, "battery_control": BatteryControlConfig, "peak": PeakConfig,
    "external": ExternalConfig, "mqtt": MqttConfig, "notify": NotifyConfig, "system": SystemConfig, "web": WebConfig,
    "prices": PriceConfig, "economy": EconomyConfig, "forecast": ForecastConfig, "grid_fees": GridFeeConfig,
    "grid_operator": GridOperatorConfig, "nak": NakConfig,
    "envelope": EnvelopeConfig, "operator": OperatorConfig,
}


def load_config(path: str | Path) -> Config:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Config.model_validate(data)
