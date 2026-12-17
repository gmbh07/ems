"""Treiber-Fabrik und Katalog aller unterstützten Geräte (für Auswahl-Menüs in der Oberfläche)."""
from __future__ import annotations

from ..config import DeviceConfig
from ..modbus import ConnectionPool
from .base import Driver
from .http_drivers import HTTP_DRIVERS
from .profile_driver import ProfileDriver, find_profile, list_profiles, load_profile
from .sunspec import SunSpecDriver

SUNSPEC_ENTRY = {
    "id": "sunspec", "name": "SunSpec (automatische Erkennung)", "vendor": "SunSpec",
    "kind": "inverter", "protocol": "modbus", "port": 502, "unit_id": 1, "verified": True,
    "source": "SunSpec-Standard",
    "hint": "Fronius, SolarEdge, SMA (Unit 126), Kostal (Port 1502, Unit 71), KACO, ABB/FIMER, "
            "Fronius Smart Meter (Unit 200)",
    "params": {}, "phase_switch": False, "controls": ["pv_limit", "battery_power"],
}

# Herstellerspezifische Einträge, die den SunSpec-Treiber mit passenden Voreinstellungen nutzen.
# Modelltyp "float" (111-113, 211-213) und "int+SF" (101-103, 201-203) werden automatisch erkannt.
_FRONIUS_SRC = "Fronius Modbus TCP & RTU / SunSpec-Dokumentation"
SUNSPEC_VARIANTS: dict[str, dict] = {
    "fronius_symo": {
        "name": "Symo / Primo / Eco (Datamanager, SunSpec)", "vendor": "Fronius", "kind": "inverter",
        "port": 502, "unit_id": 1, "controls": ["pv_limit"], "options": {"battery_control": False},
        "params": {"revert_timeout_s": {"type": "int", "default": 300, "label": "Rückfallzeit der Vorgaben",
                                        "help": "Sekunden; der Wechselrichter hebt Vorgaben danach selbst auf"}},
        "hint": "Datamanager-Weboberfläche → Einstellungen → Modbus: Datenausgabe über Modbus = TCP, Port 502, "
                "SunSpec Model Type = float (int+SF geht auch), 'Wechselrichter-Steuerung über Modbus' "
                "einschalten (für die Leistungsbegrenzung). Unit-ID = Wechselrichter-Nummer (meist 1). "
                "Der Fronius Smart Meter ist dann als eigenes Gerät mit Unit-ID 240 erreichbar.",
    },
    "fronius_gen24": {
        "name": "Symo GEN24 Plus / Primo GEN24 Plus (SunSpec)", "vendor": "Fronius", "kind": "hybrid",
        "port": 502, "unit_id": 1, "controls": ["pv_limit", "battery_power"], "options": {},
        "params": {
            "allow_grid_charge": {"type": "bool", "label": "Speicher darf aus dem Netz laden",
                                  "help": "setzt ChaGriSet bei Ladevorgaben (z. B. günstiger Nachtstrom)"},
            "revert_timeout_s": {"type": "int", "default": 300, "label": "Rückfallzeit der Vorgaben",
                                 "help": "Sekunden; der Wechselrichter hebt Vorgaben danach selbst auf"},
        },
        "hint": "Web-Interface des Wechselrichters → Kommunikation → Modbus: 'Slave als Modbus TCP' ein, Port 502, "
                "Zähleradresse 200, SunSpec Model Type = float, 'Wechselrichter-Steuerung' erlauben. "
                "Für Batterievorgaben unter Energiemanagement keine widersprechenden Zeitpläne setzen; "
                "Laden aus dem Netz nur, wenn dort erlaubt und unten freigegeben. "
                "Den Smart Meter als eigenes Gerät mit Unit-ID 200 anlegen.",
    },
    "fronius_smart_meter": {
        "name": "Smart Meter (über Wechselrichter, SunSpec)", "vendor": "Fronius", "kind": "meter",
        "port": 502, "unit_id": 200, "controls": [], "options": {},
        "hint": "IP-Adresse des Wechselrichters verwenden. Unit-ID 200 bei GEN24/Tauro, 240 bei Symo/Primo mit "
                "Datamanager. Als Netzanschlusspunkt einsetzen, wenn der Zähler am Einspeisepunkt sitzt.",
    },
    # Weitere SunSpec-Geräte (Voreinstellungen nach den evcc-Vorlagen)
    "fronius_argeno": {
        "name": "Argeno (SunSpec)", "vendor": "Fronius", "kind": "inverter", "port": 502, "unit_id": 1,
        "controls": ["pv_limit"], "options": {}, "source": "SunSpec; Voreinstellungen nach evcc-Vorlage fronius-argeno",
        "hint": "Modbus TCP am Wechselrichter aktivieren (Konfiguration → Kommunikation → Ethernet → Modbus TCP/UDP). "
                "Der Smart Meter IP ist ein eigenes Netzwerkgerät.",
    },
    "fronius_verto_plus": {
        "name": "Verto Plus (SunSpec)", "vendor": "Fronius", "kind": "hybrid", "port": 502, "unit_id": 1,
        "controls": ["pv_limit", "battery_power"], "options": {},
        "source": "SunSpec; Voreinstellungen nach evcc-Vorlage fronius-vertoplus",
        "hint": "Modbus TCP und Wechselrichter-Steuerung freigeben, SunSpec Model Type float. Den Zähler als eigenes "
                "Gerät mit Unit-ID 200 anlegen (weitere Zähler 201, 202 …).",
    },
    "kostal_plenticore": {
        "name": "Plenticore / Plenticore Plus (SunSpec)", "vendor": "Kostal", "kind": "hybrid", "port": 1502,
        "unit_id": 71, "controls": ["pv_limit", "battery_power"], "options": {},
        "source": "SunSpec; Voreinstellungen nach evcc-Vorlage kostal-plenticore-gen2",
        "hint": "Modbus TCP und SunSpec im Webinterface aktivieren (Port 1502, Unit-ID 71). Für Batterievorgaben "
                "„Externe Batteriesteuerung über Modbus“ mit dem Installateurzugang freischalten.",
    },
    "solaredge_sunspec": {
        "name": "Wechselrichter / Hybrid (SunSpec)", "vendor": "SolarEdge", "kind": "inverter", "port": 1502,
        "unit_id": 1, "controls": ["pv_limit"], "options": {"battery_control": False},
        "source": "SunSpec; Voreinstellungen nach evcc-Vorlage solaredge-inverter",
        "hint": "Modbus TCP am Wechselrichter aktivieren (SetApp/Display), Port 1502 (ältere Firmware 502). Es darf "
                "nur ein System gleichzeitig verbunden sein. Der SolarEdge-Zähler ist meist unter Unit-ID 1 im "
                "selben Gerät (SunSpec-Modell 203) erreichbar – als eigenes Gerät „SunSpec“ anlegen.",
    },
    "enphase_iq_gateway": {
        "name": "IQ Gateway (Modbus/SunSpec)", "vendor": "Enphase", "kind": "inverter", "port": 502, "unit_id": 1,
        "controls": ["pv_limit"], "options": {"battery_control": False},
        "source": "SunSpec; Voreinstellungen nach evcc-Vorlage enphase-modbus",
        "hint": "Die Modbus-Funktion des IQ Gateway muss vom Enphase-Support freigeschaltet werden.",
    },
}


def catalog(profile_dirs: list[str] | None = None) -> list[dict]:
    """Alle Treiber mit Metadaten für die Geräteauswahl."""
    out = [SUNSPEC_ENTRY]
    for name, v in SUNSPEC_VARIANTS.items():
        out.append({
            "id": name, "name": v["name"], "vendor": v["vendor"], "kind": v["kind"], "protocol": "modbus",
            "port": v["port"], "unit_id": v["unit_id"], "verified": True, "source": v.get("source", _FRONIUS_SRC),
            "hint": v["hint"], "params": v.get("params", {}), "phase_switch": False, "controls": v["controls"],
        })
    for name, p in list_profiles(profile_dirs).items():
        d = p.get("defaults") or {}
        out.append({
            "id": name, "name": p.get("name", name), "vendor": p.get("vendor", ""),
            "kind": p.get("kind", "inverter"), "protocol": "modbus",
            "port": int(d.get("port", 502)), "unit_id": int(d.get("unit_id", 1)),
            "verified": bool(p.get("verified", False)), "source": p.get("source", ""),
            "hint": p.get("hint", ""), "params": p.get("params") or {},
            "phase_switch": bool(p.get("phase_switch", False)),
            "controls": sorted((p.get("controls") or {}).keys()),
        })
        # Baugleiche Geräte anderer Marken (z. B. aus evcc-Vorlagen) unter ihrer eigenen Marke anbieten
        base = out[-1]
        for i, alias in enumerate(p.get("also") or [], 1):
            if isinstance(alias, dict) and alias.get("vendor"):
                out.append({**base, "id": f"{name}@{i}", "vendor": alias["vendor"],
                            "name": alias.get("name") or base["name"]})
    for name, h in HTTP_DRIVERS.items():
        out.append({
            "id": name, "name": h["name"], "vendor": h["vendor"], "kind": h["kind"], "protocol": "http",
            "port": h["port"], "unit_id": None, "verified": h["verified"], "source": h["source"],
            "hint": h.get("hint", ""), "params": h.get("params") or {},
            "phase_switch": h.get("phase_switch", False),
            "controls": h.get("controls", []),
        })
    return sorted(out, key=lambda e: (e["kind"], e["vendor"].lower(), e["name"].lower()))


def create_driver(cfg: DeviceConfig, pool: ConnectionPool, profile_dirs: list[str] | None = None) -> Driver:
    if cfg.driver in HTTP_DRIVERS:
        return HTTP_DRIVERS[cfg.driver]["cls"](cfg.host, cfg.port or HTTP_DRIVERS[cfg.driver]["port"], cfg.options)
    if cfg.driver == "sunspec" or cfg.driver in SUNSPEC_VARIANTS:
        v = SUNSPEC_VARIANTS.get(cfg.driver, {})
        delay = (cfg.request_delay_ms or 0) / 1000
        conn = pool.get(cfg.host, cfg.port or v.get("port", 502), cfg.timeout_s, delay)
        unit = cfg.unit_id if cfg.unit_id is not None else v.get("unit_id", 1)
        return SunSpecDriver(conn, unit, {**v.get("options", {}), **(cfg.options or {})})
    profile = load_profile(find_profile(cfg.driver, profile_dirs))
    d = profile.get("defaults") or {}
    delay_ms = cfg.request_delay_ms if cfg.request_delay_ms is not None else d.get("request_delay_ms", 0)
    conn = pool.get(cfg.host, cfg.port or int(d.get("port", 502)), cfg.timeout_s, delay_ms / 1000)
    unit = cfg.unit_id if cfg.unit_id is not None else int(d.get("unit_id", 1))
    return ProfileDriver(conn, unit, cfg.options, profile)
