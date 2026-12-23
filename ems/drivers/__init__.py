"""Treiber-Fabrik und Katalog aller unterstützten Geräte (für Auswahl-Menüs in der Oberfläche)."""
from __future__ import annotations

from ..config import DeviceConfig
from ..modbus import ConnectionPool
from .base import Driver
from .http_drivers import HTTP_DRIVERS
from .loxone import LOXONE_DRIVERS
from .mqtt_drivers import GoeMqtt
from .profile_driver import ProfileDriver, find_profile, list_profiles, load_profile
from .sunspec import OpenDTUSunSpec, SunSpecDriver

HTTP_DRIVERS["goe_mqtt"]["cls"] = GoeMqtt
HTTP_DRIVERS.update(LOXONE_DRIVERS)

# Anzeigenamen der Verbindungsarten
PROTOCOL_LABELS = {
    "modbus": "Modbus TCP", "sunspec": "SunSpec (Modbus TCP)", "http": "HTTP (lokale API)",
    "mqtt": "MQTT", "ocpp": "OCPP 1.6J / 2.0.1",
}

# Wallboxen, die als OCPP-1.6J-Ladepunkt an das EMS angebunden werden können (Hersteller, Modellbezeichnung)
OCPP_WALLBOXES = [
    ("ABB", "Terra AC"), ("ABL", "eMH1 / eMH2 / eM4"), ("Alfen", "Eve Single / Double"), ("Compleo", "eBox"),
    ("Elinta", "eCharge"), ("Ensto", "Chago / One"), ("EVBox", "Elvi / BusinessLine"),
    ("go-e", "go-e Charger Gemini / HOMEfix"), ("Hardy Barth", "cPH2 / Salia"), ("KEBA", "KeContact P30 / P40"),
    ("Mennekes", "AMTRON Professional / Compact 2.0s"), ("Phoenix Contact", "CHARX"),
    ("Schneider Electric", "EVlink Pro AC"), ("Vestel", "EVC04"), ("Wallbox", "Pulsar Plus / Copper SB"),
    ("Webasto", "Unite / Next"),
]

# Wechselrichter mit SunSpec-Schnittstelle ohne eigenen Eintrag (Hersteller, Unit-ID, Hinweis)
SUNSPEC_VENDORS = [
    ("SMA", 126, "SunSpec-Profil der SMA-Geräte: Modbus TCP aktivieren (Sunny Portal / Installationsassistent), "
                 "Unit-ID 126."),
    ("KACO", 1, "Modbus TCP am Wechselrichter einschalten; SunSpec-Basisadresse 40001."),
    ("FIMER", 1, "ABB/FIMER UNO/TRIO/PVS: Modbus TCP (SunSpec) im Webserver aktivieren."),
]


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")

# Leistungsangaben, die SunSpec-Geräte selbst melden (Modelle 120 und 124); sie sind dann keine Pflichtangaben
_SUPPLIES = ["rated_power", "max_charge_w", "max_discharge_w"]
SUNSPEC_ENTRY = {
    "id": "sunspec", "name": "SunSpec (automatische Erkennung)", "vendor": "SunSpec",
    "kind": "inverter", "protocol": "modbus", "port": 502, "unit_id": 1, "verified": True,
    "source": "SunSpec-Standard",
    "hint": "Fronius, SolarEdge, SMA (Unit 126), Kostal (Port 1502, Unit 71), KACO, ABB/FIMER, "
            "Fronius Smart Meter (Unit 200)",
    "params": {}, "phase_switch": False, "controls": ["pv_limit", "battery_power"], "supplies": _SUPPLIES,
}

# Herstellerspezifische Einträge, die den SunSpec-Treiber mit passenden Voreinstellungen nutzen.
# Modelltyp "float" (111-113, 211-213) und "int+SF" (101-103, 201-203) werden automatisch erkannt.
_FRONIUS_SRC = "Fronius Modbus TCP & RTU / SunSpec-Dokumentation"
SUNSPEC_VARIANTS: dict[str, dict] = {
    "fronius_symo": {
        "name": "Symo / Primo / Eco (Datamanager, SunSpec)", "vendor": "Fronius", "kind": "inverter",
        "port": 502, "unit_id": 1, "controls": ["pv_limit"], "options": {"battery_control": False},
        "params": {"revert_timeout_s": {"type": "int", "default": 300, "label": "Rückfallzeit der Vorgaben",
                                        "help": "Sekunden ohne EMS, nach denen der Wechselrichter Vorgaben selbst aufhebt; 0 = Vorgabe bleibt (ausfallsicher, wenn der Wechselrichter das unterstützt)"}},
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
                                 "help": "Sekunden ohne EMS, nach denen der Wechselrichter Vorgaben selbst aufhebt; 0 = Vorgabe bleibt (ausfallsicher, wenn der Wechselrichter das unterstützt)"},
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
                "Datamanager. Als Netzanschlusspunkt einsetzen, wenn der Zähler am Einspeisepunkt sitzt. "
                "Weitere Smart Meter am RS485-Bus (Unterzähler) haben eigene Unit-IDs: 201, 202 … bzw. 241, 242 … – "
                "die Gerätesuche findet sie automatisch; jeden als eigenes Gerät (Rolle Unterverteilung) anlegen.",
    },
    # Weitere SunSpec-Geräte mit passenden Voreinstellungen
    "fronius_argeno": {
        "name": "Argeno (SunSpec)", "vendor": "Fronius", "kind": "inverter", "port": 502, "unit_id": 1,
        "controls": ["pv_limit"], "options": {}, "source": "SunSpec-Standard",
        "hint": "Modbus TCP am Wechselrichter aktivieren (Konfiguration → Kommunikation → Ethernet → Modbus TCP/UDP). "
                "Der Smart Meter IP ist ein eigenes Netzwerkgerät.",
    },
    "fronius_verto_plus": {
        "name": "Verto Plus (SunSpec)", "vendor": "Fronius", "kind": "hybrid", "port": 502, "unit_id": 1,
        "controls": ["pv_limit", "battery_power"], "options": {},
        "source": "SunSpec-Standard",
        "hint": "Modbus TCP und Wechselrichter-Steuerung freigeben, SunSpec Model Type float. Den Zähler als eigenes "
                "Gerät mit Unit-ID 200 anlegen (weitere Zähler 201, 202 …).",
    },
    "kostal_plenticore": {
        "name": "Plenticore / Plenticore Plus (SunSpec)", "vendor": "Kostal", "kind": "hybrid", "port": 1502,
        "unit_id": 71, "controls": ["pv_limit", "battery_power"], "options": {},
        "source": "SunSpec-Standard",
        "hint": "Modbus TCP und SunSpec im Webinterface aktivieren (Port 1502, Unit-ID 71). Für Batterievorgaben "
                "„Externe Batteriesteuerung über Modbus“ mit dem Installateurzugang freischalten.",
    },
    "solaredge_sunspec": {
        "name": "Wechselrichter / Hybrid (SunSpec)", "vendor": "SolarEdge", "kind": "inverter", "port": 1502,
        "unit_id": 1, "controls": ["pv_limit"], "options": {"battery_control": False},
        "source": "SunSpec-Standard",
        "hint": "Modbus TCP am Wechselrichter aktivieren (SetApp/Display), Port 1502 (ältere Firmware 502). Es darf "
                "nur ein System gleichzeitig verbunden sein. Der SolarEdge-Zähler ist meist unter Unit-ID 1 im "
                "selben Gerät (SunSpec-Modell 203) erreichbar – als eigenes Gerät „SunSpec“ anlegen.",
    },
    "opendtu_sunspec": {
        "name": "OpenDTU (Modbus TCP / SunSpec, Summe aller Wechselrichter)", "vendor": "OpenDTU",
        "kind": "inverter", "port": 502, "unit_id": 125, "controls": ["pv_limit"], "options": {"battery_control": False},
        "source": "OpenDTU Modbus-Server (SunSpec-Modelle 113, 120, 123)", "group": "opendtu", "verified": False,
        "hint": "Benötigt eine OpenDTU-Firmware mit Modbus-Server (Einstellungen → Modbus: „Modbus TCP aktivieren“, "
                "Port 502). Unit-ID 125 liefert die Summe aller Wechselrichter als SunSpec-Wechselrichter "
                "(Leistung, Ertrag, DC-Leistung). Leistung begrenzen: nur mit einer Firmware, die unter Einstellungen → "
                "Modbus „Leistungsbegrenzung über Modbus erlauben“ anbietet; sonst die Variante „Web-API“ verwenden. "
                "Standardmäßig erlaubt die OpenDTU nur einen Modbus-Client gleichzeitig. Ohne Modbus-Firmware "
                "die Variante „Web-API“ verwenden.",
    },
    "enphase_iq_gateway": {
        "name": "IQ Gateway (Modbus/SunSpec)", "vendor": "Enphase", "kind": "inverter", "port": 502, "unit_id": 1,
        "controls": ["pv_limit"], "options": {"battery_control": False},
        "source": "SunSpec-Standard",
        "hint": "Die Modbus-Funktion des IQ Gateway muss vom Enphase-Support freigeschaltet werden.",
    },
}


def catalog(profile_dirs: list[str] | None = None) -> list[dict]:
    """Alle Treiber mit Metadaten für die Geräteauswahl.

    protocol/protocol_label: Verbindungsart; alternatives: andere Einträge, mit denen dasselbe Gerät über eine
    andere Verbindungsart angebunden werden kann (gleiche Gruppe oder herstellerweite OCPP-/SunSpec-Anbindung).
    """
    out = [{**SUNSPEC_ENTRY, "protocol": "sunspec"}]
    for name, v in SUNSPEC_VARIANTS.items():
        out.append({
            "id": name, "name": v["name"], "vendor": v["vendor"], "kind": v["kind"], "protocol": "sunspec",
            "port": v["port"], "unit_id": v["unit_id"], "verified": v.get("verified", True), "source": v.get("source", _FRONIUS_SRC),
            "hint": v["hint"], "params": v.get("params", {}), "phase_switch": False, "controls": v["controls"],
            "group": v.get("group"), "supplies": _SUPPLIES,
        })
    for vendor, unit, hint in SUNSPEC_VENDORS:
        out.append({**SUNSPEC_ENTRY, "id": f"sunspec@{_slug(vendor)}", "vendor": vendor, "protocol": "sunspec",
                    "name": "Wechselrichter / Hybrid (SunSpec, automatische Erkennung)", "unit_id": unit,
                    "hint": hint})
    for name, p in list_profiles(profile_dirs).items():
        d = p.get("defaults") or {}
        out.append({
            "id": name, "name": p.get("name", name), "vendor": p.get("vendor", ""),
            "kind": p.get("kind", "inverter"), "protocol": "modbus",
            "port": int(d.get("port", 502)), "unit_id": int(d.get("unit_id", 1)),
            "verified": bool(p.get("verified", False)), "source": p.get("source", ""),
            "hint": p.get("hint", ""), "params": p.get("params") or {},
            "phase_switch": bool(p.get("phase_switch", False)),
            "controls": sorted((p.get("controls") or {}).keys()), "group": p.get("group"),
            "supplies": [k for k in _SUPPLIES if str((p.get("values") or {}).get(k, "0")).strip() != "0"],
        })
        # Baugleiche Geräte anderer Marken unter ihrer eigenen Marke anbieten
        base = out[-1]
        for i, alias in enumerate(p.get("also") or [], 1):
            if isinstance(alias, dict) and alias.get("vendor"):
                out.append({**base, "id": f"{name}@{i}", "vendor": alias["vendor"], "group": None,
                            "name": alias.get("name") or base["name"]})
    for name, h in HTTP_DRIVERS.items():
        out.append({
            "id": name, "name": h["name"], "vendor": h["vendor"], "kind": h["kind"],
            "protocol": h.get("protocol", "http"),
            "port": h["port"], "unit_id": None, "verified": h["verified"], "source": h["source"],
            "hint": h.get("hint", ""), "params": h.get("params") or {},
            "phase_switch": h.get("phase_switch", False),
            "controls": h.get("controls", []), "group": h.get("group"), "supplies": _SUPPLIES,
        })
    out.append(_ocpp_entry("ocpp", "OCPP", "OCPP-1.6J-Wallbox (alle Hersteller)"))
    for vendor, model in OCPP_WALLBOXES:
        out.append(_ocpp_entry(f"ocpp@{_slug(vendor)}", vendor, f"{model} (OCPP)"))

    def kind_class(e):
        return "inverter" if e["kind"] in ("inverter", "hybrid") else e["kind"]

    def generic(e):
        return e["id"].split("@")[0] in ("ocpp", "sunspec")

    for e in out:
        e["protocol_label"] = PROTOCOL_LABELS.get(e["protocol"], e["protocol"])
        alts = []
        for o in out:
            if o is e:
                continue
            same_group = e.get("group") and o.get("group") == e["group"]
            same_vendor = (o["vendor"].lower() == e["vendor"].lower() and kind_class(o) == kind_class(e)
                           and (generic(o) or generic(e)) and e["vendor"] not in ("OCPP", "SunSpec"))
            if same_group or same_vendor:
                alts.append(o["id"])
        e["alternatives"] = alts
    return sorted(out, key=lambda e: (e["kind"], e["vendor"].lower(), e["name"].lower()))


def _ocpp_entry(id_: str, vendor: str, name: str) -> dict:
    return {
        "id": id_, "name": name, "vendor": vendor, "kind": "wallbox", "protocol": "ocpp", "port": None,
        "unit_id": None, "verified": False, "source": "OCPP 1.6J / 2.0.1 (Open Charge Alliance)", "group": None,
        "phase_switch": False, "controls": ["charge"],
        "params": {
            "phase_switch": {"label": "Phasenumschaltung über Ladeprofil (numberOfPhases)", "type": "bool",
                             "default": False},
            "connector": {"label": "Anschluss (Connector)", "type": "int", "default": 1},
            "password": {"label": "Passwort (Basic-Auth, optional)", "type": "str", "default": ""},
            "remote_start": {"label": "Ladevorgang per RemoteStart freigeben", "type": "bool", "default": True},
        },
        "hint": "Die Wallbox verbindet sich selbst mit dem EMS: in ihrer Weboberfläche/App als OCPP-Server "
                "(Backend, Central System) ws://<EMS-Adresse>:<Port>/ocpp/<Ladepunkt-ID> eintragen, OCPP 1.6J oder 2.0.1. "
                "Eine Wallbox kann nur mit einem OCPP-Backend verbunden sein – ein Cloud-Backend ist dann nicht "
                "mehr aktiv. Nach dem Verbinden erscheint die Wallbox auch in der Gerätesuche.",
    }


def create_driver(cfg: DeviceConfig, pool: ConnectionPool, profile_dirs: list[str] | None = None) -> Driver:
    base = cfg.driver.split("@")[0]
    if base == "ocpp":
        from ..ocpp import OcppDriver
        vendor = next((v for v, _ in OCPP_WALLBOXES if _slug(v) == cfg.driver.partition("@")[2]), "OCPP")
        return OcppDriver(cfg.host, cfg.options, vendor=vendor)
    if cfg.driver in HTTP_DRIVERS:
        return HTTP_DRIVERS[cfg.driver]["cls"](cfg.host, cfg.port or HTTP_DRIVERS[cfg.driver]["port"], cfg.options)
    if base == "sunspec" or cfg.driver in SUNSPEC_VARIANTS:
        v = SUNSPEC_VARIANTS.get(cfg.driver, {})
        delay = (cfg.request_delay_ms or 0) / 1000
        conn = pool.get(cfg.host, cfg.port or v.get("port", 502), cfg.timeout_s, delay)
        unit = cfg.unit_id if cfg.unit_id is not None else v.get("unit_id", 1)
        cls = OpenDTUSunSpec if cfg.driver == "opendtu_sunspec" else SunSpecDriver
        return cls(conn, unit, {**v.get("options", {}), **(cfg.options or {})})
    profile = load_profile(find_profile(cfg.driver, profile_dirs))
    d = profile.get("defaults") or {}
    delay_ms = cfg.request_delay_ms if cfg.request_delay_ms is not None else d.get("request_delay_ms", 0)
    conn = pool.get(cfg.host, cfg.port or int(d.get("port", 502)), cfg.timeout_s, delay_ms / 1000)
    unit = cfg.unit_id if cfg.unit_id is not None else int(d.get("unit_id", 1))
    return ProfileDriver(conn, unit, cfg.options, profile)
