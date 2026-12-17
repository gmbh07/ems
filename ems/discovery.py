"""Automatische Gerätesuche im lokalen Netz.

1. Alle Adressen des Subnetzes auf offene Ports prüfen (502, 1502, 80)
2. Modbus: SunSpec-Kennung "SunS" auf üblichen Unit-IDs, danach die discovery-Proben der Profile
3. HTTP: Shelly (/shelly), go-e (/api/status), Fronius Solar API (Ohmpilot)
Ergebnis: Vorschläge, die in der Oberfläche mit einem Klick übernommen werden können.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time

import httpx

from . import expr
from .drivers.profile_driver import list_profiles
from .modbus import REG_COUNT, ModbusConnection, decode, decode_str

log = logging.getLogger(__name__)

SUNSPEC_UNITS = (1, 2, 3, 126, 71, 200, 240)
SUNSPEC_BASES = (40000, 0, 50000)
MODBUS_PORTS = (502, 1502)


def local_subnets() -> list[str]:
    """Eigenes /24-Netz ermitteln (ohne Verbindung nach außen aufzubauen)."""
    nets = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127."):
            nets.add(str(ipaddress.ip_network(f"{ip}/24", strict=False)))
    except OSError:
        pass
    return sorted(nets)


def _hosts(target: str) -> list[str]:
    target = target.strip()
    if "-" in target:              # 192.168.1.10-192.168.1.50
        a, b = (ipaddress.ip_address(x.strip()) for x in target.split("-", 1))
        return [str(ipaddress.ip_address(i)) for i in range(int(a), int(b) + 1)][:1024]
    net = ipaddress.ip_network(target, strict=False)
    if net.num_addresses > 1024:
        raise ValueError("Bereich zu groß (max. 1024 Adressen)")
    return [str(h) for h in net.hosts()] or [str(net.network_address)]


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
    def __init__(self, profile_dirs: list[str] | None = None):
        self.profile_dirs = profile_dirs
        self.running = False
        self.progress = 0.0
        self.results: list[dict] = []
        self.started = 0.0
        self.target = ""
        self.error: str | None = None
        self._task: asyncio.Task | None = None

    def status(self) -> dict:
        return {"running": self.running, "progress": round(self.progress, 2), "results": self.results,
                "target": self.target, "started": self.started, "error": self.error,
                "subnets": local_subnets()}

    def start(self, target: str, extra_ports: list[int] | None = None) -> None:
        if self.running:
            raise RuntimeError("Suche läuft bereits")
        hosts = _hosts(target)
        self.running, self.progress, self.results, self.error = True, 0.0, [], None
        self.started, self.target = time.time(), target
        self._task = asyncio.create_task(self._run(hosts, extra_ports or []))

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
    async def _modbus(self, host: str, port: int) -> None:
        conn = ModbusConnection(host, port, timeout=1.5)
        try:
            for unit in SUNSPEC_UNITS:
                hit = await self._sunspec(conn, unit)
                if hit:
                    self._add(host, port, unit, hit.get("driver", "sunspec"), hit["name"], hit["kind"],
                              hit["detail"])
            if port == 502:
                for pid, prof in list_profiles(self.profile_dirs).items():
                    for probe in prof.get("discovery") or []:
                        if int(probe.get("port", 502)) != port:
                            continue
                        for unit in probe.get("unit_ids", [1]):
                            if await self._profile_probe(conn, unit, probe):
                                self._add(host, port, unit, pid, prof.get("name", pid), prof.get("kind"),
                                          prof.get("vendor", ""))
        finally:
            await conn.close()

    async def _sunspec(self, conn: ModbusConnection, unit: int) -> dict | None:
        for base in SUNSPEC_BASES:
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
                if "fronius" in vendor.lower():
                    driver = ("fronius_smart_meter" if kind == "meter" else
                              "fronius_gen24" if "gen24" in model.lower().replace(" ", "") else "fronius_symo")
                return {"name": f"{vendor} {model}".strip() or "SunSpec-Gerät", "kind": kind, "driver": driver,
                        "detail": f"SunSpec, Unit {unit}"}
            except Exception:
                return {"name": "SunSpec-Gerät", "kind": "inverter", "detail": f"SunSpec, Unit {unit}"}
        return None

    @staticmethod
    async def _profile_probe(conn: ModbusConnection, unit: int, probe: dict) -> bool:
        rd = probe["read"]
        dtype = rd.get("type", "u16")
        count = int(rd.get("count", 1)) if dtype == "str" else REG_COUNT[dtype]
        try:
            regs = await conn.read(int(rd["addr"]), count, unit, rd.get("fc", "holding"))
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
                r = await http.get(f"http://{host}/api/status", params={"filter": "fwv,sse,typ"})
                if r.status_code == 200 and "fwv" in r.text:
                    j = r.json()
                    self._add(host, 80, None, "goe_http", "go-eCharger", "wallbox",
                              f"Firmware {j.get('fwv')}, Seriennr. {j.get('sse', '')}")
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
