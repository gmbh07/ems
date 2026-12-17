"""Konfigurationsmodell (YAML -> Pydantic)."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


def _yaml_off(v):
    """YAML 1.1 liest ein unquotiertes `off` als False – das als "off" behandeln."""
    return "off" if v is False else v


class BatteryConfig(BaseModel):
    min_soc: float = 10.0          # % – unterhalb wird nicht mehr entladen
    max_soc: float = 100.0         # % – oberhalb wird nicht mehr geladen
    max_charge_w: float | None = None     # überschreibt den Gerätewert
    max_discharge_w: float | None = None
    capacity_wh: float | None = None


class DeviceControl(BaseModel):
    pv_limit: bool = True          # darf das EMS die PV-/Wirkleistung begrenzen?
    battery: bool = True           # darf das EMS die Batterie steuern?


class DeviceConfig(BaseModel):
    id: str
    name: str | None = None
    driver: str                    # "sunspec" oder Name eines Profils (ems/profiles/<name>.yaml)
    host: str
    port: int = 502
    unit_id: int | None = None     # None = Vorgabe aus dem Profil
    enabled: bool = True
    timeout_s: float = 3.0
    request_delay_ms: float | None = None   # Pause zwischen Anfragen (z. B. Huawei)
    kind: Literal["inverter", "hybrid", "meter"] | None = None  # überschreibt die Erkennung
    grid_meter: bool = False       # liefert dieses Gerät die Netzleistung am Netzanschlusspunkt?
    invert_grid: bool = False      # Vorzeichen der Netzleistung umdrehen
    rated_power_w: float | None = None      # Nennleistung überschreiben
    max_power_w: float | None = None        # fixe Obergrenze für dieses Gerät (W)
    control: DeviceControl = Field(default_factory=DeviceControl)
    battery: BatteryConfig = Field(default_factory=BatteryConfig)
    options: dict = Field(default_factory=dict)  # treiberspezifisch


class SiteConfig(BaseModel):
    control_interval_s: float = 2.0
    max_export_w: float | None = None   # Einspeisegrenze am Netzanschluss (0 = Nulleinspeisung)
    max_import_w: float | None = None   # Bezugsgrenze (Peak Shaving durch Batterie)


class PvControlConfig(BaseModel):
    mode: Literal["off", "fixed", "external", "export_limit"] = "off"
    _off = field_validator("mode", mode="before")(_yaml_off)
    fixed_limit_w: float | None = None   # Modus "fixed": Gesamtgrenze aller steuerbaren PV-WR
    gain: float = 0.7                    # Reglerverstärkung (0..1) im Modus export_limit
    ramp_up_w: float = 300.0             # max. Zusatz-Spielraum je Zyklus für Batterieladung (kleiner = weniger Einspeisespitzen, aber träger)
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


class ExternalConfig(BaseModel):
    timeout_s: float = 120.0             # externe Vorgabe verfällt nach dieser Zeit
    fallback: Literal["hold", "release", "fixed"] = "fixed"
    # hold   = letzte Vorgabe beibehalten
    # release = Begrenzung aufheben / Gerät in Automatik
    # fixed  = auf die fixed_* Werte aus pv_control/battery_control zurückfallen


class ApiConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    api_key: str | None = None           # wenn gesetzt: Header X-API-Key für schreibende Zugriffe


class MqttConfig(BaseModel):
    enabled: bool = False
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    topic_prefix: str = "ems"
    publish_interval_s: float = 5.0


class Config(BaseModel):
    site: SiteConfig = Field(default_factory=SiteConfig)
    pv_control: PvControlConfig = Field(default_factory=PvControlConfig)
    battery_control: BatteryControlConfig = Field(default_factory=BatteryControlConfig)
    external: ExternalConfig = Field(default_factory=ExternalConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    mqtt: MqttConfig = Field(default_factory=MqttConfig)
    profile_dirs: list[str] = Field(default_factory=list)  # zusätzliche Profilverzeichnisse
    devices: list[DeviceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self):
        ids = [d.id for d in self.devices]
        if len(ids) != len(set(ids)):
            raise ValueError("Geräte-IDs müssen eindeutig sein")
        if self.pv_control.mode == "export_limit" and self.site.max_export_w is None:
            raise ValueError("pv_control.mode=export_limit benötigt site.max_export_w")
        return self


def load_config(path: str | Path) -> Config:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Config.model_validate(data)
