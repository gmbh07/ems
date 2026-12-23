"""Automatische Gerätesuche im lokalen Netz.

1. Alle Adressen des Subnetzes auf offene Ports prüfen (502, 1502, 80)
2. Modbus: SunSpec-Kennung "SunS" auf üblichen Unit-IDs, danach die discovery-Proben der Profile
3. HTTP: Shelly (/shelly), go-e (/api/status), OpenDTU (/api/livedata/status), Fronius Solar API (Ohmpilot)
Ergebnis: Vorschläge, die in der Oberfläche mit einem Klick übernommen werden können.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import subprocess
import time

import httpx

from . import expr
from .drivers.profile_driver import list_profiles
from .modbus import REG_COUNT, ModbusConnection, ModbusUnreachable, decode, decode_str

log = logging.getLogger(__name__)

SUNSPEC_UNITS = (1, 2, 3, 126, 71, 125, 200, 240)
# Weitere Fronius Smart Meter am RS485-Bus des Wechselrichters (Unterzähler): GEN24/Tauro/Verto ab 201,
# Symo/Primo mit Datamanager ab 241. Gesucht wird nur, wenn an der Adresse ein Fronius-Gerät antwortet.
FRONIUS_METER_UNITS = (*range(201, 210), *range(241, 250))
# Einbauort laut Solar API (Meter_Location_Current)
FRONIUS_LOCATION = {0: "Einspeisepunkt", 1: "Verbrauchszweig", 3: "Erzeuger (AC)"}
SUNSPEC_BASES = (40000, 0, 50000)
MODBUS_PORTS = (502, 1502)


_SUBNET_CACHE: tuple[float, list[str]] = (0.0, [])


def local_subnets() -> list[str]:
    """Netze aller eigenen Schnittstellen (zwischengespeichert, da der Status jede Sekunde abgefragt wird)."""
    global _SUBNET_CACHE
    now = time.monotonic()
    if _SUBNET_CACHE[1] and now - _SUBNET_CACHE[0] < 60:
        return list(_SUBNET_CACHE[1])
    nets = _detect_subnets()
    _SUBNET_CACHE = (now, nets)
    return list(nets)


def _detect_subnets() -> list[str]:
    """Netze aller eigenen Schnittstellen (je höchstens /24 um die eigene Adresse)."""
    nets: set[str] = set()
    try:                                       # alle Schnittstellen, auch weitere VLANs der VM
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True, timeout=3).stdout
        for m in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", out):
            ip, plen = m.group(1), int(m.group(2))
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            nets.add(str(ipaddress.ip_network(f"{ip}/{max(plen, 24)}", strict=False)))
    except (OSError, subprocess.SubprocessError):
        pass
    if not nets:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            s.close()
            if not ip.startswith("127."):
                nets.add(str(ipaddress.ip_network(f"{ip}/24", strict=False)))
        except OSError:
            pass
    return sorted(nets, key=lambda n: ipaddress.ip_network(n))


MAX_HOSTS = 1024


def _hosts_one(target: str) -> list[str]:
    target = target.strip()
    if "-" in target:              # 192.168.1.10-192.168.1.50 oder 192.168.1.10-50
        a, b = (x.strip() for x in target.split("-", 1))
        if "." not in b:
            b = a.rsplit(".", 1)[0] + "." + b
        lo, hi = int(ipaddress.ip_address(a)), int(ipaddress.ip_address(b))
        if hi < lo:
            raise ValueError(f"Bereich {target}: Ende liegt vor dem Anfang")
        if hi - lo + 1 > MAX_HOSTS:
            raise ValueError(f"Bereich zu groß (max. {MAX_HOSTS} Adressen)")
        return [str(ipaddress.ip_address(i)) for i in range(lo, hi + 1)]
    net = ipaddress.ip_network(target, strict=False)
    if net.num_addresses > MAX_HOSTS:
        raise ValueError(f"Bereich zu groß (max. {MAX_HOSTS} Adressen, z. B. /22)")
    return [str(h) for h in net.hosts()] or [str(net.network_address)]


def _hosts(target: str) -> list[str]:
    """Ein oder mehrere Bereiche, getrennt durch Komma, Semikolon oder Leerzeichen:
    CIDR (192.168.20.0/24), Bereich (192.168.20.10-50) oder einzelne Adresse."""
    parts = [p for p in re.split(r"[,; ]+", target.strip()) if p]
    if not parts:
        raise ValueError("Kein Netzbereich angegeben")
    hosts: list[str] = []
    for p in parts:
        try:
            hosts += _hosts_one(p)
        except ValueError as exc:
            raise ValueError(f"'{p}': {exc}") from None
    hosts = list(dict.fromkeys(hosts))
    if len(hosts) > MAX_HOSTS:
        raise ValueError(f"Zusammen zu viele Adressen ({len(hosts)}, max. {MAX_HOSTS})")
    return hosts


async def _port_open(host: str, port: int, timeout: float) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


class Discovery:
    def __init__(self, profile_dirs: list[str] | None = None, db=None):
        self.profile_dirs = profile_dirs
        self.db = db                    # optional: zuletzt durchsuchte Bereiche merken
        self.running = False
        self.progress = 0.0
        self.results: list[dict] = []
        self.started = 0.0
        self.target = ""
        self.error: str | None = None
        self._task: asyncio.Task | None = None

    def cancel(self) -> None:
        """Laufende Suche abbrechen (bisherige Treffer bleiben erhalten)."""
        if self._task and not self._task.done():
            self._task.cancel()
        self.running = False
        self.error = None

    def status(self) -> dict:
        if self.running and (self._task is None or self._task.done()):
            self.running = False        # hängengebliebener Zustand (Task nie gestartet oder beendet)
        return {"running": self.running, "progress": round(self.progress, 2), "results": self.results,
                "target": self.target, "started": self.started, "error": self.error,
                "subnets": local_subnets(), "recent": self.recent(), "networks": self.networks()}

    # ---------------------------------------------------------------- Netze
    @staticmethod
    def normalize_net(text: str) -> str:
        """Prüft einen Eintrag (Netz, Bereich, Adresse) und schreibt Netze einheitlich (10.10.10.1/24 → 10.10.10.0/24)."""
        t = text.strip()
        if not t:
            raise ValueError("Bitte ein Netz eingeben, z. B. 192.168.20.0/24")
        try:
            _hosts_one(t)
        except ValueError as exc:
            msg = str(exc) if "Bereich" in str(exc) else "erwartet z. B. 192.168.20.0/24, 192.168.20.10-50 oder 192.168.20.5"
            raise ValueError(f"Ungültiges Netz „{t}“: {msg}") from None
        if "/" in t:
            return str(ipaddress.ip_network(t, strict=False))
        return t.replace(" ", "")

    def _saved_networks(self) -> list[dict]:
        if self.db is None:
            return list(getattr(self, "_mem_networks", []))
        raw = self.db.get_meta("discovery_networks")
        if raw is None:                                 # Umstieg: früher eingegebene Bereiche übernehmen
            nets: list[dict] = []
            for t in self.recent():
                for part in re.split(r"[,; ]+", t):
                    try:
                        n = self.normalize_net(part)
                    except ValueError:
                        continue
                    if part and n not in [x["net"] for x in nets]:
                        nets.append({"net": n, "enabled": False})
            return nets
        try:
            return [x for x in json.loads(raw) if isinstance(x, dict) and x.get("net")]
        except ValueError:
            return []

    def networks(self) -> list[dict]:
        """Eigene Netze (immer vorhanden, Standard: aktiv) und selbst angelegte Netze."""
        saved = self._saved_networks()
        state = {x["net"]: bool(x.get("enabled", True)) for x in saved}
        own = local_subnets()
        out = [{"net": n, "enabled": state.get(n, True), "own": True} for n in own]
        out += [{"net": x["net"], "enabled": bool(x.get("enabled", True)), "own": False}
                for x in saved if x["net"] not in own]
        return out

    def set_networks(self, items: list[dict]) -> list[dict]:
        clean: list[dict] = []
        for it in items:
            n = self.normalize_net(str(it.get("net", "")))
            if n not in [x["net"] for x in clean]:
                clean.append({"net": n, "enabled": bool(it.get("enabled", True))})
        if self.db is None:
            self._mem_networks = clean
        else:
            self.db.set_meta("discovery_networks", json.dumps(clean))
        return self.networks()

    def recent(self) -> list[str]:
        if self.db is None:
            return []
        try:
            return json.loads(self.db.get_meta("discovery_recent") or "[]")
        except ValueError:
            return []

    def _remember(self, target: str) -> None:
        if self.db is None:
            return
        rec = [target] + [t for t in self.recent() if t != target]
        self.db.set_meta("discovery_recent", json.dumps(rec[:5]))

    def start(self, target: str | None = None, extra_ports: list[int] | None = None) -> None:
        if self.running:
            raise RuntimeError("Suche läuft bereits")
        if not (target or "").strip():                  # ohne Angabe: alle angehakten Netze
            target = ", ".join(n["net"] for n in self.networks() if n["enabled"])
            if not target:
                raise ValueError("Kein Netz ausgewählt – mindestens ein Netz anhaken")
        hosts = _hosts(target)
        loop = asyncio.get_running_loop()      # vor dem Umschalten auf "läuft" prüfen
        self.running, self.progress, self.results, self.error = True, 0.0, [], None
        self.started, self.target = time.time(), target.strip()
        try:
            self._task = loop.create_task(self._run(hosts, extra_ports or []))
        except Exception:
            self.running = False
            raise
        self._remember(self.target)

    async def _run(self, hosts: list[str], extra_ports: list[int]) -> None:
        try:
            ports = sorted({*MODBUS_PORTS, 80, *extra_ports})
            sem = asyncio.Semaphore(128)
            open_ports: dict[str, list[int]] = {}
            total = len(hosts) * len(ports)
            done = 0

            async def probe(h, p):
                nonlocal done
                async with sem:
                    if await _port_open(h, p, 0.6):
                        open_ports.setdefault(h, []).append(p)
                done += 1
                self.progress = 0.5 * done / total

            await asyncio.gather(*(probe(h, p) for h in hosts for p in ports))
            # Geräte im WLAN oder im Ruhezustand (z. B. Ohmpilot) antworten auf die erste Anfrage oft zu spät
            async def again(h):
                async with sem:
                    if await _port_open(h, 502, 2.5):
                        open_ports.setdefault(h, []).append(502)

            await asyncio.gather(*(again(h) for h in hosts if 502 not in open_ports.get(h, [])))
            hosts_open = sorted(open_ports, key=lambda h: ipaddress.ip_address(h))
            sem2 = asyncio.Semaphore(16)
            n = 0

            async def identify(h):
                nonlocal n
                async with sem2:
                    for p in sorted(open_ports[h]):
                        try:
                            if p == 80:
                                await self._http(h)
                            else:
                                await self._modbus(h, p)
                        except Exception as exc:
                            log.debug("Erkennung %s:%s: %s", h, p, exc)
                n += 1
                self.progress = 0.5 + 0.5 * n / max(1, len(hosts_open))

            await asyncio.gather(*(identify(h) for h in hosts_open))
            # Offene Modbus-Ports ohne Erkennung trotzdem melden (manuelle Auswahl)
            found = {(r["host"], r["port"]) for r in self.results}
            for h in hosts_open:
                for p in open_ports[h]:
                    if p != 80 and (h, p) not in found:
                        self._add(h, p, None, None, "Modbus-Gerät (unbekannt)", None, "Typ bitte manuell wählen")
        except asyncio.CancelledError:
            log.info("Suche abgebrochen")
        except Exception as exc:
            log.exception("Suche fehlgeschlagen")
            self.error = str(exc)
        finally:
            self.progress = 1.0
            self.running = False

    def _add(self, host, port, unit_id, driver, name, kind, detail="") -> None:
        same = [r for r in self.results if r["host"] == host and r["port"] == port and r["unit_id"] == unit_id]
        if any(r["driver"] == driver for r in same):
            return
        hint = "Solar API gefunden"
        if detail.startswith(hint) and same:
            return                                   # per Modbus schon genauer erkannt
        self.results = [r for r in self.results if not (r in same and r["detail"].startswith(hint))]
        self.results.append({"host": host, "port": port, "unit_id": unit_id, "driver": driver,
                             "name": name, "kind": kind, "detail": detail})

    # ------------------------------------------------------------------ Modbus
    async def _modbus(self, host: str, port: int, conn: ModbusConnection | None = None) -> None:
        """Bekannte Geräte an host:port erkennen. Mit übergebener Verbindung (Modbus-Scanner) werden die
        Profilkennungen unabhängig vom Port geprüft und die Verbindung bleibt offen."""
        own = conn is None
        conn = conn or ModbusConnection(host, port, timeout=1.5)
        try:
            # Zuerst Geräte mit eindeutiger Kennung, die Anfragen an fremde Unit-IDs nicht beantworten: Die SunSpec-Suche
            # liefe dort nur in Zeitüberschreitungen, und mit einer einzigen erlaubten Verbindung ginge das Gerät verloren
            for pid, prof in list_profiles(self.profile_dirs).items():
                for probe in prof.get("discovery") or []:
                    if not probe.get("first") or (own and int(probe.get("port", 502)) != port):
                        continue
                    for unit in probe.get("unit_ids", [1]):
                        if await self._profile_probe(conn, unit, probe, tries=3):
                            self._add(host, port, unit, pid, prof.get("name", pid), prof.get("kind"), prof.get("vendor", ""))
                            return
            fronius = False
            for unit in SUNSPEC_UNITS:
                hit = await self._sunspec(conn, unit)
                if hit:
                    fronius = fronius or hit.get("driver", "").startswith("fronius")
                    self._add(host, port, unit, hit.get("driver", "sunspec"), hit["name"], hit["kind"],
                              hit["detail"])
            if fronius:
                await self._fronius_meters(host, port, conn)
            if port == 502 or not own:
                if await self._shrdzm_probe(conn):
                    self._add(host, port, 1, "shrdzm_modbus", "SHRDZM Smartmeter-Modul (Modbus TCP)", "meter",
                              "SHRDZM")
                for pid, prof in list_profiles(self.profile_dirs).items():
                    for probe in prof.get("discovery") or []:
                        if own and int(probe.get("port", 502)) != port:
                            continue
                        for unit in probe.get("unit_ids", [1]):
                            if await self._profile_probe(conn, unit, probe):
                                self._add(host, port, unit, pid, prof.get("name", pid), prof.get("kind"),
                                          prof.get("vendor", ""))
        finally:
            if own:
                await conn.close()

    async def _fronius_meters(self, host: str, port: int, conn: ModbusConnection) -> None:
        """Unterzähler am RS485-Bus eines Fronius-Wechselrichters suchen (weitere Smart Meter, eigene Unit-IDs).

        Der Einbauort kommt, wenn erreichbar, aus der Solar API (Zuordnung über die Seriennummer)."""
        found = []
        for unit in FRONIUS_METER_UNITS:
            hit = await self._sunspec(conn, unit, bases=(40000,))
            if hit and hit["kind"] == "meter":
                found.append((unit, hit))
        if not found:
            return
        where = await fronius_meter_locations(host)
        for unit, hit in found:
            loc = where.get(hit.get("serial") or "")
            label = ("Unterzähler" if loc is None else "Unterzähler (Verbraucher)" if loc >= 256
                     else FRONIUS_LOCATION.get(loc, "Unterzähler"))
            sn = f", Seriennr. {hit['serial']}" if hit.get("serial") else ""
            self._add(host, port, unit, "fronius_smart_meter", f"{hit['name']} – {label}", "meter",
                      f"am RS485-Bus des Wechselrichters, Unit {unit}{sn}")

    async def _sunspec(self, conn: ModbusConnection, unit: int, bases=SUNSPEC_BASES) -> dict | None:
        for base in bases:
            try:
                regs = await conn.read(base, 2, unit)
            except Exception:
                continue
            if regs != [0x5375, 0x6E53]:
                continue
            # Common-Modell lesen: Hersteller und Modell, danach erstes Gerätemodell
            try:
                hdr = await conn.read(base + 2, 2, unit)
                common = await conn.read(base + 4, min(hdr[1], 65), unit)
                vendor = decode_str(common[0:16])
                model = decode_str(common[16:32])
                addr = base + 4 + hdr[1]
                kind = "inverter"
                for _ in range(12):
                    mid, ln = await conn.read(addr, 2, unit)
                    if mid == 0xFFFF:
                        break
                    if 200 <= mid < 220:
                        kind = "meter"
                        break
                    if mid in (124, 802):
                        kind = "hybrid"
                    addr += 2 + ln
                driver = "sunspec"
                vl, ml = vendor.lower(), model.lower().replace(" ", "")
                if "fronius" in vl:
                    driver = ("fronius_smart_meter" if kind == "meter" else
                              "fronius_gen24" if "gen24" in ml else
                              "fronius_verto_plus" if "verto" in ml else
                              "fronius_argeno" if "argeno" in ml else "fronius_symo")
                elif kind != "meter" and "kostal" in vl and "plenticore" in ml:
                    driver = "kostal_plenticore"
                elif kind != "meter" and "solaredge" in vl:
                    driver = "solaredge_sunspec"
                elif kind != "meter" and "enphase" in vl:
                    driver = "enphase_iq_gateway"
                elif kind != "meter" and "opendtu" in vl:
                    driver = "opendtu_sunspec"
                return {"name": f"{vendor} {model}".strip() or "SunSpec-Gerät", "kind": kind, "driver": driver,
                        "detail": f"SunSpec, Unit {unit}", "serial": decode_str(common[48:64]) if len(common) >= 64 else ""}
            except Exception:
                return {"name": "SunSpec-Gerät", "kind": "inverter", "detail": f"SunSpec, Unit {unit}"}
        return None

    @staticmethod
    async def _shrdzm_probe(conn: ModbusConnection) -> bool:
        """SHRDZM-Modul: Register 0 = 1 (gültig), Summe (5) = Bezug (1) − Einspeisung (3), Zählerstand > 0.

        Die Register haben keine Kennung; die Rechenbeziehung macht Zufallstreffer unwahrscheinlich.
        """
        try:
            regs = await conn.read(0, 11, 1)
        except Exception:
            return False
        if len(regs) < 11 or regs[0] != 1:
            return False
        p_imp, p_exp = decode(regs[1:3], "u32", "little"), decode(regs[3:5], "u32", "little")
        p_sum, e_imp = decode(regs[5:7], "i32", "little"), decode(regs[7:9], "u32", "little")
        if None in (p_imp, p_exp, p_sum, e_imp):
            return False
        return (abs(p_sum - (p_imp - p_exp)) <= 1 and min(p_imp, p_exp) == 0 and max(p_imp, p_exp) < 200_000
                and 0 < e_imp < 2_000_000_000)

    @staticmethod
    async def _profile_probe(conn: ModbusConnection, unit: int, probe: dict, tries: int = 1) -> bool:
        """tries: weitere Versuche, wenn das Gerät gar nicht antwortet (eine Fehlerantwort gilt sofort)."""
        rd = probe["read"]
        dtype = rd.get("type", "u16")
        count = int(rd.get("count", 1)) if dtype == "str" else REG_COUNT[dtype]
        for left in range(tries - 1, -1, -1):
            try:
                regs = await conn.read(int(rd["addr"]), count, unit, rd.get("fc", "holding"))
                break
            except ModbusUnreachable:
                if not left:
                    return False
                await asyncio.sleep(1.0)
            except Exception:
                return False
        value = decode_str(regs) if dtype == "str" else decode(regs, dtype, rd.get("word_order", "big"))
        if value is None:
            return False
        try:
            return bool(expr.evaluate(probe["match"], {"value": value}))
        except Exception:
            return False

    # ------------------------------------------------------------------ HTTP
    async def _http(self, host: str) -> None:
        async with httpx.AsyncClient(timeout=2.0) as http:
            try:
                r = await http.get(f"http://{host}/shelly")
                if r.status_code == 200 and "application/json" in r.headers.get("content-type", ""):
                    j = r.json()
                    model = j.get("model") or j.get("type") or "Shelly"
                    gen = j.get("gen", 1)
                    is_em = "EM" in str(model).upper() or "3EM" in str(j.get("app", ""))
                    drv = "shelly_em" if is_em else "shelly_switch"
                    self._add(host, 80, None, drv, f"Shelly {j.get('app') or model}", "meter" if is_em else "switch",
                              f"Gen {gen}, {j.get('name') or j.get('id') or ''}")
                    return
            except Exception:
                pass
            try:
                r = await http.get(f"http://{host}/")
                if r.status_code in (200, 401) and "shrdzm" in r.text[:20000].lower():
                    self._add(host, 80, None, "shrdzm_http", "SHRDZM Smartmeter-Modul (REST)", "meter",
                              "Benutzer und Passwort des Moduls eintragen")
                    return
            except Exception:
                pass
            try:
                r = await http.get(f"http://{host}/api/status", params={"filter": "fwv,sse,typ"})
                if r.status_code == 200 and "fwv" in r.text:
                    j = r.json()
                    self._add(host, 80, None, "goe_http", "go-eCharger", "wallbox",
                              f"Firmware {j.get('fwv')}, Seriennr. {j.get('sse', '')}")
                    return
            except Exception:
                pass
            try:
                r = await http.get(f"http://{host}/api/livedata/status")
                j = r.json() if r.status_code == 200 else {}
                if isinstance(j, dict) and "inverters" in j and "total" in j:
                    self._add(host, 80, None, "opendtu_http", "OpenDTU", "inverter",
                              f"{len(j.get('inverters') or [])} Wechselrichter angemeldet")
                    return
            except Exception:
                pass
            try:
                r = await http.get(f"http://{host}/solar_api/GetAPIVersion.cgi")
                if r.status_code == 200 and "APIVersion" in r.text:
                    r2 = await http.get(f"http://{host}/solar_api/v1/GetOhmPilotRealtimeData.cgi",
                                        params={"Scope": "System"})
                    if r2.status_code == 200 and (r2.json().get("Body", {}).get("Data") or {}):
                        self._add(host, 80, None, "fronius_ohmpilot_solarapi", "Fronius Ohmpilot (Solar API)",
                                  "heater", "nur Anzeige – Steuerung über Modbus-Profil")
                    self._add(host, 502, 1, "fronius_symo", "Fronius Wechselrichter", "inverter",
                              "Solar API gefunden – Modbus TCP (SunSpec) im Wechselrichter aktivieren")
            except Exception:
                pass


async def fronius_meter_locations(host: str) -> dict[str, int]:
    """Seriennummer → Einbauort aller Smart Meter laut Fronius Solar API (0 Einspeisepunkt, 1 Verbrauchszweig,
    3 Erzeuger, 256–511 Unterverbraucher). Leer, wenn die Solar API nicht erreichbar ist."""
    try:
        async with httpx.AsyncClient(timeout=2.0) as http:
            r = await http.get(f"http://{host}/solar_api/v1/GetMeterRealtimeData.cgi", params={"Scope": "System"})
            data = (r.json().get("Body") or {}).get("Data") or {} if r.status_code == 200 else {}
    except Exception:
        return {}
    return meter_locations(data)


def meter_locations(data) -> dict[str, int]:
    """Antwort von GetMeterRealtimeData (Body.Data) → {Seriennummer: Einbauort}."""
    out: dict[str, int] = {}
    for m in data.values() if isinstance(data, dict) else []:
        if not isinstance(m, dict):
            continue
        sn = str((m.get("Details") or {}).get("Serial") or "").strip()
        loc = next((v for k, v in m.items() if "location" in k.lower() and isinstance(v, (int, float))), None)
        if sn and loc is not None:
            out[sn] = int(loc)
    return out
