"""Logik: frei verknüpfbare Regelbausteine.

Bausteine haben Eingänge, Einstellungen und Ausgänge. Ein Eingang ist ein EMS-Wert (Anlage, Gerät, Zeit, Preis),
eine feste Zahl oder der Ausgang eines anderen Bausteins – so lassen sich Bausteine beliebig verketten, z. B.
„PV-Überschuss → Überschuss-Schalter → Mindestlaufzeit → Shelly schalten“.

Ausgangsbausteine schalten Geräte (Relais/Shelly), geben Heizstäben eine Leistung, Wallboxen einen Ladestrom,
Wärmepumpen einen SG-Ready-Zustand, melden ein Ereignis oder stellen einen Wert für Modbus/MQTT bereit.
Ein Gerät, das ein Ausgangsbaustein steuert, nimmt die automatische Überschussregelung heraus (keine
Doppelregelung). Geschrieben wird nur, wenn die Regelung des Geräts freigegeben ist.

Werte-Bezeichner (Quellen): wie beim Modbus-Server (site:…, site_energy:…, dev:<messreihe>:…, sys:…) plus
time:hour|minute|weekday|minute_of_day|month|day, price:import_ct|export_ct und blk:<id>[.<ausgang>].
Die Auswertung läuft in jedem Regelzyklus; Bausteine werden nach ihren Abhängigkeiten sortiert, Rückkopplungen
verwenden den Wert aus dem vorigen Zyklus.
"""
from __future__ import annotations

import json
import logging
import math
import re
import statistics
import time
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from . import expr as _expr

if TYPE_CHECKING:
    from .app import EmsApp

log = logging.getLogger("ems.logic")
META_KEY = "logic"
STATE_KEY = "logic_state"
SAVE_S = 60.0                    # Zählerstände höchstens so oft sichern …
SAVE_MIN_S = 10.0                # … Schaltzustände schon nach dieser Zeit
# Was je Baustein einen Neustart übersteht. Laufende Verzögerungen und Mittelwerte beginnen neu.
KEEP = {"threshold": ("on",), "setreset": ("on",), "toggle": ("on", "prev"), "minonoff": ("on", "since"),
        "runtime": ("day", "today", "total"), "counter": ("day", "today", "total"), "limit": ("last",),
        "surplus": ("on", "since"), "stages": ("idx",), "appliance": ("day", "started", "done"),
        "legionella": ("last_ok", "request"), "out_notify": ("prev",)}
MONO = ("since", "started")      # monotone Zeitpunkte: beim Sichern in Uhrzeit umrechnen

# --------------------------------------------------------------------------------------------- Katalog
# Typ → Gruppe, Name, Eingänge [(name, Bezeichnung, Art b=bool/n=Zahl, Standardquelle)], Einstellungen
# [(name, Bezeichnung, Art, Standard, Zusatz)], Ausgänge [(name, Bezeichnung, Art)], Hilfe
def _i(name, label, kind="n", default=None):
    return {"name": name, "label": label, "kind": kind, "default": default}


def _p(name, label, kind="num", default=None, **extra):
    return {"name": name, "label": label, "kind": kind, "default": default, **extra}


def _o(name="out", label="Ausgang", kind="n"):
    return {"name": name, "label": label, "kind": kind}


OPS = [[">", "größer"], [">=", "größer gleich"], ["<", "kleiner"], ["<=", "kleiner gleich"], ["==", "gleich"],
       ["!=", "ungleich"]]
DAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]

CATALOG: dict[str, dict] = {
    # ---- Vergleich & Logik
    "compare": {"group": "Vergleich & Logik", "name": "Vergleich",
                "inputs": [_i("a", "Wert A"), _i("b", "Wert B")],
                "params": [_p("op", "Vergleich", "sel", ">", options=OPS)],
                "outputs": [_o("out", "Ergebnis", "b")], "help": "Ein, wenn A (Vergleich) B zutrifft."},
    "threshold": {"group": "Vergleich & Logik", "name": "Schwellwert mit Hysterese",
                  "inputs": [_i("x", "Wert")],
                  "params": [_p("on", "Ein ab", "num", 1000), _p("off", "Aus unter", "num", 500)],
                  "outputs": [_o("out", "Ergebnis", "b")],
                  "help": "Ein ab dem Ein-Wert, aus unter dem Aus-Wert. Ist „Ein ab“ kleiner als „Aus unter“, "
                          "gilt es umgekehrt (ein bei niedrigen Werten, z. B. Temperatur)."},
    "and": {"group": "Vergleich & Logik", "name": "UND", "inputs": [_i(f"in{n}", f"Eingang {n}", "b") for n in range(1, 5)],
            "params": [], "outputs": [_o("out", "Ergebnis", "b")], "help": "Ein, wenn alle belegten Eingänge ein sind."},
    "or": {"group": "Vergleich & Logik", "name": "ODER", "inputs": [_i(f"in{n}", f"Eingang {n}", "b") for n in range(1, 5)],
           "params": [], "outputs": [_o("out", "Ergebnis", "b")], "help": "Ein, wenn mindestens ein Eingang ein ist."},
    "xor": {"group": "Vergleich & Logik", "name": "Exklusiv-ODER", "inputs": [_i("in1", "Eingang 1", "b"), _i("in2", "Eingang 2", "b")],
            "params": [], "outputs": [_o("out", "Ergebnis", "b")], "help": "Ein, wenn genau ein Eingang ein ist."},
    "not": {"group": "Vergleich & Logik", "name": "NICHT", "inputs": [_i("in", "Eingang", "b")], "params": [],
            "outputs": [_o("out", "Ergebnis", "b")], "help": "Kehrt den Eingang um."},
    "setreset": {"group": "Vergleich & Logik", "name": "Speicher (Setzen/Rücksetzen)",
                 "inputs": [_i("set", "Setzen", "b"), _i("reset", "Rücksetzen", "b")],
                 "params": [_p("dominant", "Vorrang bei beiden", "sel", "reset", options=[["reset", "Rücksetzen"], ["set", "Setzen"]])],
                 "outputs": [_o("out", "Zustand", "b")], "help": "Merkt sich „ein“ nach Setzen bis zum Rücksetzen."},
    "toggle": {"group": "Vergleich & Logik", "name": "Stromstoß (Umschalten)", "inputs": [_i("in", "Impuls", "b")],
               "params": [], "outputs": [_o("out", "Zustand", "b")], "help": "Jeder neue Impuls schaltet um."},
    "edge": {"group": "Vergleich & Logik", "name": "Flankenimpuls", "inputs": [_i("in", "Eingang", "b")],
             "params": [_p("edge", "bei", "sel", "rise", options=[["rise", "Einschalten"], ["fall", "Ausschalten"], ["both", "beiden"]]),
                        _p("pulse_s", "Impulsdauer (s)", "num", 1)],
             "outputs": [_o("out", "Impuls", "b")], "help": "Kurzer Impuls bei einer Änderung des Eingangs."},
    # ---- Zeit
    "delay_on": {"group": "Zeit", "name": "Einschaltverzögerung", "inputs": [_i("in", "Eingang", "b")],
                 "params": [_p("s", "Verzögerung (s)", "num", 60)], "outputs": [_o("out", "Ausgang", "b")],
                 "help": "Ein erst, wenn der Eingang so lange ununterbrochen ein ist."},
    "delay_off": {"group": "Zeit", "name": "Ausschaltverzögerung", "inputs": [_i("in", "Eingang", "b")],
                  "params": [_p("s", "Nachlauf (s)", "num", 60)], "outputs": [_o("out", "Ausgang", "b")],
                  "help": "Bleibt nach dem Ausschalten des Eingangs noch so lange ein."},
    "minonoff": {"group": "Zeit", "name": "Mindestlaufzeit / Mindestpause", "inputs": [_i("in", "Eingang", "b")],
                 "params": [_p("min_on_s", "Mindestens ein (s)", "num", 300), _p("min_off_s", "Mindestens aus (s)", "num", 300)],
                 "outputs": [_o("out", "Ausgang", "b")], "help": "Schützt Geräte vor häufigem Schalten."},
    "blink": {"group": "Zeit", "name": "Taktgeber", "inputs": [_i("enable", "Freigabe", "b", 1)],
              "params": [_p("on_s", "Ein (s)", "num", 60), _p("off_s", "Aus (s)", "num", 60)],
              "outputs": [_o("out", "Takt", "b")], "help": "Schaltet bei Freigabe abwechselnd ein und aus."},
    "timeplan": {"group": "Zeit", "name": "Wochen-Zeitplan", "inputs": [],
                 "params": [_p("entries", "Zeiten", "plan", [{"days": [0, 1, 2, 3, 4], "from": "06:00", "to": "22:00", "value": 1}]),
                            _p("default", "Wert außerhalb", "num", 0)],
                 "outputs": [_o("out", "aktiv", "b"), _o("value", "Wert", "n")],
                 "help": "Ein in den eingetragenen Zeiten (über Mitternacht möglich). „Wert“ liefert die Zahl des "
                         "aktiven Eintrags, z. B. eine Leistung oder Solltemperatur."},
    "runtime": {"group": "Zeit", "name": "Laufzeitzähler", "inputs": [_i("in", "läuft", "b")], "params": [],
                "outputs": [_o("today_h", "heute (h)"), _o("total_h", "gesamt (h)")],
                "help": "Zählt, wie lange der Eingang ein war (heute ab Mitternacht und gesamt)."},
    # ---- Rechnen
    "calc": {"group": "Rechnen", "name": "Formel", "inputs": [_i(x, x.upper()) for x in ("a", "b", "c", "d")],
             "params": [_p("expr", "Formel", "text", "a - b")], "outputs": [_o("out", "Ergebnis")],
             "help": "Rechnen mit a, b, c, d: + − × / , min(), max(), abs(), round(), clamp(x, lo, hi), "
                     "nz(x, 0), Vergleiche und „x if bedingung else y“."},
    "select": {"group": "Rechnen", "name": "Minimum / Maximum / Mittelwert", "inputs": [_i(f"in{n}", f"Eingang {n}") for n in range(1, 5)],
               "params": [_p("func", "Funktion", "sel", "max", options=[["max", "Größter"], ["min", "Kleinster"], ["avg", "Mittelwert"],
                                                                     ["sum", "Summe"], ["median", "Median"]])],
               "outputs": [_o("out", "Ergebnis")], "help": "Aus den belegten Eingängen."},
    "average": {"group": "Rechnen", "name": "Gleitender Mittelwert", "inputs": [_i("in", "Wert")],
                "params": [_p("window_s", "Zeitraum (s)", "num", 300)], "outputs": [_o("out", "Mittelwert")],
                "help": "Glättet schwankende Werte, z. B. den Überschuss bei Wolken."},
    "scale": {"group": "Rechnen", "name": "Umrechnen (linear)", "inputs": [_i("in", "Wert")],
              "params": [_p("in_min", "Eingang von", "num", 0), _p("in_max", "Eingang bis", "num", 100),
                         _p("out_min", "Ausgang von", "num", 0), _p("out_max", "Ausgang bis", "num", 10),
                         _p("clamp", "auf Bereich begrenzen", "bool", True)],
              "outputs": [_o("out", "Ergebnis")], "help": "Z. B. 0–100 % auf 0–10 V oder Überschuss auf Leistung."},
    "limit": {"group": "Rechnen", "name": "Begrenzen / Filtern", "inputs": [_i("in", "Wert")],
              "params": [_p("min", "Minimum", "num", None), _p("max", "Maximum", "num", None),
                         _p("mode", "außerhalb", "sel", "clamp", options=[["clamp", "auf Grenze setzen"], ["hold", "letzten gültigen Wert halten"],
                                                                        ["none", "als ungültig behandeln"]])],
              "outputs": [_o("out", "Ergebnis")], "help": "Fängt Ausreißer und ungültige Werte ab."},
    "counter": {"group": "Rechnen", "name": "Energiezähler (W → kWh)", "inputs": [_i("in", "Leistung (W)")],
                "params": [], "outputs": [_o("today", "heute (kWh)"), _o("total", "gesamt (kWh)")],
                "help": "Integriert eine Leistung zur Energie."},
    "manual": {"group": "Rechnen", "name": "Handwert", "inputs": [],
               "params": [_p("value", "Wert", "num", 0)], "outputs": [_o("out", "Wert")],
               "help": "Fester Wert, jederzeit in der Liste änderbar (z. B. Sollwert)."},
    "manualswitch": {"group": "Rechnen", "name": "Handschalter", "inputs": [],
                     "params": [_p("on", "Ein", "bool", False)], "outputs": [_o("out", "Zustand", "b")],
                     "help": "Von Hand ein- und ausschaltbar."},
    "automan": {"group": "Rechnen", "name": "Automatik / Hand", "inputs": [_i("auto", "Automatik-Wert")],
                "params": [_p("mode", "Betrieb", "sel", "auto", options=[["auto", "Automatik"], ["on", "Hand: ein"], ["off", "Hand: aus"],
                                                                       ["value", "Hand: Wert"]]),
                           _p("value", "Handwert", "num", 0)],
                "outputs": [_o("out", "Ausgang")], "help": "Überbrückt eine Automatik von Hand."},
    # ---- Energie
    "surplus": {"group": "Energie", "name": "Überschuss-Schalter", "inputs": [_i("surplus", "Überschuss (W)", "n", "site:surplus_w"),
                                                                          _i("enable", "Freigabe", "b", 1)],
                "params": [_p("power_w", "Leistung des Verbrauchers (W)", "num", 1000),
                           _p("on_w", "Einschalten ab (W)", "num", None, hint="leer = Leistung des Verbrauchers"),
                           _p("on_delay_s", "Einschaltverzögerung (s)", "num", 60),
                           _p("off_delay_s", "Ausschaltverzögerung (s)", "num", 120), _p("min_on_s", "Mindestlaufzeit (s)", "num", 300),
                           _p("min_off_s", "Mindestpause (s)", "num", 120), _p("hold_pct", "Halten bis (% der Leistung)", "num", 80)],
                "outputs": [_o("out", "Ein", "b")],
                "help": "Schaltet ein, wenn genug PV-Überschuss für den Verbraucher da ist, und erst aus, wenn er "
                        "deutlich fehlt. Die eigene Leistung wird im eingeschalteten Zustand berücksichtigt. Mit „Einschalten "
                        "ab“ startet er erst bei mehr Überschuss bzw. Einspeisung. Ideal für Shelly-Relais, Steckdosen und "
                        "Pumpen."},
    "stages": {"group": "Energie", "name": "Stufenschaltung", "inputs": [_i("in", "verfügbare Leistung (W)", "n", "site:surplus_w")],
               "params": [_p("steps", "Stufen (W, kommagetrennt)", "list", [1000, 2000, 3000]),
                          _p("binary", "binär kombinieren", "bool", False), _p("delay_s", "Wechsel frühestens nach (s)", "num", 60)],
               "outputs": [_o("stage", "Stufe"), _o("power", "Leistung (W)"), _o("s1", "Relais 1", "b"),
                           _o("s2", "Relais 2", "b"), _o("s3", "Relais 3", "b")],
               "help": "Wählt die passende Stufe, z. B. Heizstab mit 3 Relais. Binär: Relais 1 = 1. Stufe, 2 = 2., "
                       "beide = Summe (z. B. 1 kW + 2 kW = 3 kW)."},
    "pid": {"group": "Energie", "name": "Leistungsregler (PI)", "inputs": [_i("actual", "Istwert", "n", "site:grid_power"),
                                                                      _i("setpoint", "Sollwert", "n", 0), _i("enable", "Freigabe", "b", 1)],
            "params": [_p("kp", "Verstärkung P", "num", 0.5), _p("ki", "Nachstellung I (1/s)", "num", 0.05),
                       _p("min", "Ausgang min", "num", 0), _p("max", "Ausgang max", "num", 3000),
                       _p("invert", "umgekehrt (Ausgang steigt, wenn der Istwert über dem Soll liegt)", "bool", False)],
            "outputs": [_o("out", "Stellwert")],
            "help": "Regelt einen Wert auf den Sollwert, z. B. Netzleistung auf 0 W über einen stufenlosen Heizstab: "
                    "bei Einspeisung (Netzleistung negativ) steigt der Stellwert."},
    "appliance": {"group": "Energie", "name": "Verbraucherstart (Programm)", "inputs": [_i("surplus", "Überschuss (W)", "n", "site:surplus_w")],
                  "params": [_p("power_w", "Leistung (W)", "num", 800), _p("run_min", "Laufzeit (min)", "num", 120),
                             _p("latest", "Spätester Start", "time", "17:00"), _p("start_delay_s", "Überschuss mindestens (s)", "num", 120),
                             _p("days", "Tage", "days", [0, 1, 2, 3, 4, 5, 6])],
                  "outputs": [_o("out", "läuft", "b"), _o("done", "heute erledigt", "b")],
                  "help": "Startet einmal am Tag bei Überschuss (z. B. Pool-Pumpe, Waschmaschine über Relais) und "
                          "läuft die eingestellte Zeit. Spätestens zur Startzeit läuft es auch ohne Überschuss."},
    "legionella": {"group": "Energie", "name": "Legionellenschutz", "inputs": [_i("temp", "Speichertemperatur (°C)")],
                   "params": [_p("target_c", "Zieltemperatur (°C)", "num", 60), _p("interval_d", "spätestens alle (Tage)", "num", 7),
                              _p("hold_min", "halten (min)", "num", 30), _p("start", "Start ab", "time", "13:00")],
                   "outputs": [_o("out", "Aufheizen anfordern", "b"), _o("days", "Tage seit letzter Desinfektion")],
                   "help": "Fordert das Aufheizen an, wenn die Zieltemperatur zu lange nicht erreicht wurde. Hat die "
                           "PV den Speicher ohnehin heiß genug gemacht, zählt das mit."},
    # ---- Ausgänge
    "out_switch": {"group": "Ausgänge", "name": "Gerät schalten", "inputs": [_i("in", "Ein", "b")],
                   "params": [_p("device", "Gerät", "device", None, kinds=["switch", "heater", "wallbox", "heatpump"])],
                   "outputs": [], "output": True,
                   "help": "Schaltet ein Relais, einen Shelly, eine Steckdose (bzw. Heizstab mit voller Leistung, "
                           "Wallbox mit Mindeststrom) ein und aus."},
    "out_power": {"group": "Ausgänge", "name": "Leistung vorgeben", "inputs": [_i("in", "Leistung (W)")],
                  "params": [_p("device", "Gerät", "device", None, kinds=["heater", "wallbox"])],
                  "outputs": [], "output": True,
                  "help": "Heizstab: Leistung in W. Wallbox: Ladeleistung in W (in Ladestrom umgerechnet, 0 = aus)."},
    "out_sgready": {"group": "Ausgänge", "name": "Wärmepumpe SG-Ready", "inputs": [_i("in", "Zustand 1–4")],
                    "params": [_p("device", "Gerät", "device", None, kinds=["heatpump"])], "outputs": [], "output": True,
                    "help": "1 = Sperre, 2 = Normal, 3 = Einschaltempfehlung, 4 = Anlaufbefehl."},
    "out_notify": {"group": "Ausgänge", "name": "Meldung", "inputs": [_i("in", "Auslöser", "b")],
                   "params": [_p("text", "Text", "text", "Logik ausgelöst"),
                              _p("level", "Art", "sel", "info", options=[["info", "Information"], ["alarm", "Alarm"], ["error", "Störung"]])],
                   "outputs": [], "output": True, "help": "Trägt beim Einschalten ein Ereignis ein (mit Benachrichtigung)."},
    "out_value": {"group": "Ausgänge", "name": "Wert bereitstellen", "inputs": [_i("in", "Wert")],
                  "params": [_p("unit", "Einheit", "text", "")], "outputs": [_o("out", "Wert")], "output": True,
                  "help": "Stellt den Wert als „Logik“-Quelle bereit – für den Modbus-Server, Anzeigen und Alarme."},
}

DEVICE_OUTPUTS = ("out_switch", "out_power", "out_sgready")


def _num(v) -> float | None:
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)) and math.isfinite(float(v)):
        return float(v)
    return None


def _bool(v) -> bool | None:
    n = _num(v)
    return None if n is None else n != 0


def _first(st: dict, key: str, now: float) -> float:
    """Startzeitpunkt: vorhandenen Wert behalten (auch 0), sonst jetzt."""
    v = st.get(key)
    return now if v is None else v


def _hm(s: str, default: int = 0) -> int:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(s or "").strip())
    return int(m[1]) * 60 + int(m[2]) if m and int(m[1]) < 25 and int(m[2]) < 60 else default


class LogicEngine:
    def __init__(self, app: EmsApp):
        self.app = app
        self.blocks: list[dict] = []
        self.enabled = True
        self.state: dict[str, dict] = {}         # Zustand je Baustein
        self.values: dict[str, Any] = {}         # "blk:<id>.<ausgang>" → Wert
        self.notes: dict[str, str] = {}          # Hinweis je Baustein (Anzeige)
        self.controlled: dict[str, str] = {}     # Geräte-ID → Baustein-ID
        self.targets: dict[str, tuple[str, dict | None]] = {}
        self._last = None
        self.released: set[str] = set()
        self._saved: dict = {}
        self._saved_at = -1e9
        self.load()
        self._load_state()

    # ------------------------------------------------------------------ Zustand über Neustarts
    def _state_data(self, now: float) -> dict:
        shift = time.time() - now
        out = {}
        for b in self.blocks:
            st = self.state.get(b["id"]) or {}
            keep = {k: st[k] + shift if k in MONO else st[k] for k in KEEP.get(b["type"], ()) if st.get(k) is not None}
            if keep:
                out[b["id"]] = {"type": b["type"], **keep}
        return out

    def save_state(self, now: float | None = None, force: bool = False) -> None:
        """Zustände sichern: Schaltzustände bald nach einer Änderung, laufende Zählerstände einmal je Minute."""
        now = time.monotonic() if now is None else now
        age = now - self._saved_at
        if not force and age < SAVE_MIN_S:
            return
        data = self._state_data(now)

        def switching(d):
            return {i: {k: round(v) if k in MONO else v for k, v in s.items() if k not in ("today", "total")}
                    for i, s in d.items()}
        if not force and age < SAVE_S and switching(data) == switching(self._saved):
            return
        if data != self._saved:
            self.app.db.set_meta(STATE_KEY, json.dumps({"ts": time.time(), "blocks": data}))
        self._saved, self._saved_at = data, now

    def _load_state(self) -> None:
        try:
            raw = json.loads(self.app.db.get_meta(STATE_KEY) or "{}")
            blocks, ts = dict(raw.get("blocks") or {}), float(raw.get("ts") or 0)
        except (ValueError, TypeError, AttributeError):
            return
        wall, now = time.time(), time.monotonic()
        for b in self.blocks:
            s = blocks.get(b["id"])
            if not isinstance(s, dict) or s.get("type") != b["type"]:
                continue
            st = {k: s[k] for k in KEEP.get(b["type"], ()) if s.get(k) is not None}
            if "since" in st:
                st["since"] = now - max(0.0, wall - st["since"])
            if "started" in st:                         # Programm: Restlaufzeit gilt, die Pause zählt nicht mit
                st["started"] = now - max(0.0, ts - st["started"])
            self.state[b["id"]] = st

    # ------------------------------------------------------------------ Konfiguration
    def load(self) -> None:
        try:
            data = json.loads(self.app.db.get_meta(META_KEY) or "{}")
        except ValueError:
            data = {}
        self.enabled = bool(data.get("enabled", True))
        self.blocks = list(data.get("blocks") or [])
        self._index()

    def config(self) -> dict:
        return {"enabled": self.enabled, "blocks": self.blocks}

    def _index(self) -> None:
        keep = {b["id"] for b in self.blocks}
        self.state = {k: v for k, v in self.state.items() if k in keep}
        self.controlled = {}
        for b in self.blocks:
            if b.get("enabled", True) and b["type"] in DEVICE_OUTPUTS and (b.get("params") or {}).get("device"):
                self.controlled.setdefault(b["params"]["device"], b["id"])

    def validate(self, data: dict) -> dict:
        blocks, ids, used_dev = [], set(), {}
        for n, b in enumerate(data.get("blocks") or []):
            t = str(b.get("type") or "")
            if t not in CATALOG:
                raise ValueError(f"Baustein {n + 1}: unbekannter Typ {t[:30]}")
            bid = str(b.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_]{1,24}", bid) or bid in ids:
                raise ValueError(f"Baustein {n + 1}: ungültige oder doppelte Kennung „{bid[:24]}“")
            ids.add(bid)
            spec = CATALOG[t]
            inputs = {}
            for i in spec["inputs"]:
                v = (b.get("inputs") or {}).get(i["name"])
                if v is None or v == "":
                    continue
                if isinstance(v, bool):
                    v = 1 if v else 0
                if isinstance(v, (int, float)):
                    inputs[i["name"]] = v
                elif isinstance(v, str) and re.fullmatch(r"(sys|site|site_energy|dev|time|price|blk|logic):[A-Za-z0-9_:.\-]{1,120}", v):
                    inputs[i["name"]] = v
                else:
                    raise ValueError(f"„{b.get('name') or bid}“: Eingang {i['label']} ungültig")
            params = {}
            for p in spec["params"]:
                v = (b.get("params") or {}).get(p["name"], p["default"])
                k = p["kind"]
                if k == "num":
                    v = None if v in (None, "") else float(v)
                elif k == "bool":
                    v = bool(v)
                elif k in ("text", "sel", "time", "device"):
                    v = None if v is None else str(v)[:200]
                    if k == "sel" and v not in [o[0] for o in p["options"]]:
                        v = p["default"]
                    if k == "time" and v and not re.fullmatch(r"\d{1,2}:\d{2}", v):
                        raise ValueError(f"„{b.get('name') or bid}“: Uhrzeit als hh:mm angeben")
                elif k == "list":
                    v = [float(x) for x in (v if isinstance(v, list) else str(v).replace(";", ",").split(",")) if str(x).strip()][:8]
                elif k == "days":
                    v = sorted({int(x) for x in (v or []) if 0 <= int(x) <= 6})
                elif k == "plan":
                    rows = []
                    for e in v or []:
                        if not re.fullmatch(r"\d{1,2}:\d{2}", str(e.get("from", ""))) or not re.fullmatch(r"\d{1,2}:\d{2}", str(e.get("to", ""))):
                            raise ValueError(f"„{b.get('name') or bid}“: Zeiten als hh:mm angeben")
                        rows.append({"days": sorted({int(x) for x in e.get("days") or [] if 0 <= int(x) <= 6}),
                                     "from": e["from"], "to": e["to"],
                                     "value": float(e["value"]) if e.get("value") not in (None, "") else 1.0})
                    v = rows[:20]
                params[p["name"]] = v
            if t == "calc":
                try:
                    _expr.validate(params["expr"] or "0")
                except Exception as exc:              # noqa: BLE001
                    raise ValueError(f"„{b.get('name') or bid}“: Formel ungültig ({exc})") from None
            enabled = bool(b.get("enabled", True))
            if t in DEVICE_OUTPUTS and enabled:
                dev = params.get("device")
                if not dev:
                    raise ValueError(f"„{b.get('name') or bid}“: Gerät wählen")
                if dev in used_dev:
                    raise ValueError(f"Gerät wird schon von „{used_dev[dev]}“ gesteuert – je Gerät nur ein Ausgang")
                used_dev[dev] = b.get("name") or bid
            blocks.append({"id": bid, "type": t, "name": str(b.get("name") or spec["name"])[:60],
                           "group": str(b.get("group") or "")[:40], "enabled": enabled,
                           "inputs": inputs, "params": params})
        for b in blocks:                               # Verweise auf Bausteine prüfen
            for v in b["inputs"].values():
                if isinstance(v, str) and v.startswith("blk:") and v[4:].split(".")[0] not in ids:
                    raise ValueError(f"„{b['name']}“: verweist auf einen gelöschten Baustein")
        return {"enabled": bool(data.get("enabled", True)), "blocks": blocks}

    def save(self, data: dict) -> dict:
        cfg = self.validate(data)
        old_devices = set(self.controlled)
        types = {b["id"]: b["type"] for b in self.blocks}
        for b in cfg["blocks"]:                        # gleiche Kennung, anderer Baustein: nichts übernehmen
            if types.get(b["id"], b["type"]) != b["type"]:
                self.state.pop(b["id"], None)
        self.app.db.set_meta(META_KEY, json.dumps(cfg))
        self.enabled, self.blocks = cfg["enabled"], cfg["blocks"]
        self._index()
        self.released |= old_devices - set(self.controlled)   # diese Geräte gibt der Regler wieder frei
        if not self.enabled:
            self.released |= old_devices
        return cfg

    def device_block(self, dev_id: str) -> dict | None:
        """Ausgangsbaustein, der dieses Gerät steuert oder (ausgeschaltet) steuern könnte."""
        return next((b for b in self.blocks if b["type"] in DEVICE_OUTPUTS and (b.get("params") or {}).get("device") == dev_id), None)

    def device_info(self, dev_id: str) -> dict | None:
        b = self.device_block(dev_id) if self.enabled else None
        return {"name": b.get("name") or b["id"], "active": bool(b.get("enabled", True))} if b else None

    def set_device_active(self, dev_id: str, active: bool) -> bool:
        """Gerät an die Logik übergeben bzw. ihr entziehen (schaltet nur den Ausgangsbaustein)."""
        b = self.device_block(dev_id) if self.enabled else None
        if b is None:
            return False
        if bool(b.get("enabled", True)) != active:
            self.save({"enabled": self.enabled,
                       "blocks": [{**x, "enabled": active} if x["id"] == b["id"] else x for x in self.blocks]})
        return True

    def pop_released(self) -> set[str]:
        out, self.released = self.released, set()
        return out

    def set_param(self, bid: str, name: str, value) -> None:
        """Handwert/Handschalter/Automatik direkt ändern (ohne die ganze Liste zu speichern)."""
        b = next((x for x in self.blocks if x["id"] == bid), None)
        if b is None:
            raise KeyError(bid)
        if b["type"] not in ("manual", "manualswitch", "automan") or name not in ("value", "on", "mode"):
            raise ValueError("Nur Handwert, Handschalter und Automatik/Hand sind direkt änderbar")
        cfg = self.config()
        for x in cfg["blocks"]:
            if x["id"] == bid:
                x["params"] = {**x["params"], name: value}
        self.save(cfg)

    # ------------------------------------------------------------------ Quellen
    def sources(self) -> list[dict]:
        out = [{"source": "site:surplus_w", "group": "Anlage", "label": "PV-Überschuss (für Verbraucher verfügbar)", "unit": "W"},
               {"source": "site:surplus_free_w", "group": "Anlage", "label": "PV-Überschuss nach automatischer Verteilung", "unit": "W"},
               {"source": "site:feed_in_w", "group": "Anlage", "label": "Einspeisung (Netzbezug negativ)", "unit": "W"}]
        out += [s for s in self.app.modbus_server.sources() if s["source"] not in ("site:surplus_w", "site:surplus_free_w")]
        for k, label in (("hour", "Stunde"), ("minute", "Minute"), ("minute_of_day", "Minute des Tages"),
                         ("weekday", "Wochentag (0 = Montag)"), ("day", "Tag im Monat"), ("month", "Monat")):
            out.append({"source": f"time:{k}", "group": "Zeit", "label": label, "unit": ""})
        out.append({"source": "price:import_ct", "group": "Preise", "label": "Strompreis Bezug jetzt", "unit": "ct/kWh"})
        out.append({"source": "price:export_ct", "group": "Preise", "label": "Einspeisevergütung jetzt", "unit": "ct/kWh"})
        for b in self.blocks:
            for o in CATALOG[b["type"]]["outputs"]:
                out.append({"source": f"blk:{b['id']}" + ("" if o["name"] == "out" else f".{o['name']}"),
                            "group": "Logik-Bausteine", "label": f"{b['name']} – {o['label']}", "unit": "",
                            "kind": o["kind"]})
        return out

    def _env(self) -> dict:
        vals = dict(self.app.modbus_server.snapshot())
        tz = ZoneInfo(self.app.cfg.site.timezone or "Europe/Vienna")
        now = datetime.now(tz)
        vals.update({"time:hour": now.hour, "time:minute": now.minute, "time:minute_of_day": now.hour * 60 + now.minute,
                     "time:weekday": now.weekday(), "time:day": now.day, "time:month": now.month})
        try:
            vals["price:import_ct"] = self.app.prices.price("grid_import", time.time())
            vals["price:export_ct"] = self.app.prices.price("grid_export", time.time())
        except Exception:                               # noqa: BLE001
            pass
        if vals.get("site:grid_power") is not None:
            vals["site:feed_in_w"] = -vals["site:grid_power"]
        flex = getattr(self.app.ctrl, "flex", None)
        if flex is not None and flex.surplus_w is not None:
            vals["site:surplus_w"] = flex.surplus_w
            planned = sum(max(0.0, (p.planned_w or 0) - (p.current_w or 0)) for p in flex.plans)
            vals["site:surplus_free_w"] = flex.surplus_w - planned
        self._now_dt = now
        return vals

    # ------------------------------------------------------------------ Auswertung
    def _order(self) -> list[dict]:
        by = {b["id"]: b for b in self.blocks if b.get("enabled", True)}
        seen, out = {}, []

        def visit(bid):
            if seen.get(bid) == 2:
                return
            if seen.get(bid) == 1:                    # Rückkopplung: Wert aus dem vorigen Zyklus
                return
            seen[bid] = 1
            for v in by[bid]["inputs"].values():
                if isinstance(v, str) and v.startswith("blk:"):
                    dep = v[4:].split(".")[0]
                    if dep in by:
                        visit(dep)
            seen[bid] = 2
            out.append(by[bid])

        for bid in by:
            visit(bid)
        return out

    def evaluate(self, now: float | None = None) -> dict[str, tuple[str, dict | None]]:
        """Einen Zyklus rechnen. → Steuerbefehle je Gerät {geräte-id: (befehl, parameter)}."""
        now = time.monotonic() if now is None else now
        dt = 0.0 if self._last is None else max(0.0, now - self._last)
        self._last = now
        targets: dict[str, tuple[str, dict | None]] = {}
        if not self.enabled or not self.blocks:
            self.targets = {}
            return targets
        env = self._env()
        devs = {d.id: d for d in self.app.devices}
        for b in self._order():
            ins = {}
            for i in CATALOG[b["type"]]["inputs"]:
                ref = b["inputs"].get(i["name"], i["default"])
                if isinstance(ref, (int, float)):
                    ins[i["name"]] = ref
                elif isinstance(ref, str):
                    if ref.startswith("blk:"):
                        key = ref if "." in ref else ref + ".out"
                        ins[i["name"]] = self.values.get(key)
                    elif ref.startswith("logic:"):
                        ins[i["name"]] = self.values.get("blk:" + ref[6:] + ".out")
                    else:
                        ins[i["name"]] = env.get(ref)
                else:
                    ins[i["name"]] = None
            st = self.state.setdefault(b["id"], {})
            try:
                outs, note = self._step(b, st, ins, now, dt, devs, targets)
            except Exception as exc:                    # noqa: BLE001 – ein Baustein darf den Zyklus nicht stoppen
                outs, note = {}, f"Fehler: {exc}"
                log.warning("Logik-Baustein %s: %s", b["id"], exc)
            for k, v in outs.items():
                self.values[f"blk:{b['id']}.{k}"] = v
            self.notes[b["id"]] = note
        self.targets = targets
        self.save_state(now)
        return targets

    def _step(self, b, st, ins, now, dt, devs, targets) -> tuple[dict, str]:
        t, p = b["type"], b["params"]
        B = {k: _bool(v) for k, v in ins.items()}
        N = {k: _num(v) for k, v in ins.items()}

        if t == "compare":
            a, c = N.get("a"), N.get("b")
            if a is None or c is None:
                return {"out": None}, "Wert fehlt"
            return {"out": bool({">": a > c, ">=": a >= c, "<": a < c, "<=": a <= c, "==": a == c, "!=": a != c}[p["op"]])}, ""
        if t == "threshold":
            x = N.get("x")
            on, off = p.get("on") or 0, p.get("off") or 0
            cur = st.get("on", False)
            if x is None:
                return {"out": cur}, "Wert fehlt – Zustand gehalten"
            if on >= off:
                cur = x >= on if not cur else x >= off
            else:                                       # umgekehrt: ein bei niedrigen Werten
                cur = x <= on if not cur else x <= off
            st["on"] = cur
            return {"out": cur}, ""
        if t in ("and", "or"):
            vals = [B[k] for k in ("in1", "in2", "in3", "in4") if k in b["inputs"] and B.get(k) is not None]
            if not vals:
                return {"out": None}, "keine Eingänge"
            return {"out": all(vals) if t == "and" else any(vals)}, ""
        if t == "xor":
            a, c = B.get("in1"), B.get("in2")
            return {"out": None if a is None or c is None else a != c}, ""
        if t == "not":
            a = B.get("in")
            return {"out": None if a is None else not a}, ""
        if t == "setreset":
            s, r = bool(B.get("set")), bool(B.get("reset"))
            cur = st.get("on", False)
            if s and r:
                cur = p["dominant"] == "set"
            elif s:
                cur = True
            elif r:
                cur = False
            st["on"] = cur
            return {"out": cur}, ""
        if t == "toggle":
            if B.get("in") is None:                     # z. B. nach dem Start: Wert noch nicht gelesen
                return {"out": st.get("on", False)}, "Wert fehlt – Zustand gehalten"
            a = bool(B.get("in"))
            if a and not st.get("prev"):
                st["on"] = not st.get("on", False)
            st["prev"] = a
            return {"out": st.get("on", False)}, ""
        if t == "edge":
            a = bool(B.get("in"))
            prev = st.get("prev", a)
            st["prev"] = a
            hit = (a and not prev and p["edge"] in ("rise", "both")) or (prev and not a and p["edge"] in ("fall", "both"))
            if hit:
                st["until"] = now + max(0.1, p.get("pulse_s") or 1)
            return {"out": now < st.get("until", 0)}, ""
        if t == "delay_on":
            a = bool(B.get("in"))
            if not a:
                st["since"] = None
                return {"out": False}, ""
            st["since"] = _first(st, "since", now)
            left = (p.get("s") or 0) - (now - st["since"])
            return {"out": left <= 0}, "" if left <= 0 else f"ein in {left:.0f} s"
        if t == "delay_off":
            a = bool(B.get("in"))
            if a:
                st["off_at"] = None
                return {"out": True}, ""
            if st.get("off_at") is None:
                st["off_at"] = now + (p.get("s") or 0) if st.get("was") else now
            st["was"] = a or (now < st["off_at"])
            left = st["off_at"] - now
            return {"out": left > 0}, "" if left <= 0 else f"aus in {left:.0f} s"
        if t == "minonoff":
            want = bool(B.get("in"))
            cur, since = st.get("on", False), st.get("since", -1e9)
            hold = (p.get("min_on_s") or 0) if cur else (p.get("min_off_s") or 0)
            if want != cur and now - since >= hold:
                cur, st["since"] = want, now
            st["on"] = cur
            left = hold - (now - since)
            return {"out": cur}, f"Mindest{'laufzeit' if cur else 'pause'} noch {left:.0f} s" if want != cur and left > 0 else ""
        if t == "blink":
            if not B.get("enable", True):
                st["t0"] = None
                return {"out": False}, ""
            st["t0"] = _first(st, "t0", now)
            on_s, off_s = max(1, p.get("on_s") or 1), max(1, p.get("off_s") or 1)
            return {"out": (now - st["t0"]) % (on_s + off_s) < on_s}, ""
        if t == "timeplan":
            dtn = self._now_dt
            m, wd = dtn.hour * 60 + dtn.minute, dtn.weekday()
            for e in p.get("entries") or []:
                a, z = _hm(e["from"]), _hm(e["to"])
                if a <= z:
                    hit = wd in e["days"] and a <= m < z
                else:                                   # über Mitternacht
                    hit = (wd in e["days"] and m >= a) or (((wd - 1) % 7) in e["days"] and m < z)
                if hit:
                    return {"out": True, "value": e.get("value", 1)}, f"aktiv {e['from']}–{e['to']}"
            return {"out": False, "value": p.get("default") or 0}, ""
        if t == "runtime":
            day = self._now_dt.date().isoformat()
            if st.get("day") != day:
                st["day"], st["today"] = day, 0.0
            if B.get("in"):
                st["today"] = st.get("today", 0.0) + dt
                st["total"] = st.get("total", 0.0) + dt
            return {"today_h": round(st.get("today", 0) / 3600, 3), "total_h": round(st.get("total", 0) / 3600, 3)}, ""
        if t == "calc":
            env = {k: N.get(k) for k in ("a", "b", "c", "d")}
            try:
                v = _expr.evaluate(p.get("expr") or "0", env)
            except _expr.ExprError as exc:
                return {"out": None}, str(exc)
            if isinstance(v, bool):
                v = 1 if v else 0
            return {"out": v if isinstance(v, (int, float)) else None}, "" if v is not None else "Wert fehlt"
        if t == "select":
            vals = [N[k] for k in ("in1", "in2", "in3", "in4") if k in b["inputs"] and N.get(k) is not None]
            if not vals:
                return {"out": None}, "keine Werte"
            f = p["func"]
            return {"out": max(vals) if f == "max" else min(vals) if f == "min" else sum(vals) if f == "sum"
                    else statistics.median(vals) if f == "median" else sum(vals) / len(vals)}, ""
        if t == "average":
            x = N.get("in")
            q = st.setdefault("q", deque())
            if x is not None:
                q.append((now, x))
            while q and now - q[0][0] > max(1, p.get("window_s") or 1):
                q.popleft()
            return {"out": sum(v for _, v in q) / len(q) if q else None}, ""
        if t == "scale":
            x = N.get("in")
            if x is None:
                return {"out": None}, "Wert fehlt"
            a, z = p.get("in_min") or 0, p.get("in_max") or 0
            if z == a:
                return {"out": None}, "Eingangsbereich ungültig"
            y = (p.get("out_min") or 0) + (x - a) * ((p.get("out_max") or 0) - (p.get("out_min") or 0)) / (z - a)
            if p.get("clamp"):
                lo, hi = sorted([p.get("out_min") or 0, p.get("out_max") or 0])
                y = max(lo, min(hi, y))
            return {"out": y}, ""
        if t == "limit":
            x = N.get("in")
            lo, hi = p.get("min"), p.get("max")
            inside = x is not None and (lo is None or x >= lo) and (hi is None or x <= hi)
            if inside:
                st["last"] = x
                return {"out": x}, ""
            if x is not None and p["mode"] == "clamp":
                return {"out": max(lo if lo is not None else x, min(hi if hi is not None else x, x))}, "begrenzt"
            if p["mode"] == "hold":
                return {"out": st.get("last")}, "letzter gültiger Wert"
            return {"out": None}, "außerhalb"
        if t == "counter":
            day = self._now_dt.date().isoformat()
            if st.get("day") != day:
                st["day"], st["today"] = day, 0.0
            x = N.get("in")
            if x is not None:
                st["today"] = st.get("today", 0.0) + x * dt / 3600000
                st["total"] = st.get("total", 0.0) + x * dt / 3600000
            return {"today": round(st.get("today", 0), 4), "total": round(st.get("total", 0), 4)}, ""
        if t == "manual":
            return {"out": p.get("value")}, ""
        if t == "manualswitch":
            return {"out": bool(p.get("on"))}, ""
        if t == "automan":
            m = p["mode"]
            if m == "auto":
                return {"out": ins.get("auto")}, "Automatik"
            return {"out": True if m == "on" else False if m == "off" else p.get("value")}, "Handbetrieb"
        if t == "surplus":
            sur = N.get("surplus")
            cur = st.get("on", False)
            since = st.get("since", -1e9)
            pw = p.get("power_w") or 0
            if not B.get("enable", True):
                want, note = False, "nicht freigegeben"
            elif sur is None:
                want, note = cur, "Überschuss unbekannt – Zustand gehalten"
            else:
                avail = sur + (pw if cur else 0.0)         # eigene Leistung, wenn schon eingeschaltet
                if not cur:
                    need = p.get("on_w") if p.get("on_w") is not None else pw
                    ok = avail >= need
                    st["t_on"] = (_first(st, "t_on", now)) if ok else None
                    want = ok and now - st["t_on"] >= (p.get("on_delay_s") or 0)
                    note = f"verfügbar {avail:.0f} W" + ("" if ok else f" (braucht {need:.0f} W)")
                else:
                    low = avail < pw * (p.get("hold_pct") or 0) / 100
                    st["t_off"] = (_first(st, "t_off", now)) if low else None
                    want = not (low and now - st["t_off"] >= (p.get("off_delay_s") or 0))
                    note = f"verfügbar {avail:.0f} W"
            hold = (p.get("min_on_s") or 0) if cur else (p.get("min_off_s") or 0)
            if want != cur and now - since >= hold:
                cur, st["since"] = want, now
            elif want != cur:
                note += f" · Mindest{'laufzeit' if cur else 'pause'}"
            st["on"] = cur
            return {"out": cur}, note
        if t == "stages":
            steps = [s for s in p.get("steps") or [] if s > 0][:3]
            x = N.get("in")
            if p.get("binary") and len(steps) >= 2:
                combos = sorted({(sum(steps[i] for i in range(len(steps)) if m >> i & 1), m)
                                 for m in range(1 << len(steps))})
            else:
                combos = [(sum(steps[:k]), (1 << k) - 1) for k in range(len(steps) + 1)]
            cur = min(st.get("idx", 0), len(combos) - 1)
            power_now = combos[cur][0] if cur < len(combos) else 0
            want = 0
            if x is not None:
                avail = x + power_now
                for i, (pw, _) in enumerate(combos):
                    if pw <= avail:
                        want = i
            if want != cur:
                st["t"] = _first(st, "t", now)
                if now - st["t"] >= (p.get("delay_s") or 0):
                    cur, st["t"] = want, None
            else:
                st["t"] = None
            st["idx"] = cur
            pw, mask = combos[cur]
            return {"stage": cur, "power": pw, "s1": bool(mask & 1), "s2": bool(mask & 2), "s3": bool(mask & 4)}, \
                "" if x is not None else "Wert fehlt"
        if t == "pid":
            act, sp = N.get("actual"), N.get("setpoint")
            lo, hi = p.get("min") or 0, p.get("max") or 0
            if not B.get("enable", True) or act is None or sp is None:
                st["i"] = 0.0
                return {"out": lo if B.get("enable", True) is False else st.get("out", lo)}, "aus" if not B.get("enable", True) else "Wert fehlt"
            err = (act - sp) if p.get("invert") else (sp - act)
            out = (p.get("kp") or 0) * err + st.get("i", 0.0)
            # Integral nur, solange der Ausgang nicht anliegt (kein Aufschaukeln)
            ni = st.get("i", 0.0) + (p.get("ki") or 0) * err * dt
            if lo <= (p.get("kp") or 0) * err + ni <= hi:
                st["i"] = ni
            out = max(lo, min(hi, (p.get("kp") or 0) * err + st.get("i", 0.0)))
            st["out"] = out
            return {"out": out}, ""
        if t == "appliance":
            dtn = self._now_dt
            day, m = dtn.date().isoformat(), dtn.hour * 60 + dtn.minute
            if st.get("day") != day:
                st.update(day=day, started=None, done=False, t=None)
            sur = N.get("surplus")
            run_s = (p.get("run_min") or 0) * 60
            if st.get("started") is not None:
                if now - st["started"] >= run_s:
                    st.update(started=None, done=True)
                else:
                    return {"out": True, "done": False}, f"läuft noch {(run_s - (now - st['started'])) / 60:.0f} min"
            if st.get("done") or dtn.weekday() not in (p.get("days") or []):
                return {"out": False, "done": bool(st.get("done"))}, "heute erledigt" if st.get("done") else "heute nicht"
            ok = sur is not None and sur >= (p.get("power_w") or 0)
            st["t"] = (_first(st, "t", now)) if ok else None
            if (ok and now - st["t"] >= (p.get("start_delay_s") or 0)) or m >= _hm(p.get("latest"), 24 * 60):
                st["started"] = now
                return {"out": True, "done": False}, "gestartet"
            return {"out": False, "done": False}, "wartet auf Überschuss"
        if t == "legionella":
            temp = N.get("temp")
            wall = time.time()
            last = st.get("last_ok", wall)                # beim ersten Start: ab jetzt zählen
            if last > wall + 86400:                       # Uhr stand beim Sichern falsch
                last = st["last_ok"] = wall
            st.setdefault("last_ok", last)
            if temp is not None and temp >= (p.get("target_c") or 60):
                st["hot_since"] = _first(st, "hot_since", wall)
                if wall - st["hot_since"] >= (p.get("hold_min") or 0) * 60:
                    st["last_ok"], st["request"] = wall, False
            else:
                st["hot_since"] = None
            days = (wall - st["last_ok"]) / 86400
            m = self._now_dt.hour * 60 + self._now_dt.minute
            if days >= (p.get("interval_d") or 7) and m >= _hm(p.get("start"), 0):
                st["request"] = True
            return {"out": bool(st.get("request")), "days": round(days, 2)}, \
                "Aufheizen angefordert" if st.get("request") else f"letzte Desinfektion vor {days:.1f} Tagen"
        if t in DEVICE_OUTPUTS:
            d = devs.get(p.get("device") or "")
            if d is None:
                return {}, "Gerät nicht vorhanden"
            v = ins.get("in")
            if t == "out_switch":
                on = _bool(v)
                if on is None:
                    return {}, "Eingang fehlt – Gerät unverändert"
                cmd = {"switch": ("switch", {"on": on}),
                       "heater": ("power", {"watts": round(d.cfg.heater.max_power_w if on else 0), "stage": len(d.cfg.heater.stages_w or []) if on else 0}),
                       "wallbox": ("charge", {"enabled": on, "amps": d.cfg.loadpoint.min_current, "phases": 0}),
                       "heatpump": ("sg_ready", {"state": 3 if on else 2})}.get(d.kind)
                note = "ein" if on else "aus"
            elif t == "out_power":
                w = _num(v)
                if w is None:
                    return {}, "Eingang fehlt – Gerät unverändert"
                w = max(0.0, w)
                if d.kind == "heater":
                    w = min(w, d.cfg.heater.max_power_w)
                    cmd = ("power", {"watts": round(w), "stage": 0})
                elif d.kind == "wallbox":
                    lp = d.cfg.loadpoint
                    amps = w / (lp.voltage * max(1, lp.phases))
                    on = amps >= lp.min_current
                    cmd = ("charge", {"enabled": on, "amps": math.floor(min(lp.max_current, max(lp.min_current, amps))), "phases": 0})
                else:
                    cmd = None
                note = f"{w:.0f} W"
            else:
                s = _num(v)
                if s is None:
                    return {}, "Eingang fehlt – Gerät unverändert"
                cmd, note = ("sg_ready", {"state": int(max(1, min(4, round(s))))}), f"Zustand {int(max(1, min(4, round(s))))}"
            if cmd is None:
                return {}, "Gerätetyp passt nicht"
            if not d.cfg.control.active:
                return {}, f"{note} – Regelung des Geräts nicht freigegeben (Geräte → Regelung freigeben)"
            if not d.state.online:
                return {}, f"{note} – Gerät offline"
            targets[d.id] = cmd
            return {}, note
        if t == "out_notify":
            if B.get("in") is None:
                return {}, "Eingang fehlt"
            a = bool(B.get("in"))
            if a and not st.get("prev"):
                lvl = p.get("level") or "info"
                self.app.alerts.event(lvl, p.get("text") or b["name"], f"Logik: {b['name']}", None, lvl != "info")
            st["prev"] = a
            return {}, "ausgelöst" if a else ""
        if t == "out_value":
            return {"out": ins.get("in")}, ""
        return {}, "unbekannt"

    # ------------------------------------------------------------------ Anzeige
    def status(self) -> dict:
        return {"enabled": self.enabled,
                "blocks": {b["id"]: {"values": {k.split(".", 1)[1]: v for k, v in self.values.items()
                                                if k.startswith(f"blk:{b['id']}.")},
                                     "note": self.notes.get(b["id"], "")} for b in self.blocks},
                "controlled": self.controlled}
