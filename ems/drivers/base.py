"""Gemeinsame Treiber-Schnittstelle.

Einheitliche Vorzeichen-Konvention im gesamten EMS (die Treiber rechnen um):
  pv_power         W   PV-Erzeugung (DC), >= 0
  ac_power         W   AC-Leistung des Wechselrichters, + = Abgabe ins Hausnetz
  grid_power       W   Netzanschlusspunkt, + = Bezug, - = Einspeisung (Altname für Zähler-"power")
  power            W   Zähler: + = Bezug/Verbrauch durch den Zähler, - = Rückspeisung
                       Wallbox/Heizstab/Schalter: aktuelle Leistungsaufnahme
  battery_power    W   + = Laden, - = Entladen
  battery_soc      %   Ladezustand
  rated_power      W   Nennleistung (AC)
  temperature      °C  Gerätetemperatur (z. B. Wechselrichter, Wassertemperatur beim Heizstab)
  energy_total_wh  Wh  Zählerstand Erzeugung bzw. Verbrauch
  energy_import_wh / energy_export_wh   Zählerstände (Zähler)
  current_l1..3 A, voltage_l1..3 V, power_l1..3 W
  status           Wallbox: 0 kein Fahrzeug, 1 verbunden, 2 lädt, 3 Fehler
  enabled          Wallbox/Schalter: 0/1
  phases           Wallbox: aktive Phasen (1 oder 3)
  max_current      Wallbox: eingestellter Ladestrom A

Steuerbefehle (Driver.control):
  pv_limit       {watts, rated}      Wirkleistungsgrenze
  battery_power  {watts}             + laden / - entladen
  charge         {enabled, amps, phases}   Wallbox (phases 0 = unverändert)
  power          {watts}             Heizstab, stufenlose Leistung
  switch         {on}                Relais/Schalter
  params None = Steuerung freigeben (Gerät zurück in Eigenregelung)
"""
from __future__ import annotations

from abc import ABC, abstractmethod

CANONICAL = (
    "pv_power", "ac_power", "grid_power", "power", "battery_power", "battery_soc",
    "rated_power", "max_charge_w", "max_discharge_w", "temperature",
    "energy_total_wh", "energy_import_wh", "energy_export_wh",
    "current_l1", "current_l2", "current_l3", "voltage_l1", "voltage_l2", "voltage_l3",
    "power_l1", "power_l2", "power_l3", "frequency", "reactive_power", "power_factor",
    "status", "enabled", "phases", "max_current", "session_energy_wh",
    # Speicherdetails (Hybrid-Wechselrichter / BMS), soweit das Gerät sie liefert
    "battery_voltage", "battery_current", "battery_temperature", "battery_soh",
    "battery_capacity_wh", "battery_charge_wh", "battery_discharge_wh",
    "battery_cell_v_min", "battery_cell_v_max",
)

class Driver(ABC):
    vendor: str = "generic"
    model: str = ""
    kind: str = "inverter"      # Kategorie: inverter | hybrid | meter | wallbox | heater | switch
    limit_is_ac: bool = False   # PV-Begrenzung wirkt auf die AC-Abgabe (DC-gekoppelter Speicher lädt daran vorbei)
    verified: bool = True       # Registerkarte am echten Gerät verifiziert?

    def __init__(self, options: dict | None = None):
        self.options = options or {}
        self.capabilities: set[str] = set()
        self.last: dict = {}    # letzte gelesene Werte (kanonisch + Rohpunkte)
        self.info: dict[str, str] = {}          # Geräteangaben (Firmware, Seriennummer, Status …)
        self.messages: list[dict] = []          # aktuelle Meldungen des Geräts: {level: info|warn|error, text}
        self.supports_phase_switch = False
        self.battery_modes: tuple[int, ...] = ()  # für battery_mode: unterstützte Betriebsarten

    async def setup(self) -> None:
        """Einmalige Initialisierung (z. B. SunSpec-Modellerkennung)."""

    @abstractmethod
    async def read(self) -> dict[str, float | None]:
        """Liest alle Messwerte und gibt sie in kanonischer Form zurück."""

    async def control(self, name: str, params: dict | None) -> None:
        """Steuerbefehl ausführen; params None = freigeben."""
        raise NotImplementedError(name)

    async def read_gridcode(self) -> dict | None:
        """Netzrelevante Einstellungen (Kennlinien, Abschaltwerte) lesen – None, wenn das Gerät das nicht kann."""
        return None

    def limit_revert_s(self) -> int | None:
        """Nach wie vielen Sekunden ohne EMS der Wechselrichter eine Leistungsgrenze selbst aufhebt
        (0 = hält sie, None = unbekannt)."""
        return None

    def control_refresh_s(self, name: str) -> float:
        """Intervall, in dem ein Befehl zyklisch wiederholt werden muss (Watchdog im Gerät)."""
        return 0.0

    def control_min_write_s(self, name: str) -> float | None:
        """Mindestabstand zwischen zwei Befehlen laut Hersteller (None = allgemeine Vorgabe)."""
        return None

    async def close(self) -> None:
        pass
