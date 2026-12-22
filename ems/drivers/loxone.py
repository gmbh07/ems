"""Loxone Miniserver: HTTP-Client und Geräte, die im Miniserver liegen (Zähler, Verbraucher, Wallbox, Wärmepumpe).

Bausteine werden über ihren Namen oder ihre UUID angesprochen:
  lesen     /jdev/sps/io/<baustein>            Antwort {"LL": {"value": "3.2kW", "Code": "200"}}
            /jdev/sps/io/<baustein>/all        alle Ausgänge; Schreibweise im EMS: <baustein>#<ausgang>
  schreiben /jdev/sps/io/<virtueller eingang>/<wert>
  API-Connector: /jdev/sps/io/<virtueller texteingang>/SET(<baustein>;<eingang>;<wert>) setzt den Eingang eines
            Bausteins direkt; Schreibweise im EMS: <texteingang>!<baustein>;<eingang> (nur schreiben)
  /jdev/cfg/api (ohne Anmeldung): Seriennummer und Version; /data/LoxAPP3.json: Struktur der Visualisierung

Der Miniserver sperrt Adressen nach mehreren falschen Anmeldungen. Nach einer Ablehnung wartet das EMS daher.
"""
from __future__ import annotations

import ast
import json
import re
import time
from urllib.parse import quote

import httpx

from .base import Driver

LOCK_S = 300.0              # so lange nach abgelehnter Anmeldung nicht erneut versuchen
_UNITS = {"w": 1.0, "kw": 1e3, "mw": 1e6, "wh": 1.0, "kwh": 1e3, "mwh": 1e6}
_NUM = re.compile(r"\s*([-+]?\d+(?:[.,]\d+)?)\s*([A-Za-z%°]*)")


class LoxoneError(Exception):
    pass


def parse_value(v) -> tuple[float | None, str]:
    """Antwort des Miniservers → (Zahl, Einheit); kW/kWh werden in W/Wh umgerechnet."""
    if isinstance(v, bool):
        return float(v), ""
    if isinstance(v, (int, float)):
        return float(v), ""
    s = str(v or "").strip()
    if s.lower() in ("on", "true", "ein"):
        return 1.0, ""
    if s.lower() in ("off", "false", "aus"):
        return 0.0, ""
    m = _NUM.match(s)
    if not m:
        return None, ""
    num, unit = float(m.group(1).replace(",", ".")), m.group(2)
    f = _UNITS.get(unit.lower())
    return (num * f, "Wh" if unit.lower().endswith("h") else "W") if f else (num, unit)


def number(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".") if v % 1 else str(int(v))


class Miniserver:
    _locked: dict[tuple, float] = {}            # (Adresse, Benutzer, Passwort-Hash) → gesperrt bis; gilt für alle Geräte

    def __init__(self, host: str, port: int | None = None, user: str = "", password: str = "", https: bool = False,
                 verify: bool = True, timeout: float = 4.0):
        scheme = "https" if https else "http"
        self.base = f"{scheme}://{host}" + (f":{port}" if port and port != (443 if https else 80) else "")
        self.id = (self.base, user, hash(password))
        self.auth = (user, password) if user else None
        self.client = httpx.AsyncClient(timeout=timeout, verify=verify, follow_redirects=False)

    async def close(self) -> None:
        await self.client.aclose()

    async def _get(self, path: str, auth: bool = True, timeout: float | None = None):
        if auth and self._locked.get(self.id, 0) > time.monotonic():
            raise LoxoneError("Anmeldung am Miniserver abgelehnt – Benutzer und Passwort prüfen (nächster Versuch in wenigen Minuten)")
        try:
            r = await self.client.get(self.base + path, auth=self.auth if auth else None,
                                      **({"timeout": timeout} if timeout else {}))
        except httpx.HTTPError as exc:
            raise LoxoneError(f"Miniserver nicht erreichbar: {type(exc).__name__}") from None
        if r.status_code in (401, 403):
            if auth:
                self._locked[self.id] = time.monotonic() + LOCK_S
            raise LoxoneError("Anmeldung am Miniserver abgelehnt – Benutzer, Passwort und Rechte prüfen")
        if r.is_redirect:
            raise LoxoneError("Der Miniserver verlangt eine andere Adresse (HTTPS einschalten bzw. Adresse prüfen)")
        if r.status_code == 404:
            raise LoxoneError("Baustein nicht gefunden (Name, UUID und Rechte des Benutzers prüfen)")
        if r.status_code != 200:
            raise LoxoneError(f"Miniserver antwortet mit Fehler {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise LoxoneError("Unerwartete Antwort – ist das ein Loxone Miniserver?") from None

    async def _io(self, path: str) -> dict:
        d = await self._get("/jdev/sps/io/" + path)
        ll = d.get("LL") if isinstance(d, dict) else None
        if not isinstance(ll, dict):
            raise LoxoneError("Unerwartete Antwort des Miniservers")
        code = str(ll.get("Code", ll.get("code", "200")))
        if code != "200":
            raise LoxoneError(f"Miniserver meldet Fehler {code} für „{ll.get('control', path)}“")
        return ll

    async def info(self) -> dict:
        d = await self._get("/jdev/cfg/api", auth=False)
        v = ((d.get("LL") or {}) if isinstance(d, dict) else {}).get("value")
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                try:
                    v = ast.literal_eval(v)              # Miniserver liefert einfache Anführungszeichen
                except (ValueError, SyntaxError):
                    v = {}
        return {"serial": str(v.get("snr", "")), "version": str(v.get("version", ""))} if isinstance(v, dict) else {}

    async def read(self, item: str) -> tuple[float | None, str]:
        name, _, output = item.strip().partition("#")
        if not output:
            return parse_value((await self._io(quote(name, safe=""))).get("value"))
        ll = await self._io(quote(name, safe="") + "/all")
        for k, o in ll.items():
            if k.startswith("output") and isinstance(o, dict) and str(o.get("name", "")).lower() == output.lower():
                return parse_value(o.get("value"))
        raise LoxoneError(f"Ausgang „{output}“ bei „{name}“ nicht gefunden")

    async def write(self, item: str, value: float | str) -> None:
        v = value if isinstance(value, str) else number(float(value))
        name, _, target = item.strip().partition("!")
        if target:
            block, _, inp = (x.strip() for x in target.partition(";"))
            if not block or not inp or re.search(r"[;()]", block + inp):
                raise LoxoneError(f"„{item}“: bitte in der Form Texteingang!Baustein;Eingang angeben")
            v = f"SET({block};{inp};{v})"
        await self._io(quote(name.strip(), safe="") + "/" + quote(v, safe=""))

    async def controls(self) -> list[dict]:
        """Bausteine der Visualisierung (nur, was der Benutzer sehen darf)."""
        d = await self._get("/data/LoxAPP3.json", timeout=20.0)
        if not isinstance(d, dict):
            raise LoxoneError("Unerwartete Antwort des Miniservers")
        rooms = {k: v.get("name", "") for k, v in (d.get("rooms") or {}).items()}
        cats = {k: v.get("name", "") for k, v in (d.get("cats") or {}).items()}
        out = [{"uuid": c.get("uuidAction") or k, "name": c.get("name", ""), "type": c.get("type", ""),
                "room": rooms.get(c.get("room"), ""), "category": cats.get(c.get("cat"), "")}
               for k, c in (d.get("controls") or {}).items()]
        return sorted(out, key=lambda c: (c["room"].lower(), c["name"].lower()))


class LoxoneDevice(Driver):
    vendor = "Loxone"
    verified = False

    def __init__(self, host, port=80, options=None):
        super().__init__(options)
        o = self.options
        https = bool(o.get("https"))
        self.ms = Miniserver(host, None if https and port == 80 else port, str(o.get("user") or ""),
                             str(o.get("password") or ""), https, bool(o.get("verify_tls", True)))
        self.kw = bool(o.get("power_kw", True))

    async def close(self) -> None:
        await self.ms.close()

    def item(self, key: str) -> str:
        return str(self.options.get(key) or "").strip()

    async def value(self, key: str, what: str = "") -> float | None:
        """what: power | energy – Werte ohne Einheit gelten als kW (einstellbar) bzw. kWh."""
        if not self.item(key) or "!" in self.item(key):      # über den API-Connector gesetzte Eingänge sind nicht lesbar
            return None
        v, unit = await self.ms.read(self.item(key))
        if v is not None and unit not in ("W", "Wh") and (what == "energy" or (what == "power" and self.kw)):
            v *= 1000
        return v

    def need(self, *keys: str) -> None:
        if not any(self.item(k) for k in keys):
            raise LoxoneError("Bitte mindestens einen Baustein eintragen (Name oder UUID aus Loxone Config)")

    def done(self, out: dict) -> dict:
        self.last = dict(out)
        return out


class LoxoneMeter(LoxoneDevice):
    kind = "meter"
    model = "Zähler aus dem Miniserver"

    async def read(self):
        self.need("item_power")
        return self.done({"power": await self.value("item_power", "power"),
                          "energy_import_wh": await self.value("item_import", "energy"),
                          "energy_export_wh": await self.value("item_export", "energy")})


class LoxoneSwitch(LoxoneDevice):
    kind = "switch"
    model = "Schaltbarer Verbraucher"

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"switch"}

    async def read(self):
        self.need("item_set")
        state = await self.value("item_state" if self.item("item_state") else "item_set")
        return self.done({"enabled": None if state is None else int(state > 0), "power": await self.value("item_power", "power"),
                          "energy_total_wh": await self.value("item_energy", "energy")})

    async def control(self, name, params):
        if name != "switch":
            raise NotImplementedError(name)
        if params is not None:                           # Schaltzustand beim Freigeben beibehalten
            await self.ms.write(self.item("item_set"), "On" if params.get("on") else "Off")


class LoxoneHeater(LoxoneDevice):
    kind = "heater"
    model = "Heizstab mit Leistungsvorgabe"

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"power"}

    async def read(self):
        self.need("item_set")
        return self.done({"power": await self.value("item_power", "power"), "temperature": await self.value("item_temp"),
                          "energy_total_wh": await self.value("item_energy", "energy")})

    async def control(self, name, params):
        if name != "power":
            raise NotImplementedError(name)
        await self.ms.write(self.item("item_set"), max(0.0, float((params or {}).get("watts") or 0)))

    def control_refresh_s(self, name):
        return 60.0


class LoxoneWallbox(LoxoneDevice):
    kind = "wallbox"
    model = "Wallbox im Miniserver"

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"charge"}

    async def read(self):
        self.need("item_amps")
        power = await self.value("item_power", "power")
        plugged = await self.value("item_plugged")
        status = 2 if power and power > 100 else (None if plugged is None else int(plugged > 0))
        return self.done({"status": status, "power": power, "energy_total_wh": await self.value("item_energy", "energy"),
                          "max_current": await self.value("item_amps")})

    async def control(self, name, params):
        if name != "charge":
            raise NotImplementedError(name)
        if params is None:                               # freigeben: Laden wieder erlauben, Strom bleibt
            if self.item("item_enable"):
                await self.ms.write(self.item("item_enable"), "On")
            return
        on = bool(params.get("enabled"))
        await self.ms.write(self.item("item_amps"), float(params.get("amps") or 0) if on else 0.0)
        if self.item("item_enable"):
            await self.ms.write(self.item("item_enable"), "On" if on else "Off")

    def control_refresh_s(self, name):
        return 60.0


class LoxoneSgReady(LoxoneDevice):
    kind = "heatpump"
    model = "Wärmepumpe SG-Ready"

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"sg_ready"}

    async def read(self):
        self.need("item_set")
        return self.done({"sg_state": await self.value("item_set"), "power": await self.value("item_power", "power")})

    async def control(self, name, params):
        if name != "sg_ready":
            raise NotImplementedError(name)
        await self.ms.write(self.item("item_set"), 2 if params is None else int(params.get("state", 2)))

    def control_refresh_s(self, name):
        return 60.0


def _p(label: str, type_: str = "str", default="") -> dict:
    return {"label": label, "type": type_, "default": default}


_ACCESS = {"user": _p("Benutzer im Miniserver"), "password": _p("Passwort", "password"),
           "https": _p("HTTPS verwenden", "bool", False),
           "verify_tls": _p("Zertifikat prüfen (nur HTTPS)", "bool", True),
           "power_kw": _p("Leistungen ohne Einheit sind in kW", "bool", True)}
_HINT = ("Adresse = Miniserver. In Loxone Config einen eigenen Benutzer für das EMS anlegen, der nur die nötigen Bausteine "
         "sehen bzw. bedienen darf. Bausteine mit Namen oder UUID eintragen; Namen müssen eindeutig sein. Einen bestimmten "
         "Ausgang wählt man mit „Name#Ausgang“. Zum Setzen geht statt eines virtuellen Eingangs auch der API-Connector: „Texteingang!Baustein;Eingang“. Unter API → Loxone lassen sich alle Bausteine auflisten. ")


def _entry(cls, name, items, controls, hint) -> dict:
    return {"cls": cls, "name": name, "vendor": "Loxone", "kind": cls.kind, "port": 80, "verified": False,
            "source": "Loxone Miniserver Webservice", "controls": controls, "hint": _HINT + hint,
            "params": {**{k: _p(v) for k, v in items.items()}, **_ACCESS}}


LOXONE_DRIVERS = {
    "loxone_meter": _entry(LoxoneMeter, "Zähler aus dem Miniserver", {
        "item_power": "Baustein Leistung", "item_import": "Baustein Zählerstand Bezug",
        "item_export": "Baustein Zählerstand Lieferung"}, [],
        "Positiv = Bezug bzw. Verbrauch, sonst „Vorzeichen umdrehen“ wählen."),
    "loxone_switch": _entry(LoxoneSwitch, "Schaltbarer Verbraucher über Miniserver", {
        "item_set": "Virtueller Eingang zum Schalten", "item_state": "Baustein Zustand (leer = Eingang)",
        "item_power": "Baustein Leistung", "item_energy": "Baustein Zählerstand"}, ["switch"],
        "Das EMS sendet On bzw. Off an den virtuellen Eingang."),
    "loxone_heater": _entry(LoxoneHeater, "Heizstab über Miniserver (Leistungsvorgabe)", {
        "item_set": "Virtueller Eingang Sollleistung (W)", "item_power": "Baustein Leistung",
        "item_temp": "Baustein Temperatur", "item_energy": "Baustein Zählerstand"}, ["power"],
        "Das EMS sendet die Sollleistung in Watt an einen analogen virtuellen Eingang und wiederholt sie jede Minute. "
        "Bleibt sie aus, sollte die Loxone-Logik auf 0 gehen."),
    "loxone_wallbox": _entry(LoxoneWallbox, "Wallbox über Miniserver", {
        "item_amps": "Virtueller Eingang Ladestrom (A)", "item_enable": "Virtueller Eingang Freigabe (optional)",
        "item_plugged": "Baustein Fahrzeug verbunden", "item_power": "Baustein Leistung",
        "item_energy": "Baustein Zählerstand"}, ["charge"],
        "Das EMS sendet den Ladestrom in Ampere (0 = Pause). Die Loxone-Logik gibt ihn an die Wallbox weiter."),
    "loxone_sgready": _entry(LoxoneSgReady, "Wärmepumpe SG-Ready über Miniserver", {
        "item_set": "Virtueller Eingang SG-Ready-Zustand (1–4)", "item_power": "Baustein Leistung"}, ["sg_ready"],
        "Zustände: 1 Sperre, 2 Normal, 3 Empfehlung, 4 Befehl."),
}
