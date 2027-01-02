"""Berechtigungen je Menüpunkt.

Ein Berechtigungsmodell legt für jeden Menüpunkt (auch Unterpunkte) fest: kein Zugriff, „read“ (lesen) oder „write“
(ändern). Fest eingebaut sind Administrator (alles) und Betrachter; eigene Modelle liegen in der Tabelle perm_models.

Geprüft wird hier am Server: Jede Schnittstelle gehört zu einem oder mehreren Menüpunkten (RULES), es genügt das Recht auf
einem davon. Was hier nicht steht, darf nur der Administrator. Die Oberfläche blendet zusätzlich aus, was nicht geht.
"""
from __future__ import annotations

from .dbexport import clean

LEVELS = {"read": 1, "write": 2}
ANY = "*"                                    # jeder angemeldete Benutzer
# Menüpunkte: Kennung, Name, übergeordneter Punkt (gleiche Reihenfolge und Kennungen wie PAGES in static/app.mjs)
PAGES = [
    ("overview", "Übersicht", None),
    ("energy", "Energie", None), ("energy-compare", "Vergleich & Analyse", "energy"), ("energy-import", "Datenimport", "energy"),
    ("economy", "Wirtschaftlichkeit", None), ("economy-invest", "Investitionen", "economy"),
    ("economy-tariffs", "Strompreise & Tarife", "economy"), ("economy-feedin", "Einspeisevergütung", "economy"),
    ("economy-communities", "Gemeinschaften", "economy"), ("economy-costs", "Kostenstellen", "economy"),
    ("economy-gridfees", "Netzentgelte", "economy"), ("economy-documents", "Belege", "economy"),
    ("history", "Verlauf", None),
    ("devices", "Geräte", None), ("assign", "Zuordnung", "devices"), ("scanner", "Modbus-Scanner", "devices"),
    ("vehicles", "Fahrzeuge & Ladekarten", "devices"),
    ("control", "Regelung", None), ("control-pv", "PV-Begrenzung", "control"), ("control-battery", "Speicher", "control"),
    ("control-peak", "Netzspitze", "control"), ("control-wallbox", "Wallboxen", "control"),
    ("control-loads", "Verbraucher", "control"), ("control-logic", "Logik & Regeln", "control"),
    ("control-forecast", "Prognose", "control"), ("control-gridop", "Netzbetreiber", "control"),
    ("control-nak", "Netzanschluss (NAK)", "control"),
    ("alerts", "Alarme", None), ("events", "Ereignisse", None), ("notices", "Meldungsarchiv", "events"),
    ("users", "Benutzer", None),
    ("api", "API", None), ("modbusserver", "Modbus-Server", "api"), ("loxone", "Loxone", "api"),
    ("system", "System", None), ("system-update", "Update", "system"), ("setup", "Einrichtung", "system"),
    ("colors", "Farben", "system"),
]
PAGE_IDS = [p[0] for p in PAGES]
# Höchstens dieses Recht lässt sich vergeben. Wer Benutzer anlegt, könnte sich selbst jedes Recht geben, und der
# Einrichtungsassistent ändert alle Bereiche: beides bleibt beim Administrator.
MAX_LEVEL = {"users": "read", "setup": None}
# Nur anzeigen: hier gibt es nichts zu ändern
VIEW_ONLY = {"energy", "history", "events", "control-loads"}

VIEWER = {p: "read" for p in ("overview", "energy", "energy-compare", "economy", "economy-communities", "economy-costs",
                              "economy-gridfees", "history", "devices", "vehicles", "events", "notices")}
BUILTIN = {"admin": {"name": "Administrator", "perms": {p: "write" for p in PAGE_IDS}},
           "viewer": {"name": "Betrachter", "perms": VIEWER}}

ECO = "economy economy-invest economy-tariffs economy-feedin economy-communities economy-costs economy-gridfees"
CONTROL = "control control-pv control-battery control-peak control-wallbox control-loads"
DOCS = "economy-documents control-nak"             # welche Belege, prüft api.py nach Art der Unterlage

# (Methoden, Pfade der Schnittstelle, Menüpunkte). GET verlangt „lesen“, alles andere „ändern“.
_TABLE = [
    ("GET", "/api/auth/state /api/settings /api/notices /api/pv-modules", ANY),
    ("PUT", "/api/auth/password /api/auth/menu-order /api/auth/design /api/auth/account", ANY),
    ("POST", "/api/auth/recovery", ANY),
    ("PUT", "/api/settings/{section}", ANY),       # je Abschnitt bzw. Feld: SECTIONS
    ("GET", "/api/users /api/perm-models", "users"),
    ("GET", "/api/status", f"overview devices api {CONTROL} economy-gridfees"),
    ("GET", "/metrics", "overview"),
    ("GET", "/api/energy", "overview energy"),
    ("GET", "/api/history", "overview history"),
    ("GET", "/api/history/daily", "overview control-wallbox"),
    ("GET", "/api/series", "history"),
    ("PUT", "/api/devices/{dev_id}/mode", "overview devices"),
    ("GET", "/api/analysis", "energy-compare"),
    ("PUT DELETE", "/api/notices", "notices economy energy-compare"),
    ("GET", "/api/events", "events"),
    # Geräte
    ("GET", "/api/catalog", "devices scanner"),
    ("GET", "/api/devices /api/devices/{dev_id}", "devices alerts control-battery control-gridop control-wallbox"),
    ("GET", "/api/devices/{dev_id}/backup", "devices control-battery"),
    ("GET", "/api/devices/{dev_id}/smart1/inventory /api/devices/{dev_id}/smart1/config /api/discovery", "devices"),
    ("POST", "/api/devices /api/devices/test /api/devices/compat /api/devices/{dev_id}/smart1/apply "
             "/api/smart1/config/upload /api/smart1/config/apply /api/discovery", "devices"),
    ("PUT", "/api/devices/{dev_id}", "devices control-wallbox"),        # Wallboxen: nur Ladeeinstellungen, siehe api.py
    ("PUT", "/api/devices/{dev_id}/control /api/devices/{dev_id}/function /api/discovery/networks", "devices"),
    ("DELETE", "/api/devices/{dev_id} /api/discovery", "devices"),
    ("GET PUT", "/api/assignments", "assign"),
    ("GET POST DELETE", "/api/scan", "scanner"),
    ("GET", "/api/scan/results /api/profiles/{pid} /api/profiles/{pid}/yaml", "scanner"),
    ("POST", "/api/scan/refresh", "scanner"),
    ("GET PUT", "/api/profiles/custom", "scanner"),
    ("DELETE", "/api/profiles/custom/{pid}", "scanner"),
    ("GET PUT", "/api/vehicles", "vehicles"),
    ("GET", "/api/charge-sessions", "vehicles"),
    ("PUT", "/api/devices/{dev_id}/vehicle", "vehicles"),
    ("DELETE", "/api/vehicles/seen/{token}", "vehicles"),
    # Regelung
    ("GET", "/api/setpoints", "control"),
    ("POST DELETE", "/api/setpoints", "control"),
    ("PUT", "/api/modes", "control"),
    ("GET", "/api/nak", "control control-nak"),
    ("POST", "/api/nak/apply /api/nak/protocol /api/operator/envelope /api/forms/{did}/fill", "control-nak"),
    ("GET", "/api/nak/protocols /api/nak/protocol/{pid} /api/operator /api/forms/{did}", "control-nak"),
    ("DELETE", "/api/nak/protocol/{pid}", "control-nak"),
    ("GET", "/api/grid_operator", "control-gridop"),
    ("POST", "/api/grid_operator/test", "control-gridop"),
    ("GET PUT", "/api/logic", "control-logic"),
    ("GET", "/api/logic/status", "control-logic"),
    ("GET", "/api/logic/catalog", "control-logic devices"),
    ("GET", "/api/logic/sources", "control-logic control-gridop"),
    ("POST", "/api/logic/{bid}/param", "control-logic"),
    ("GET", "/api/peak /api/peak/history", "control-peak"),
    ("GET", "/api/forecast", "overview control-forecast"),
    ("GET", "/api/forecast/accuracy /api/forecast/day /api/forecast/log-range", "control-forecast"),
    ("POST", "/api/forecast/geocode /api/forecast/refresh /api/forecast/recalculate", "control-forecast"),
    # Wirtschaftlichkeit
    ("GET", "/api/economy", ECO),
    ("GET", "/api/economy/zero", "economy-communities"),
    ("PUT", "/api/economy/zero/paid", "economy-communities"),
    ("POST", "/api/economy/egaustria/connect /api/economy/egaustria/sync /api/economy/eginfo/connect "
             "/api/economy/eginfo/sync /api/economy/invoice", "economy-communities"),
    ("DELETE", "/api/economy/egaustria /api/economy/eginfo", "economy-communities"),
    ("GET", "/api/economy/devices", "economy-costs"),
    ("GET POST", "/api/economy/oemag", "economy-feedin"),
    ("DELETE", "/api/economy/oemag/{number}", "economy-feedin"),
    ("POST", "/api/economy/market/check", "economy-feedin"),
    ("GET", "/api/economy/loadprofile /api/prices", "economy-tariffs"),
    ("POST", "/api/prices/check /api/prices/candidates", "economy-tariffs"),
    ("PUT", "/api/prices/entries", "economy-tariffs"),
    ("DELETE", "/api/prices/entries/{key}/{ts}", "economy-tariffs"),
    ("GET", "/api/gridfees /api/gridfees/months /api/documents/fixed", "economy-gridfees"),
    ("POST", "/api/gridfees/detect /api/gridfees/refresh", "economy-gridfees"),
    ("GET", "/api/documents /api/documents/zip", "economy-documents"),
    ("POST", "/api/documents/apply", "economy-documents"),
    ("POST", "/api/documents", DOCS),
    ("GET", "/api/documents/{did}/file", DOCS),
    ("PATCH DELETE", "/api/documents/{did}", DOCS),
    # Datenimport
    ("GET", "/api/history/imports /api/history/influx /api/history/influx/buckets /api/history/influx/measurements "
            "/api/history/influx/info", "energy-import"),
    ("POST", "/api/history/import/preview /api/history/import /api/history/influx/run", "energy-import"),
    ("PUT", "/api/history/influx/connections /api/history/influx/mapping", "energy-import"),
    ("DELETE", "/api/history/imports/{iid} /api/history/influx/connections/{cid}", "energy-import"),
    # Alarme, Schnittstellen, System
    ("GET POST", "/api/alerts", "alerts"),
    ("PUT DELETE", "/api/alerts/{aid}", "alerts"),
    ("POST", "/api/notify/test", "alerts"),
    ("GET", "/api/integrations /api/docs /api/openapi.json", "api"),
    ("GET POST", "/api/https", "system"),
    ("POST", "/api/integrations/smart1/connect /api/integrations/smart1/sync", "api"),
    ("PUT", "/api/integrations/smart1", "api assign"),
    ("DELETE", "/api/integrations/smart1 /api/integrations/smart1/imported", "api"),
    ("GET", "/api/system/api_keys", "api loxone"),
    ("GET PUT", "/api/modbus-server", "modbusserver"),
    ("GET", "/api/modbus-server/sources /api/modbus-server/export", "modbusserver"),
    ("POST", "/api/modbus-server/auto", "modbusserver"),
    ("GET PUT", "/api/loxone", "loxone"),
    ("POST", "/api/loxone/template /api/loxone/miniserver", "loxone"),
    ("GET", "/api/system", "system"),
    ("GET", "/api/system/update /api/system/update/versions /api/system/update/changes", "system-update"),
    ("POST", "/api/system/update /api/system/update/check", "system-update"),
]
RULES = {(m, path): ANY if pages == ANY else tuple(pages.split())
         for methods, paths, pages in _TABLE for m in methods.split() for path in paths.split()}
RULES_READ = {("POST", "/api/analysis/compare"): ("energy-compare",)}         # Abfragen, die nur rechnen
# Bewusst nur für den Administrator: enthalten Zugangsdaten bzw. vergeben Zugang
ADMIN_ONLY = {("POST", "/api/users"), ("PUT", "/api/users/{uid}"), ("DELETE", "/api/users/{uid}"),
              ("POST", "/api/perm-models"), ("PUT", "/api/perm-models/{mid}"), ("DELETE", "/api/perm-models/{mid}"),
              ("POST", "/api/system/api_keys"), ("PUT", "/api/system/api_keys/{kid}"),
              ("DELETE", "/api/system/api_keys/{kid}"), ("GET", "/api/system/backup"), ("GET", "/api/system/dbexport")}

# Einstellungen: Abschnitt → Menüpunkte, bei geteilten Abschnitten je Feld
SECTIONS: dict[str, tuple | dict[str, tuple]] = {
    "site": ("control",), "external": ("control",), "pv_control": ("control-pv",), "battery_control": ("control-battery",),
    "peak": ("control-peak",), "forecast": ("control-forecast",), "grid_operator": ("control-gridop",),
    "nak": ("control-nak",), "envelope": ("control-nak",), "operator": ("control-nak",),
    "prices": ("economy-tariffs",), "grid_fees": ("economy-gridfees",), "mqtt": ("system",), "web": ("system",),
    # Mailserver nur der Administrator: Über ihn laufen die Codes für „Passwort vergessen“
    "notify": {**dict.fromkeys(("ntfy_enabled", "ntfy_url", "ntfy_topic", "ntfy_token", "telegram_enabled", "telegram_token",
                                "telegram_chat_id", "email_enabled", "email_to", "webhook_enabled", "webhook_url",
                                "notify_offline", "offline_after_s"), ("alerts",)),
               **dict.fromkeys(("smtp_host", "smtp_port", "smtp_starttls", "smtp_user", "smtp_password", "email_from"), ())},
    "system": {"history_days": ("system",), "public_metrics": ("system",), "demo": ("system",), "demo_port": ("system",),
               "colors": ("colors",), "api_key": ()},
    "economy": {**dict.fromkeys(("investments", "annual_costs", "benefit_before", "expected_benefit", "price_increase_pct",
                                 "lifetime_years"), ("economy-invest",)),
                "import_tariffs": ("economy-tariffs",), "export_tariffs": ("economy-tariffs", "economy-feedin"),
                **dict.fromkeys(("export_actual", "market_url", "market_check_hours"), ("economy-feedin",)),
                **dict.fromkeys(("communities", "eg_austria_sync", "eg_austria_hours", "eg_austria_pdfs", "eg_info_sync",
                                 "eg_info_hours"), ("economy-communities",)),
                "cost_centers": ("economy-costs",)},
}
# Zusätzlich lesbar, weil die Seite den Wert anzeigt
SECTIONS_READ = {"site": ("control-battery", "economy-gridfees", "control-peak")}


def is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


def can(user: dict, pages, level: str = "read") -> bool:
    if is_admin(user) or pages == ANY:
        return True
    have = user.get("perms") or {}
    return any(LEVELS.get(have.get(p), 0) >= LEVELS[level] for p in ([pages] if isinstance(pages, str) else pages))


def allowed(user: dict, method: str, path: str) -> bool:
    """Darf der Benutzer diese Schnittstelle (Pfadvorlage der Route) benutzen?"""
    if is_admin(user):
        return True
    if (method, path) in RULES_READ:
        return can(user, RULES_READ[method, path])
    method = "GET" if method == "HEAD" else method
    pages = RULES.get((method, path))
    return pages is not None and can(user, pages, "read" if method == "GET" else "write")


def clean_perms(perms: dict) -> dict:
    """Eingegebene Rechte prüfen: nur bekannte Menüpunkte und erlaubte Stufen."""
    out = {}
    for page in PAGE_IDS:
        level = (perms or {}).get(page)
        if level not in (None, "", "none", "read", "write"):
            raise ValueError(f"Ungültige Berechtigung für {page}")
        if level not in LEVELS:
            continue
        top = MAX_LEVEL.get(page, "write")
        if top is None:
            continue
        out[page] = "read" if top == "read" or page in VIEW_ONLY else level
    if not out:
        raise ValueError("Bitte mindestens einen Menüpunkt freigeben")
    return out


def read_only(perms: dict) -> dict:
    return {p: "read" for p in perms}


# ---------------------------------------------------------------------- Einstellungen je Abschnitt und Feld
def _writable(user: dict, section: str, key: str) -> bool:
    s = SECTIONS.get(section, ())
    return can(user, s.get(key, ()) if isinstance(s, dict) else s, "write")


def settings_for(user: dict, settings: dict) -> dict:
    """Nur die Abschnitte und Felder, die der Benutzer lesen darf. Zugangsdaten sieht nur, wer sie auch ändern darf."""
    if is_admin(user):
        return settings
    out = {}
    for section, data in settings.items():
        s = SECTIONS.get(section, ())
        extra = SECTIONS_READ.get(section, ())
        part = {k: v if _writable(user, section, k) else clean({k: v})[k] for k, v in data.items()
                if can(user, (*(s.get(k, ()) if isinstance(s, dict) else s), *extra))}
        if part:
            out[section] = part
    return out


def merge_settings(user: dict, section: str, current: dict, new: dict) -> dict:
    """Änderungen übernehmen, die der Benutzer machen darf; alles andere bleibt, wie es ist."""
    if is_admin(user):
        return new
    if section not in SECTIONS or not any(_writable(user, section, k) for k in current):
        raise PermissionError
    return {k: new[k] if k in new and _writable(user, section, k) else v for k, v in current.items()}


def device_for(user: dict, dev: dict) -> dict:
    """Gerät ohne Zugangsdaten, wenn der Benutzer Geräte nicht ändern darf."""
    return dev if can(user, "devices", "write") else {**dev, "config": clean(dev["config"])}

