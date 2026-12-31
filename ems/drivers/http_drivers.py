"""HTTP-basierte Geräte: go-e Charger, Shelly (Gen1/Gen2+), Fronius Ohmpilot (Solar API), OpenDTU, SHRDZM, smart1 Local API."""
from __future__ import annotations

import json
import logging
import re
import time
import xmlrpc.client

import httpx

from .base import Driver

log = logging.getLogger(__name__)


class HttpDriver(Driver):
    def __init__(self, host: str, port: int = 80, options: dict | None = None, timeout: float = 4.0):
        super().__init__(options)
        self.base = f"http://{host}" if port in (80, None) else f"http://{host}:{port}"
        self.client = httpx.AsyncClient(timeout=timeout)

    async def get(self, path: str, **params) -> dict:
        r = await self.client.get(self.base + path, params=params or None)
        r.raise_for_status()
        return r.json()

    async def close(self) -> None:
        await self.client.aclose()


# ----------------------------------------------------------------------------- go-e
GOE_KEYS = "car,nrg,amp,amx,frc,psm,eto,wh,tma,alw"


def goe_values(d: dict) -> dict:
    """go-e API-Schlüssel (HTTP oder MQTT) in kanonische Werte umrechnen."""
    nrg = d.get("nrg") or []
    car = int(d.get("car") or 0)
    status = {1: 0, 2: 2, 3: 1, 4: 1, 5: 3}.get(car, 0)
    cur = [nrg[i] if len(nrg) > i else None for i in (4, 5, 6)]
    phases_active = sum(1 for c in cur if c and c > 0.5) or None
    tma = [t for t in (d.get("tma") or []) if isinstance(t, (int, float))]
    return {
        "status": status,
        "power": float(nrg[11]) if len(nrg) > 11 and nrg[11] is not None else None,
        "current_l1": cur[0], "current_l2": cur[1], "current_l3": cur[2],
        "voltage_l1": nrg[0] if nrg else None, "voltage_l2": nrg[1] if len(nrg) > 1 else None,
        "voltage_l3": nrg[2] if len(nrg) > 2 else None,
        "energy_total_wh": d.get("eto"),
        "session_energy_wh": d.get("wh"),
        "max_current": d.get("amx") or d.get("amp"),
        "enabled": 1 if d.get("alw") else 0,
        "phases": {1: 1, 2: 3}.get(d.get("psm"), phases_active),
        "temperature": max(tma) if tma else None,
    }


def goe_set(params: dict | None) -> dict:
    """Ladevorgabe in go-e API-Schlüssel (frc 0 neutral/1 aus/2 ein, amx Strom flüchtig, psm 1/2 Phasen)."""
    if params is None:
        return {"frc": 0}
    q = {"frc": 2 if params.get("enabled") else 1}
    if params.get("enabled"):
        q["amx"] = int(round(params.get("amps", 6)))
    if params.get("phases") in (1, 3):
        q["psm"] = 1 if params["phases"] == 1 else 2
    return q


class GoeCharger(HttpDriver):
    """go-e Charger (HOMEfix/Gemini/V3/V4) über die lokale HTTP-API v2.

    car: 1 bereit/kein Fahrzeug, 2 lädt, 3 wartet auf Fahrzeug, 4 Ladung beendet, 5 Fehler
    frc: 0 neutral, 1 aus, 2 ein   |  amx: Ladestrom ohne Flash-Schreibzugriff
    psm: 1 = 1-phasig, 2 = 3-phasig
    """
    vendor = "go-e"
    model = "go-e Charger"
    kind = "wallbox"
    verified = False

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"charge"}
        self.supports_phase_switch = True

    async def read(self):
        d = await self.get("/api/status", filter=GOE_KEYS)
        out = goe_values(d)
        self.last = dict(out)
        return out

    async def control(self, name, params):
        if name != "charge":
            raise NotImplementedError(name)
        await self.get("/api/set", **goe_set(params))

    def control_refresh_s(self, name):
        return 60.0


# ----------------------------------------------------------------------------- Shelly
class ShellyBase(HttpDriver):
    vendor = "Shelly"
    verified = False

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.gen: int | None = None
        self.channel = int(self.options.get("channel", 0))

    async def setup(self):
        info = await self.get("/shelly")
        self.gen = int(info.get("gen") or 1)
        self.model = info.get("model") or info.get("type") or "Shelly"


class ShellySwitch(ShellyBase):
    """Shelly Relais (Plus/Pro/Gen3 über RPC, Gen1 über /relay)."""
    kind = "switch"

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"switch"}

    async def read(self):
        if self.gen and self.gen >= 2:
            d = await self.get("/rpc/Switch.GetStatus", id=self.channel)
            out = {"enabled": 1 if d.get("output") else 0, "power": d.get("apower"),
                   "energy_total_wh": (d.get("aenergy") or {}).get("total"),
                   "temperature": (d.get("temperature") or {}).get("tC"), "power_factor": d.get("pf")}
        else:
            d = await self.get("/status")
            relay = (d.get("relays") or [{}])[self.channel]
            meter = (d.get("meters") or [{}])
            m = meter[self.channel] if len(meter) > self.channel else {}
            out = {"enabled": 1 if relay.get("ison") else 0, "power": m.get("power"),
                   "energy_total_wh": (m.get("total") or 0) / 60 if m.get("total") is not None else None,
                   "temperature": d.get("temperature")}
        self.last = dict(out)
        return out

    async def control(self, name, params):
        if name != "switch":
            raise NotImplementedError(name)
        on = bool(params and params.get("on"))
        if params is None:
            return  # Schaltzustand beim Freigeben beibehalten
        if self.gen and self.gen >= 2:
            await self.get("/rpc/Switch.Set", id=self.channel, on="true" if on else "false")
        else:
            await self.get(f"/relay/{self.channel}", turn="on" if on else "off")


class ShellySgReady(ShellyBase):
    """Wärmepumpe mit SG-Ready über einen zweikanaligen Shelly (Kanal 0 = Relais 1, Kanal 1 = Relais 2).

    SG-Ready: 1 Sperre (1/0), 2 Normal (0/0), 3 Einschaltempfehlung (0/1), 4 Einschaltbefehl (1/1).
    """
    kind = "heatpump"
    RELAYS = {1: (True, False), 2: (False, False), 3: (False, True), 4: (True, True)}

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        self.capabilities = {"sg_ready"}
        self.ch1 = int(self.options.get("relay1_channel", 0))
        self.ch2 = int(self.options.get("relay2_channel", 1))

    async def _state(self, ch):
        if self.gen and self.gen >= 2:
            d = await self.get("/rpc/Switch.GetStatus", id=ch)
            return bool(d.get("output")), d.get("apower")
        d = await self.get(f"/relay/{ch}")
        return bool(d.get("ison")), None

    async def read(self):
        (r1, _), (r2, _) = await self._state(self.ch1), await self._state(self.ch2)
        state = next((k for k, v in self.RELAYS.items() if v == (r1, r2)), 2)
        out = {"sg_state": state, "relay1": int(r1), "relay2": int(r2)}
        self.last = dict(out)
        return out

    async def _set(self, ch, on):
        if self.gen and self.gen >= 2:
            await self.get("/rpc/Switch.Set", id=ch, on="true" if on else "false")
        else:
            await self.get(f"/relay/{ch}", turn="on" if on else "off")

    async def control(self, name, params):
        if name != "sg_ready":
            raise NotImplementedError(name)
        state = 2 if params is None else int(params.get("state", 2))
        r1, r2 = self.RELAYS.get(state, (False, False))
        await self._set(self.ch1, r1)
        await self._set(self.ch2, r2)


class ShellyEM(ShellyBase):
    """Shelly Pro 3EM / 3EM als Zähler (Gen2: EM.GetStatus, Gen1: /status emeters)."""
    kind = "meter"

    async def read(self):
        out: dict = {}
        if self.gen and self.gen >= 2:
            d = await self.get("/rpc/EM.GetStatus", id=0)
            out["power"] = d.get("total_act_power")
            for ph, key in (("l1", "a"), ("l2", "b"), ("l3", "c")):
                out[f"power_{ph}"] = d.get(f"{key}_act_power")
                out[f"current_{ph}"] = d.get(f"{key}_current")
                out[f"voltage_{ph}"] = d.get(f"{key}_voltage")
            p, s = out["power"], d.get("total_aprt_power")
            if p is not None and s:
                out["power_factor"] = min(1.0, abs(p) / s)
            try:
                e = await self.get("/rpc/EMData.GetStatus", id=0)
                out["energy_import_wh"] = e.get("total_act")
                out["energy_export_wh"] = e.get("total_act_ret")
            except Exception:
                pass
        else:
            d = await self.get("/status")
            em = d.get("emeters") or []
            out["power"] = sum(m.get("power") or 0 for m in em)
            for i, ph in enumerate(("l1", "l2", "l3")):
                if i < len(em):
                    out[f"power_{ph}"] = em[i].get("power")
                    out[f"current_{ph}"] = em[i].get("current")
                    out[f"voltage_{ph}"] = em[i].get("voltage")
            out["energy_import_wh"] = sum(m.get("total") or 0 for m in em)
            out["energy_export_wh"] = sum(m.get("total_returned") or 0 for m in em)
        out["grid_power"] = out.get("power")
        self.last = dict(out)
        return out


# ----------------------------------------------------------------------------- Fronius Ohmpilot
class FroniusOhmpilot(HttpDriver):
    """Fronius Ohmpilot über die Solar API des Wechselrichters bzw. Datamanagers (nur lesend).

    Der Ohmpilot wird vom Fronius-System selbst auf Überschuss geregelt; eine dokumentierte
    Schnittstelle zur Leistungsvorgabe durch fremde Energiemanager gibt es nicht.
    """
    vendor = "Fronius"
    model = "Ohmpilot (Solar API)"
    kind = "heater"
    verified = False

    async def read(self):
        d = await self.get("/solar_api/v1/GetOhmPilotRealtimeData.cgi", Scope="System")
        data = ((d.get("Body") or {}).get("Data") or {})
        dev = next(iter(data.values()), {}) if isinstance(data, dict) else {}
        out = {
            "power": dev.get("PowerReal_PAC_Sum"),
            "temperature": dev.get("Temperature_Channel_1"),
            "energy_total_wh": dev.get("EnergyReal_WAC_Sum_Consumed"),
            "status": dev.get("CodeOfState"),
        }
        self.last = dict(out)
        return out


# ----------------------------------------------------------------------------- OpenDTU
class OpenDTU(HttpDriver):
    """OpenDTU (Hoymiles/TSUN-Mikrowechselrichter) über die Web-API.

    Lesen: /api/livedata/status (Summe und je Wechselrichter Erreichbarkeit und Begrenzung in %).
    Begrenzen: POST /api/limit/config, relativ und nicht dauerhaft (limit_type 1) – schont den Speicher des
    Wechselrichters; nach dessen Neustart gilt wieder seine eigene Einstellung. Alle bekommen denselben Prozentwert.
    Der Befehl geht per Funk und braucht einige Sekunden, deshalb Mindestabstand, Kontrolle und Wiederholung hier.
    Schreiben verlangt immer das Admin-Passwort der OpenDTU (Basic-Auth, Benutzer admin).
    """
    vendor = "OpenDTU"
    model = "OpenDTU (Web-API)"
    kind = "inverter"
    verified = False
    GAP_S = 5.0            # Mindestabstand zwischen zwei Befehlen je Wechselrichter
    CONFIRM_S = 60.0       # so lange auf die Bestätigung warten, dann wiederholen und melden

    def __init__(self, host, port=80, options=None):
        super().__init__(host, port, options)
        if self.options.get("password"):
            self.client.auth = httpx.BasicAuth(str(self.options.get("username") or "admin"),
                                               str(self.options["password"]))
        self._auth_ok = False
        self._rated: float | None = None
        self._rated_next = 0.0
        self._want: int | None = None              # gewünschte Begrenzung in %, None = keine
        self._inv: dict[str, dict] = {}            # Seriennummer → {reachable, limit, sent, at, since}

    @staticmethod
    def _v(d, key, factor=1.0):
        x = (d or {}).get(key)
        if isinstance(x, dict):
            x = x.get("v")
        return float(x) * factor if isinstance(x, (int, float)) else None

    async def setup(self):
        if self.options.get("password"):
            r = await self.client.get(self.base + "/api/security/authenticate")
            self._auth_ok = r.status_code == 200

    async def _read_rated(self) -> None:
        """Nennleistung aller Wechselrichter; ohne sie lassen sich Watt nicht in Prozent umrechnen."""
        now = time.monotonic()
        if not self._auth_ok or now < self._rated_next:
            return
        self._rated_next = now + (300 if self._rated else 30)
        try:
            d = await self.get("/api/limit/status")
        except (httpx.HTTPError, ValueError) as exc:
            log.debug("OpenDTU: Nennleistung nicht lesbar: %s", exc)
            return
        power = [float(x.get("max_power") or 0) for x in d.values() if isinstance(x, dict)]
        if power and all(power):                   # nach einem Neustart der OpenDTU nachts noch unbekannt
            self._rated = sum(power)
            self.capabilities.add("pv_limit")

    async def read(self):
        d = await self.get("/api/livedata/status")
        await self._read_rated()
        total = d.get("total") or {}
        invs = d.get("inverters") or []
        reachable = [i for i in invs if i.get("reachable", True)]
        dc = 0.0
        for inv in reachable:
            for ch in (inv.get("DC") or {}).values():
                dc += self._v(ch, "Power") or 0.0
        y_unit = ((total.get("YieldTotal") or {}).get("u") or "kWh").lower()
        out = {
            "ac_power": self._v(total, "Power"),
            "pv_power": dc or self._v(total, "Power"),
            "energy_total_wh": self._v(total, "YieldTotal", 1000.0 if y_unit == "kwh" else 1.0),
            "energy_today_wh": self._v(total, "YieldDay"),
            "inverters_online": float(len(reachable)),
        }
        if self._rated:
            out["rated_power"] = self._rated
        for i in invs:
            sn = str(i.get("serial") or "")
            if not sn:
                continue
            st = self._inv.setdefault(sn, {"sent": None, "at": 0.0, "since": 0.0, "reachable": False})
            on = bool(i.get("reachable", True))
            if on and not st["reachable"]:
                st["sent"] = None                  # war weg (nachts): seine Begrenzung ist verloren
            st.update(reachable=on, limit=i.get("limit_relative"), name=str(i.get("name") or "Wechselrichter"))
        try:
            await self._send_limits()
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            log.warning("OpenDTU: Begrenzung nicht gesendet: %s", exc)
        self._update_messages(out["ac_power"])
        self.last = dict(out)
        return out

    def _open(self, st: dict) -> bool:
        """Befehl gesendet, aber vom Wechselrichter noch nicht bestätigt?"""
        return st["sent"] is not None and (st.get("limit") is None or abs(st["limit"] - st["sent"]) >= 0.6)

    async def _send_limits(self, force: bool = False) -> None:
        if self._want is None:
            return
        now = time.monotonic()
        for sn, st in self._inv.items():
            if not st["reachable"]:
                continue
            open_, changed = self._open(st), st["sent"] != self._want
            if not (changed or open_) or (not (force and changed) and st["at"] and now - st["at"] < (self.GAP_S if changed else self.CONFIRM_S)):
                continue
            st["at"] = now
            r = await self.client.post(self.base + "/api/limit/config", data={"data": json.dumps(
                {"serial": sn, "limit_type": 1, "limit_value": float(self._want)})})
            if r.status_code == 401:
                raise RuntimeError("OpenDTU lehnt den Befehl ab: Admin-Passwort prüfen")
            r.raise_for_status()
            res = r.json()
            if res.get("type") != "success":
                raise RuntimeError(f"OpenDTU lehnt die Begrenzung ab: {str(res.get('message') or 'unbekannter Fehler')[:120]}")
            if changed and (st["sent"] is None or not open_):
                st["since"] = now                  # Beginn des Wartens; schnelle Folgebefehle setzen es nicht zurück
            st["sent"] = self._want

    def _update_messages(self, power: float | None = None) -> None:
        msgs = []
        if not self.options.get("password"):
            msgs.append({"level": "info", "text": "Nur Anzeige: Für die Leistungsbegrenzung das Admin-Passwort der OpenDTU eintragen."})
        elif not self._auth_ok:
            msgs.append({"level": "warn", "text": "Admin-Passwort der OpenDTU ist falsch – keine Leistungsbegrenzung möglich."})
        elif not self._rated:
            msgs.append({"level": "info", "text": "Leistungsbegrenzung noch nicht möglich: Die OpenDTU kennt die Nennleistung der "
                                                  "Wechselrichter noch nicht (nach einem Neustart erst bei Tageslicht)."})
        now, idle = time.monotonic(), power is not None and power < max(20.0, 0.01 * (self._rated or 0))
        for st in self._inv.values():
            if idle:
                st["since"] = now                  # in der Dämmerung bestätigen sie nichts mehr; ohne Leistung gibt es nichts zu begrenzen
            if self._want is not None and st["reachable"] and self._open(st) and now - st["since"] >= self.CONFIRM_S:
                msgs.append({"level": "warn", "text": f"{st['name']} bestätigt die Leistungsbegrenzung nicht – Funkverbindung prüfen und "
                                                      "ob in der OpenDTU beim Wechselrichter das Senden von Befehlen erlaubt ist."})
        self.messages = msgs

    async def control(self, name, params):
        if name != "pv_limit":
            raise NotImplementedError(name)
        if params is None:
            want = 100
        else:
            rated = params.get("rated") or self._rated
            if not rated:
                raise RuntimeError("Nennleistung der Wechselrichter unbekannt")
            want = int(max(0.0, min(100.0, params["watts"] / rated * 100.0)))      # abrunden: nie über der Vorgabe
        self._want = want
        await self._send_limits()

    async def close(self) -> None:
        try:
            await self._send_limits(force=True)    # letzte Vorgabe (Freigabe, sichere Grenze) nicht liegen lassen
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            log.warning("OpenDTU: letzte Begrenzung nicht gesendet: %s", exc)
        await super().close()

    def limit_revert_s(self):
        return 0                                   # Begrenzung bleibt bis zum Neustart des Wechselrichters


# ----------------------------------------------------------------------------- SHRDZM
def obis_float(d: dict, key: str) -> float | None:
    """OBIS-Wert aus dem SHRDZM-JSON lesen; Werte kommen meist als Text ("237.60")."""
    x = (d or {}).get(key)
    if isinstance(x, str):
        x = x.strip().split(" ")[0].replace(",", ".")
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


class ShrdzmMeter(HttpDriver):
    """SHRDZM Smartmeter-Modul (Kundenschnittstelle der österreichischen Smart Meter) über REST.

    GET /getLastData?user=…&password=… liefert die zuletzt gelesenen OBIS-Werte als JSON, z. B.
    1.7.0/2.7.0 Bezug/Einspeisung in W, 1.8.0/2.8.0 Zählerstände in Wh, 16.7.0 saldierte Leistung,
    32/52/72.7.0 Spannungen, 31/51/71.7.0 Ströme. Welche Schlüssel vorkommen, hängt vom Zähler ab.
    """
    vendor = "SHRDZM"
    model = "Smartmeter-Modul (REST)"
    kind = "meter"
    verified = False

    async def read(self):
        d = await self.get("/getLastData", user=str(self.options.get("user") or "admin"),
                           password=str(self.options.get("password") or ""))
        imp, exp, net = obis_float(d, "1.7.0"), obis_float(d, "2.7.0"), obis_float(d, "16.7.0")
        if imp is not None or exp is not None:
            power = (imp or 0.0) - (exp or 0.0)
        else:
            power = net
        out = {"power": power, "grid_power": power,
               "energy_import_wh": obis_float(d, "1.8.0"), "energy_export_wh": obis_float(d, "2.8.0")}
        for ph, v, i in (("l1", "32.7.0", "31.7.0"), ("l2", "52.7.0", "51.7.0"), ("l3", "72.7.0", "71.7.0")):
            out[f"voltage_{ph}"] = obis_float(d, v)
            out[f"current_{ph}"] = obis_float(d, i)
        pf = obis_float(d, "13.7.0")
        if pf is not None:
            out["power_factor"] = pf / 100.0 if pf > 1.0 else pf
        q_imp, q_exp = obis_float(d, "3.7.0"), obis_float(d, "4.7.0")
        if q_imp is not None or q_exp is not None:
            out["reactive_power"] = (q_imp or 0.0) - (q_exp or 0.0)
        self.last = dict(out)
        return out


# ----------------------------------------------------------------------------- smart1 Local API
def _num(x) -> float | None:
    if isinstance(x, bool):
        return float(x)
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str) and x.strip():
        try:
            return float(x.strip().replace(",", "."))
        except ValueError:
            return None
    return None


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9äöüß]+", "", str(text or "").lower())


# Zuordnung: Optionsname -> Standard-Anzeigename des smart1-Elements (wie in der smart1-Konfiguration)
SMART1_MAP = {
    "item_pv": "PV gesamt",
    "item_import": "Bezug",
    "item_export": "Einspeisung",
    "item_charge": "Speicher Ladeleistung gesamt",
    "item_discharge": "Speicher Entladeleistung gesamt",
    "item_soc": "SOC gesamt",
}
_UNIT_FACTOR = {"w": 1.0, "kw": 1000.0, "mw": 1e6}


class Smart1LocalApi(HttpDriver):
    """smart1 Energiemanager über die lokale XML-RPC-Schnittstelle (Port 20000, nur lesen).

    getAllCurrentLinearValues(passwort) liefert alle Sensoren, Zähler und Regelungen mit Schlüssel,
    Namen, aktuellem Wert und Einheit. Alle Elemente werden als Rohwerte mit Namen angezeigt; die
    Werte für die Anlage werden über den Namen (oder Schlüssel) des Elements zugeordnet.
    """
    vendor = "smart1"
    model = "smart1 Local API"
    kind = "ems"
    verified = False

    DETAIL_S = 60.0          # Geräteinfo, Tages-/Jahreswerte und PV-Konfiguration seltener abfragen

    def __init__(self, host, port=20000, options=None):
        super().__init__(host, port, options)
        self.point_meta: dict[str, dict] = {}
        self._detail_at = 0.0
        self._detail_raw: dict[str, float | None] = {}
        self._detail_meta: dict[str, dict] = {}
        self._detail_msgs: list[dict] = []
        self._unsupported: set[str] = set()

    async def call(self, method: str, *args):
        body = xmlrpc.client.dumps((str(self.options.get("password") or ""), *args), method)
        r = await self.client.post(self.base + "/", content=body.encode("utf-8"),
                                   headers={"Content-Type": "text/xml"})
        r.raise_for_status()
        try:
            (res,), _ = xmlrpc.client.loads(r.content)
        except xmlrpc.client.Fault as e:
            raise RuntimeError(f"smart1 Local API: {e.faultString.strip()[:120]}") from None
        if not isinstance(res, dict):
            raise RuntimeError("smart1 Local API: unerwartete Antwort")
        if res.get("ErrorCode") not in (0, "0", None):
            msg = str(res.get("ErrorString") or "").strip() or f"Fehlercode {res.get('ErrorCode')}"
            raise RuntimeError(f"smart1 Local API: {msg[:120]}")
        return res.get("Reply") or {}

    @staticmethod
    def _flag(v, default=True) -> bool:
        if v is None or v == "":
            return default
        if isinstance(v, str):
            return v.strip().lower() not in ("0", "false", "nein", "no", "aus")
        return bool(v)

    async def read(self):
        reply = await self.call("getAllCurrentLinearValues")
        raw: dict[str, float | None] = {}
        meta: dict[str, dict] = {}
        by_name: dict[str, tuple[float | None, str]] = {}
        for key, item in reply.items():
            if not isinstance(item, dict):
                continue
            k = re.sub(r"[^A-Za-z0-9_]+", "_", str(item.get("Key") or key))[:64]
            unit = str(item.get("Unit") or "")
            val = _num(item.get("Current_Value")) if self._flag(item.get("Valid")) else None
            raw[k] = val
            meta[k] = {"label": str(item.get("Name") or k)[:60], "unit": unit[:12]}
            for ident in (item.get("Name"), item.get("Key"), key):
                if ident:
                    by_name.setdefault(_norm(ident), (val, unit))
        await self._details()
        invalid = [meta[k]["label"] for k, v in raw.items() if v is None]
        raw.update(self._detail_raw)
        meta.update(self._detail_meta)
        self.point_meta = meta
        msgs = list(self._detail_msgs)
        if invalid:
            msgs.append({"level": "warn", "text": "Kein gültiger Wert: " + ", ".join(sorted(invalid)[:8])
                         + (f" und {len(invalid) - 8} weitere" if len(invalid) > 8 else "")})
        self.messages = msgs

        def pick(opt: str) -> float | None:
            name = self.options.get(opt)
            name = str(SMART1_MAP[opt] if name is None or not str(name).strip() else name).strip()
            if name == "-":
                return None
            val, unit = by_name.get(_norm(name), (None, ""))
            f = _UNIT_FACTOR.get(unit.strip().lower(), 1.0)
            return val * f if val is not None else None

        use_pv = self._flag(self.options.get("use_pv"))
        use_bat = self._flag(self.options.get("use_battery"))
        pv, imp, exp = pick("item_pv"), pick("item_import"), pick("item_export")
        chg, dis, soc = pick("item_charge"), pick("item_discharge"), pick("item_soc")
        out: dict[str, float | None] = {}
        out["pv_power"] = pv if use_pv else None
        bat = None
        if use_bat and (chg is not None or dis is not None):
            bat = (chg or 0.0) - (dis or 0.0)
        out["battery_power"] = bat
        out["battery_soc"] = soc if use_bat else None
        if (use_pv and pv is not None) or bat is not None:
            out["ac_power"] = ((pv or 0.0) if use_pv else 0.0) - (bat or 0.0)
        else:
            out["ac_power"] = None
        out["grid_power"] = (imp or 0.0) - (exp or 0.0) if (imp is not None or exp is not None) else None
        self.last = {**raw, **out}          # Rohwerte (mit Namen) für Anzeige, Sensoren und Alarme
        return out

    async def device_info(self) -> dict:
        return await self.call("getDeviceInfo")

    # Stichwörter für den Zuordnungsvorschlag im Übernahme-Assistenten (normalisierte Namen)
    _GUESS = {
        "item_pv": (("pv", "photovoltaik", "solar", "erzeugung"), ("speicher", "batterie", "akku")),
        "item_import": (("bezug", "import", "netzbezug"), ("speicher", "batterie", "akku")),
        "item_export": (("einspeis", "export", "lieferung"), ("speicher", "batterie", "akku")),
        "item_charge": (("ladeleistung", "laden", "ladung", "charge"), ("entlad", "discharge")),
        "item_discharge": (("entladeleistung", "entlad", "discharge"), ()),
        "item_soc": (("soc", "ladestand", "ladezustand"), ()),
    }

    def _suggest(self, items: list[dict]) -> dict[str, str]:
        """Vorschlag für die Elemente von PV, Netz und Speicher (Name des smart1-Elements oder "-")."""
        names = {_norm(i["name"]): i for i in items}
        out: dict[str, str] = {}
        for opt, (want, avoid) in self._GUESS.items():
            cur = str(self.options.get(opt) or "").strip()
            if cur == "-" or (cur and _norm(cur) in names):
                out[opt] = cur                                 # bisherige Einstellung passt
                continue
            if _norm(SMART1_MAP[opt]) in names:
                out[opt] = names[_norm(SMART1_MAP[opt])]["name"]
                continue
            power = opt != "item_soc"
            cands = []
            for it in items:
                n, unit = _norm(it["name"]), it["unit"].strip().lower()
                if power and unit not in _UNIT_FACTOR or not power and unit != "%":
                    continue
                if not any(w in n for w in want) or any(w in n for w in avoid):
                    continue
                if opt in ("item_charge", "item_discharge", "item_soc") and not any(
                        w in n for w in ("speicher", "batterie", "akku", "soc", "bat")):
                    continue
                cands.append((("gesamt" in n or "summe" in n or "total" in n) * -1, len(n), it["name"]))
            out[opt] = sorted(cands)[0][2] if cands else "-"
        return out

    async def inventory(self) -> dict:
        """Bestandsaufnahme für den Übernahme-Assistenten: Geräteinfo, alle Elemente, Wechselrichter, Vorschlag.

        Nur lesende Aufrufe. Die Schlüssel der Elemente entsprechen denen der Rohwerte (für Sensoren)."""
        dev = await self.call("getDeviceInfo")
        reply = await self.call("getAllCurrentLinearValues")
        lin = await self._optional("getLinearDevices")
        pvc = await self._optional("getPhotovoltaicConfiguration")
        info = {str(k): v for k, v in (dev or {}).items() if isinstance(v, (str, int, float)) and v != ""}
        lin_by = {}
        if isinstance(lin, dict):
            for key, it in lin.items():
                if isinstance(it, dict):
                    lin_by[str(it.get("Key") or key)] = it
        items, totals = [], []
        for key, item in (reply or {}).items():
            if not isinstance(item, dict):
                continue
            ident = str(item.get("Key") or key)
            k = re.sub(r"[^A-Za-z0-9_]+", "_", ident)[:64]
            name = str(item.get("Name") or k)[:60]
            unit = str(item.get("Unit") or "")[:12]
            ld = lin_by.get(ident) or {}
            typ = str(ld.get("LinearType") or item.get("LinearType") or "").strip()
            items.append({"key": k, "name": name, "unit": unit, "type": typ,
                          "value": _num(item.get("Current_Value")) if self._flag(item.get("Valid")) else None,
                          "valid": self._flag(item.get("Valid"))})
            if ld.get("Unit_Time_Add"):                      # Energiezähler: Tages-/30-Tage-/Jahreswerte
                e_unit = f"{ld.get('Unit') or ''}{ld.get('Unit_Time_Add') or ''}"
                for fld, suffix, lbl in (("Today_Usage", "heute", "heute"), ("30Day_Usage", "30t", "30 Tage"),
                                         ("Year_Usage", "jahr", "Jahr")):
                    v = _num(ld.get(fld))
                    if v is not None:
                        totals.append({"key": re.sub(r"[^A-Za-z0-9_]+", "_", f"{ident}_{suffix}")[:64],
                                       "name": f"{name} {lbl}"[:60], "unit": e_unit[:12], "type": "Zähler",
                                       "value": v, "valid": True, "parent": k})
        inverters = []
        invs = (pvc or {}).get("Inverters") if isinstance(pvc, dict) else None
        if isinstance(invs, dict):
            for key, inv in invs.items():
                if not isinstance(inv, dict):
                    continue
                strings = [v for k2, v in inv.items() if str(k2).startswith("String_") and isinstance(v, dict)]
                safe = re.sub(r"[^A-Za-z0-9_]+", "_", str(key))
                inverters.append({
                    "key": safe, "name": str(inv.get("desc") or key)[:60],
                    "configured": str(inv.get("Configured") or ""), "monitoring": str(inv.get("Monitoring") or ""),
                    "strings": len(strings),
                    "pac": sum(_num(x.get("PAC")) or 0.0 for x in strings),
                    "keys": [f"{safe}_pac", f"{safe}_pdc"]
                            + [f"{safe}_s{x.get('StringID')}_pdc" for x in strings if x.get("StringID") is not None]})
        return {"info": info, "items": items, "totals": totals, "inverters": inverters,
                "suggest": self._suggest(items),
                "unsupported": sorted(self._unsupported)}

    async def config_files(self) -> dict[str, str]:
        """Konfiguration des smart1 abrufen (nur lesen) → {dateiname: text}."""
        from ..smart1_config import unpack
        last = None
        for method in ("getConfigurationFileCompressed", "getConfigurationFile"):
            if method in self._unsupported:
                continue
            try:
                reply = await self.call(method)
            except RuntimeError as exc:
                if "password" in str(exc).lower() or "passwort" in str(exc).lower():
                    raise
                self._unsupported.add(method)
                last = exc
                continue
            data = self._payload(reply)
            if data:
                return unpack(data)
        raise RuntimeError("Die Firmware liefert die Konfiguration nicht über die Local API"
                           + (f" ({last})" if last else "") + " – stattdessen die Sicherungsdatei (.s1conf) hochladen")

    @staticmethod
    def _payload(reply):
        """Dateiinhalt aus der Antwort: Binärdaten, Base64-/Klartext oder ein Feld eines Dicts."""
        if isinstance(reply, xmlrpc.client.Binary):
            return reply.data
        if isinstance(reply, (bytes, bytearray)):
            return bytes(reply)
        if isinstance(reply, str):
            return reply if len(reply) > 20 else None
        if isinstance(reply, dict):
            keys = sorted(reply, key=lambda k: not any(w in str(k).lower() for w in ("file", "data", "content", "conf")))
            for k in keys:
                v = Smart1LocalApi._payload(reply[k])
                if v:
                    return v
        if isinstance(reply, list):
            for v in reply:
                v = Smart1LocalApi._payload(v)
                if v:
                    return v
        return None

    @staticmethod
    def _alerts(reply) -> list[dict]:
        """Antwort von getAlertList → Gerätemeldungen [{level, text}] (nur aktive Alarme)."""
        items = list(reply.values()) if isinstance(reply, dict) else reply if isinstance(reply, list) else []
        out = []
        for it in items:
            if not isinstance(it, dict):
                continue
            active = it.get("Active", it.get("active", it.get("State", True)))
            if isinstance(active, str):
                active = active.strip().lower() not in ("0", "false", "off", "inactive", "inaktiv", "no")
            if not active:
                continue
            text = next((str(it[k]).strip() for k in ("Text", "Message", "Description", "Name", "text", "message", "name")
                         if it.get(k)), "")
            if not text:
                continue
            lvl = str(it.get("Level") or it.get("Priority") or it.get("Type") or it.get("Severity") or "").lower()
            level = "error" if any(w in lvl for w in ("error", "fehler", "critical", "alarm", "high", "3", "2")) else "warn"
            out.append({"level": level, "text": f"smart1-Alarm: {text[:150]}"})
        return out[:20]

    async def _optional(self, method: str):
        """Aufruf, den ältere Firmware evtl. nicht kennt – Fehler werden gemerkt und nicht wiederholt."""
        if method in self._unsupported:
            return None
        try:
            return await self.call(method)
        except RuntimeError as exc:
            if "password" in str(exc).lower() or "passwort" in str(exc).lower():
                raise
            log.info("smart1 Local API: %s nicht verfügbar (%s)", method, exc)
            self._unsupported.add(method)
            return None
        except httpx.HTTPError:
            return None

    async def _details(self) -> None:
        import time as _time
        now = _time.monotonic()
        if self._detail_at and now - self._detail_at < self.DETAIL_S:
            return
        self._detail_at = now
        raw: dict[str, float | None] = {}
        meta: dict[str, dict] = {}
        msgs: list[dict] = []

        def put(key, label, val, unit=""):
            k = re.sub(r"[^A-Za-z0-9_]+", "_", key)[:64]
            raw[k] = val
            meta[k] = {"label": str(label)[:60], "unit": str(unit)[:12]}

        # Geräteangaben und Systemstatus
        dev = await self._optional("getDeviceInfo")
        if isinstance(dev, dict):
            info = {"Firmware": dev.get("FullVersion") or dev.get("Version"), "Firmware-Datum": dev.get("VersionReleaseDate"),
                    "Seriennummer": dev.get("SerialNumber"), "Hardware": dev.get("HardwareRevision"),
                    "Produktionsdatum": dev.get("ProductionDate"), "Watchdog": dev.get("Watchdog")}
            status = str(dev.get("SystemStatus") or "").strip()
            code = dev.get("SystemStatusCode")
            if status or code not in (None, ""):
                info["Systemstatus"] = f"{status or '–'}" + (f" (Code {code})" if code not in (None, "") else "")
            self.info = {k: str(v)[:120] for k, v in info.items() if v not in (None, "")}
            c = _num(code)
            if c is not None:
                put("system_status_code", "Systemstatus-Code", c)
            st = status.lower()
            if st and st not in ("info", "ok", "normal", "running", "online"):
                level = "error" if any(w in st for w in ("error", "fehler", "critical", "fatal", "alarm")) else "warn"
                msgs.append({"level": level, "text": f"Systemstatus „{status}“" + (f" (Code {code})" if code not in (None, "") else "")})

        # Alarme des smart1 (ältere Firmware kennt den Aufruf evtl. nicht)
        alerts = await self._optional("getAlertList")
        if alerts:
            msgs += self._alerts(alerts)

        # Tages-, 30-Tage- und Jahreswerte der Zähler, Schaltzustand der Regelungen
        lin = await self._optional("getLinearDevices")
        if isinstance(lin, dict):
            for key, it in lin.items():
                if not isinstance(it, dict):
                    continue
                k, name = str(it.get("Key") or key), str(it.get("Name") or key)
                e_unit = f"{it.get('Unit') or ''}{it.get('Unit_Time_Add') or ''}"
                if it.get("Unit_Time_Add"):              # Energiezähler (z. B. W + h = Wh)
                    for fld, suffix, lbl in (("Today_Usage", "heute", "heute"), ("30Day_Usage", "30t", "30 Tage"),
                                             ("Year_Usage", "jahr", "Jahr")):
                        v = _num(it.get(fld))
                        if v is not None:
                            put(f"{k}_{suffix}", f"{name} {lbl}", v, e_unit)
                if str(it.get("LinearType")) == "regulation":
                    for fld, suffix, lbl, unit in (("SwitchState", "schaltzustand", "Schaltzustand", it.get("Unit") or "%"),
                                                   ("SwitchMode", "modus", "Schaltmodus", "")):
                        v = _num(it.get(fld))
                        if v is not None:
                            put(f"{k}_{suffix}", f"{name} {lbl}", v, unit)

        # Wechselrichter und Strings aus der PV-Konfiguration
        pvc = await self._optional("getPhotovoltaicConfiguration")
        invs = (pvc or {}).get("Inverters") if isinstance(pvc, dict) else None
        if isinstance(invs, dict):
            total = 0.0
            for key, inv in invs.items():
                if not isinstance(inv, dict):
                    continue
                name = str(inv.get("desc") or key)
                strings = [v for k2, v in inv.items() if str(k2).startswith("String_") and isinstance(v, dict)]
                pac = sum(_num(x.get("PAC")) or 0.0 for x in strings)
                pdc = sum(_num(x.get("PDC")) or 0.0 for x in strings)
                total += pac
                put(f"{key}_pac", f"{name} AC-Leistung", pac, "W")
                put(f"{key}_pdc", f"{name} DC-Leistung", pdc, "W")
                for x in strings:
                    sid = x.get("StringID") or len(raw)
                    put(f"{key}_s{sid}_udc", f"{name} String {sid} Spannung", _num(x.get("UDC")), "V")
                    put(f"{key}_s{sid}_pdc", f"{name} String {sid} DC-Leistung", _num(x.get("PDC")), "W")
                    t = _num(x.get("Temperature")) or _num(x.get("TEMP"))
                    if t:
                        put(f"{key}_s{sid}_temp", f"{name} String {sid} Temperatur", t, "°C")
                conf = str(inv.get("Configured") or "").strip()
                if conf and conf.lower() != "ok":
                    msgs.append({"level": "warn", "text": f"Wechselrichter {name}: Konfiguration „{conf}“"})
                if str(inv.get("Monitoring") or "").lower() == "off":
                    msgs.append({"level": "info", "text": f"Wechselrichter {name}: Überwachung aus"})
            put("pv_wechselrichter_summe", "PV Wechselrichter gesamt (AC)", total, "W")
        self._detail_raw, self._detail_meta, self._detail_msgs = raw, meta, msgs


HTTP_DRIVERS = {
    "goe_http": {"cls": GoeCharger, "name": "go-e Charger (HTTP-API v2)", "vendor": "go-e", "kind": "wallbox",
                 "port": 80, "verified": False, "source": "go-e API v2 Dokumentation",
                 "phase_switch": True, "controls": ["charge"], "group": "goe",
                 "hint": "Lokale HTTP-API v2 in der go-e App aktivieren (Internet → Erweiterte Einstellungen → "
                         "„Lokale HTTP-API v2 aktivieren“)."},
    "goe_mqtt": {"cls": None, "name": "go-e Charger (MQTT)", "vendor": "go-e", "kind": "wallbox",
                 "port": 1883, "verified": False, "source": "go-e API v2 Dokumentation (MQTT)",
                 "phase_switch": True, "controls": ["charge"], "group": "goe", "protocol": "mqtt",
                 "params": {"serial": {"label": "Seriennummer (leer = automatisch)", "type": "str", "default": ""},
                            "topic_prefix": {"label": "Topic-Präfix", "type": "str", "default": "go-eCharger"},
                            "username": {"label": "MQTT-Benutzer", "type": "str", "default": ""},
                            "password": {"label": "MQTT-Passwort", "type": "str", "default": ""}},
                 "hint": "Adresse = MQTT-Broker (z. B. Mosquitto/Home Assistant), nicht die Wallbox. In der go-e App "
                         "unter Internet → Erweiterte Einstellungen → MQTT den Broker eintragen, MQTT aktivieren und "
                         "„Schreiben erlauben“ einschalten (ab Firmware 051.5), sonst kann das EMS nicht steuern."},
    "opendtu_http": {"cls": OpenDTU, "name": "OpenDTU (Web-API, regelbar)", "vendor": "OpenDTU",
                     "kind": "inverter", "port": 80, "verified": False, "source": "OpenDTU Web-API",
                     "group": "opendtu", "controls": ["pv_limit"],
                     "params": {"password": {"label": "Admin-Passwort der OpenDTU", "type": "str", "default": "",
                                             "help": "Für die Leistungsbegrenzung nötig; zum reinen Lesen nur, wenn die Web-API geschützt ist"}},
                     "hint": "Funktioniert mit jeder OpenDTU-Firmware. Summe aller angemeldeten Wechselrichter. "
                             "Mit Admin-Passwort lässt sich die Leistung begrenzen: gleicher Prozentwert für alle, nicht dauerhaft "
                             "gespeichert, wirkt per Funk nach einigen Sekunden. In der OpenDTU muss beim Wechselrichter "
                             "das Senden von Befehlen erlaubt sein."},
    "shelly_switch": {"cls": ShellySwitch, "name": "Shelly Relais (Plus/Pro/Gen1)", "vendor": "Shelly",
                      "kind": "switch", "port": 80, "verified": False, "source": "Shelly API",
                      "params": {"channel": {"label": "Kanal", "default": 0, "type": "int"}},
                      "controls": ["switch"]},
    "shelly_sgready": {"cls": ShellySgReady, "name": "Wärmepumpe SG-Ready über Shelly (2 Kanäle)", "vendor": "Shelly",
                       "kind": "heatpump", "port": 80, "verified": False, "source": "Shelly API, SG-Ready-Standard (BWP)",
                       "controls": ["sg_ready"],
                       "params": {"relay1_channel": {"label": "Kanal für SG-Ready-Kontakt 1", "default": 0, "type": "int"},
                                  "relay2_channel": {"label": "Kanal für SG-Ready-Kontakt 2", "default": 1, "type": "int"}},
                       "hint": "Zweikanaliger Shelly (z. B. Plus 2PM, Pro 2) mit potenzialfreien Kontakten an den "
                               "SG-Ready-Eingängen der Wärmepumpe. Zustände: 1 Sperre, 2 Normal, 3 Empfehlung, 4 Befehl."},
    "shrdzm_http": {"cls": ShrdzmMeter, "name": "SHRDZM Smartmeter-Modul (REST)", "vendor": "SHRDZM", "group": "shrdzm",
                    "kind": "meter", "port": 80, "verified": False,
                    "source": "SHRDZM REST-Schnittstelle /getLastData (OBIS-Kennzahlen)",
                    "params": {"user": {"label": "Benutzer (wie im SHRDZM-Webinterface)", "type": "str",
                                        "default": "admin"},
                               "password": {"label": "Passwort (wie im SHRDZM-Webinterface)", "type": "str",
                                            "default": ""}},
                    "hint": "Liest den Netzanschlusszähler über die Kundenschnittstelle des Smart Meters. "
                            "Im SHRDZM-Webinterface muss der Schlüssel des Netzbetreibers eingetragen sein und "
                            "Werte müssen dort angezeigt werden. Benutzer und Passwort sind die Zugangsdaten des "
                            "Moduls. Netzleistung = 1.7.0 − 2.7.0 (positiv = Bezug). Der Zähler liefert je nach "
                            "Typ nur alle 1–5 s neue Werte; fehlende Kennzahlen bleiben leer."},
    "smart1_localapi": {"cls": Smart1LocalApi, "name": "smart1 Local API (XML-RPC)", "vendor": "smart1",
                        "group": "smart1", "kind": "ems", "port": 20000, "verified": False,
                        "source": "smart1 LocalAPI (XML-RPC, getAllCurrentLinearValues)",
                        "params": {
                            "password": {"label": "Local-API-Passwort (Standard: Unlock Key)", "type": "password",
                                         "default": ""},
                            "use_pv": {"label": "PV übernehmen", "type": "bool", "default": True,
                                       "help": "aus, wenn die Wechselrichter schon als eigene Geräte eingebunden sind"},
                            "use_battery": {"label": "Speicher übernehmen", "type": "bool", "default": True,
                                            "help": "aus, wenn die Speicher schon als eigene Geräte eingebunden sind"},
                            "item_pv": {"label": "Element PV-Leistung", "type": "str", "default": SMART1_MAP["item_pv"]},
                            "item_import": {"label": "Element Netzbezug", "type": "str",
                                            "default": SMART1_MAP["item_import"]},
                            "item_export": {"label": "Element Einspeisung", "type": "str",
                                            "default": SMART1_MAP["item_export"]},
                            "item_charge": {"label": "Element Speicher-Ladeleistung", "type": "str",
                                            "default": SMART1_MAP["item_charge"]},
                            "item_discharge": {"label": "Element Speicher-Entladeleistung", "type": "str",
                                               "default": SMART1_MAP["item_discharge"]},
                            "item_soc": {"label": "Element Ladestand (SOC)", "type": "str",
                                         "default": SMART1_MAP["item_soc"]}},
                        "hint": "Lokale Schnittstelle des smart1 auf Port 20000 (ab Firmware 1.19, standardmäßig "
                                "aktiv). Passwort ist der Unlock Key, sofern in der smart1-Konfiguration nicht "
                                "geändert. Alle Sensoren, Zähler und Regelungen erscheinen mit ihrem Namen in der "
                                "Geräteansicht. Für die Anlage werden die Elemente über ihren Namen zugeordnet "
                                "(Groß-/Kleinschreibung egal; leeres Feld = grau angezeigter Standardname, „-“ = nicht verwenden). Nur lesen."},
    "shelly_em": {"cls": ShellyEM, "name": "Shelly Pro 3EM / 3EM", "vendor": "Shelly", "kind": "meter",
                  "port": 80, "verified": False, "source": "Shelly API"},
    "fronius_ohmpilot_solarapi": {"cls": FroniusOhmpilot, "name": "Fronius Ohmpilot (nur Anzeige über Solar API des Wechselrichters)",
                         "vendor": "Fronius", "kind": "heater", "port": 80, "verified": False,
                         "source": "Fronius Solar API v1"},
}
