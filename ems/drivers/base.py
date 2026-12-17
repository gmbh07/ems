"""Gemeinsame Treiber-Schnittstelle.

Einheitliche Vorzeichen-Konvention im gesamten EMS (die Treiber rechnen um):
  pv_power       W   PV-Erzeugung (DC), >= 0
  ac_power       W   AC-Leistung des Wechselrichters, + = Abgabe ins Hausnetz
  grid_power     W   Netzanschlusspunkt, + = Bezug, - = Einspeisung
  battery_power  W   + = Laden, - = Entladen
  battery_soc    %   Ladezustand
  rated_power    W   Nennleistung (AC)
  max_charge_w / max_discharge_w   W  maximale Lade-/Entladeleistung
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..modbus import ModbusConnection

CANONICAL = (
    "pv_power", "ac_power", "grid_power", "battery_power", "battery_soc",
    "rated_power", "max_charge_w", "max_discharge_w", "energy_total_wh",
)

CAP_PV_LIMIT = "pv_limit"
CAP_BATTERY = "battery_power"


class Driver(ABC):
    vendor: str = "generic"
    model: str = ""
    kind: str = "inverter"      # inverter | hybrid | meter
    verified: bool = True       # Registerkarte am echten Gerät verifiziert?

    def __init__(self, conn: ModbusConnection, unit_id: int, options: dict | None = None):
        self.conn = conn
        self.unit_id = unit_id
        self.options = options or {}
        self.capabilities: set[str] = set()
        self.last: dict[str, float | None] = {}   # letzte gelesene Werte (kanonisch + Rohpunkte)

    async def setup(self) -> None:
        """Einmalige Initialisierung (z. B. SunSpec-Modellerkennung)."""

    @abstractmethod
    async def read(self) -> dict[str, float | None]:
        """Liest alle Messwerte und gibt sie in kanonischer Form zurück."""

    async def set_pv_limit(self, watts: float | None, rated: float | None) -> None:
        """Wirkleistungsgrenze setzen (W). None = Begrenzung aufheben."""
        raise NotImplementedError

    async def set_battery_power(self, watts: float | None) -> None:
        """Batterieleistung vorgeben (+ laden / - entladen). None = Gerät zurück in Automatik."""
        raise NotImplementedError
