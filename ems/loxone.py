"""Loxone-Schnittstelle: Werte an den Miniserver, Befehle vom Miniserver, Vorlagen für Loxone Config.

Werte des EMS → Loxone
  - GET /api/loxone/values: alle gewählten Werte als JSON, für einen „Virtuellen HTTP Eingang“
  - UDP: dieselben Werte an einen „Virtuellen UDP Eingang“ (Änderungen laufend, alles einmal je Minute)
  - HTTP: einzelne Werte direkt auf virtuelle Eingänge des Miniservers schreiben
Loxone → EMS (nur wenn freigegeben)
  - GET /api/loxone/cmd/<befehl>/<wert>: Vorgaben, Betriebsarten, Handwerte der Logik („Virtueller Ausgang“)
Geräte im Miniserver (Zähler, Verbraucher …) bindet drivers/loxone.py an.

Anmeldung an der EMS-Seite mit einem API-Key, bei Loxone als Passwort in der Adresse (http://loxone:<key>@…).
Fehlt ein Wert (Gerät offline), wird er weggelassen: Loxone behält den letzten Stand, „online“ zeigt 0.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from html import escape
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

from .drivers.loxone import LoxoneError, Miniserver, number

if TYPE_CHECKING:
    from .app import EmsApp

log = logging.getLogger("ems.loxone")

META_KEY = "loxone"
DEFAULTS = {"enabled": False, "write": False, "expire": True, "values": None,
            "host": "", "port": 80, "https": False, "verify_tls": True, "user": "", "password": "",
            "udp_enabled": False, "udp_port": 7700, "udp_interval_s": 5,
            "links_enabled": False, "links_interval_s": 10, "links": []}
FULL_S = 60.0                       # vollständige Übertragung
UDP_MAX = 900                       # Bytes je Paket


def key_of(source: str) -> str:
    """Quelle → Schlüssel für Loxone: nur einfache Zeichen, eindeutig und unveränderlich."""
    k = source.replace(":", "_")
    clean = re.sub(r"[^A-Za-z0-9_.-]", "_", k)
    return clean if clean == k else f"{clean}_{hashlib.sha1(source.encode()).hexdigest()[:4]}"


def _options(table: dict) -> str:
    return ", ".join(f"{i} {name}" for i, name in enumerate(table.values()))


def _unit(unit: str) -> str:
    digits = {"W": 0, "kWh": 1, "%": 1, "°C": 1, "ct/kWh": 2}.get(unit, 2 if unit else 0)
    return f"<v.{digits}>" + (f" {unit}" if unit else "")


class LoxoneBridge:
    def __init__(self, app: EmsApp):
        self.app = app
        self.last_poll: dict | None = None
        self.last_cmd: dict | None = None
        self.udp = {"packets": 0, "last": None, "error": None}
        self.http = {"writes": 0, "last": None, "error": None}
        self._udp_sent: dict[str, float] = {}
        self._udp_full = self._udp_next = 0.0
        self._link_sent: dict[tuple, tuple[float, float]] = {}
        self._link_next = 0.0
        self._transport = None
        self._target: tuple | None = None

    # ------------------------------------------------------------------ Einstellungen
    def config(self) -> dict:
        try:
            raw = json.loads(self.app.db.get_meta(META_KEY) or "{}")
        except ValueError:
            raw = {}
        return {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}

    def view(self) -> dict:
        cfg = self.config()
        return {**{k: v for k, v in cfg.items() if k != "password"}, "password": "", "password_set": bool(cfg["password"])}

    def save(self, patch: dict) -> dict:
        old = self.config()
        new = {**old, **{k: v for k, v in patch.items() if k in DEFAULTS}}
        for k in ("enabled", "write", "expire", "https", "verify_tls", "udp_enabled", "links_enabled"):
            new[k] = bool(new[k])
        for k, lo, hi, name in (("port", 1, 65535, "Port"), ("udp_port", 1, 65535, "UDP-Port"),
                                ("udp_interval_s", 1, 3600, "UDP-Intervall"), ("links_interval_s", 2, 3600, "Intervall")):
            try:
                new[k] = int(new[k])
            except (TypeError, ValueError):
                raise ValueError(f"{name}: bitte eine Zahl angeben") from None
            if not lo <= new[k] <= hi:
                raise ValueError(f"{name}: erlaubt sind {lo} bis {hi}")
        new["host"], new["user"] = str(new["host"] or "").strip(), str(new["user"] or "").strip()
        if new["host"] and not re.fullmatch(r"[A-Za-z0-9._-]+", new["host"]):
            raise ValueError("Miniserver: nur IP-Adresse oder Name eintragen, ohne http:// und Port")
        # leeres Passwort = unverändert; an einen anderen Miniserver wird das alte nicht geschickt
        new["password"] = str(patch.get("password") or "") or (old["password"] if new["host"] == old["host"] else "")
        if new["values"] is not None:
            if not isinstance(new["values"], list):
                raise ValueError("Werte: Liste erwartet")
            new["values"] = [str(v) for v in new["values"]]
        links = []
        for x in new["links"] or []:
            src, item = str((x or {}).get("source") or ""), str((x or {}).get("item") or "").strip()
            if not src or not item:
                raise ValueError("Direkt schreiben: je Zeile Wert und virtuellen Eingang angeben")
            links.append({"source": src, "item": item})
        new["links"] = links
        if (new["udp_enabled"] or new["links_enabled"]) and not new["host"]:
            raise ValueError("Bitte zuerst die Adresse des Miniservers eintragen")
        self.app.db.set_meta(META_KEY, json.dumps(new))
        self._udp_sent, self._udp_full, self._udp_next = {}, 0.0, 0.0
        self._link_sent, self._link_next = {}, 0.0
        self.udp["error"] = self.http["error"] = None
        return self.view()

    def miniserver(self, cfg: dict | None = None) -> Miniserver:
        cfg = cfg or self.config()
        if not cfg["host"]:
            raise LoxoneError("Bitte zuerst die Adresse des Miniservers eintragen und speichern")
        port = None if cfg["https"] and cfg["port"] == 80 else cfg["port"]
        return Miniserver(cfg["host"], port, cfg["user"], cfg["password"], cfg["https"], cfg["verify_tls"])

    # ------------------------------------------------------------------ Werte
    def sources(self) -> list[dict]:
        from .mqtt import BATTERY_MODES, DEVICE_MODES, MODE_NUMBERS, PV_MODES
        out = [{"source": s["source"], "group": s["group"].replace(" (schreibbar)", ""), "label": s["label"], "unit": s["unit"]}
               for s in self.app.modbus_server.sources()]

        def add(src, group, label, unit=""):
            out.append({"source": src, "group": group, "label": label, "unit": unit})
        add("sys:alarms", "System", "Aktive Alarme")
        add("mode:pv_mode", "Betriebsarten", f"PV-Regelung ({_options(PV_MODES)})")
        add("mode:battery_mode", "Betriebsarten", f"Speicher ({_options(BATTERY_MODES)})")
        for k, v in MODE_NUMBERS.items():
            add(f"mode:{k}", "Betriebsarten", v[0], "W")
        for d in self.app.devices:
            if d.kind in DEVICE_MODES:
                add(f"dev:{d.series_id}:mode", d.name, f"{d.name} – Betriebsart ({_options(DEVICE_MODES[d.kind])})")
                add(f"dev:{d.series_id}:planned_w", d.name, f"{d.name} – geplante Leistung", "W")
        for k, label in (("import_ct", "Strompreis jetzt"), ("import_next_ct", "Strompreis nächste Stunde"),
                         ("import_min_ct", "Strompreis heute: günstigste Stunde"), ("import_max_ct", "Strompreis heute: teuerste Stunde"),
                         ("export_ct", "Einspeisevergütung jetzt")):
            add(f"price:{k}", "Preise", label, "ct/kWh")
        add("price:import_rank", "Preise", "Rang der aktuellen Stunde heute (1 = günstigste)")
        for k, label in (("today_kwh", "PV-Prognose heute"), ("remaining_kwh", "PV-Prognose Rest des Tages"),
                         ("tomorrow_kwh", "PV-Prognose morgen")):
            add(f"forecast:{k}", "PV-Prognose", label, "kWh")
        return [{**s, "key": key_of(s["source"])} for s in out]

    def snapshot(self) -> dict[str, float | None]:
        from .mqtt import BATTERY_MODES, DEVICE_MODES, MODE_NUMBERS, PV_MODES, _flex_cfg
        vals = dict(self.app.modbus_server.snapshot())
        vals["sys:alarms"] = sum(1 for r in self.app.alerts.rules if r.get("active"))
        m = self.app.ctrl.status()["modes"]
        for k, table in (("pv_mode", PV_MODES), ("battery_mode", BATTERY_MODES)):
            vals[f"mode:{k}"] = list(table).index(m[k]) if m.get(k) in table else None
        for k in MODE_NUMBERS:
            vals[f"mode:{k}"] = m.get(k)
        for d in self.app.devices:
            if d.kind in DEVICE_MODES:
                table, mode = list(DEVICE_MODES[d.kind]), getattr(_flex_cfg(d), "mode", None)
                vals[f"dev:{d.series_id}:mode"] = table.index(mode) if mode in table else None
                vals[f"dev:{d.series_id}:planned_w"] = (d.flex or {}).get("planned_w")
        vals.update(self._slow())
        return vals

    def _slow(self) -> dict:
        """Preise und Prognose: ändern sich selten, daher nur einmal je Minute berechnen."""
        hit = getattr(self, "_slow_cache", None)
        if hit and time.monotonic() - hit[0] < 60:
            return hit[1]
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        out: dict = {}
        try:
            price, now = self.app.prices.price, time.time()
            day = datetime.now(ZoneInfo(self.app.cfg.site.timezone or "Europe/Vienna")).replace(minute=0, second=0, microsecond=0)
            start, this = day.replace(hour=0).timestamp(), day.timestamp()
            end = (day.replace(hour=0) + timedelta(days=1)).timestamp()
            hours = [(price("grid_import", t), t) for t in range(int(start), int(end), 3600)]
            hours = [(p, t) for p, t in hours if p is not None]
            cur = price("grid_import", now)
            out = {"price:import_ct": cur, "price:import_next_ct": price("grid_import", this + 3600),
                   "price:export_ct": price("grid_export", now)}
            if hours and cur is not None:
                ref = price("grid_import", this)
                out.update({"price:import_min_ct": min(hours)[0], "price:import_max_ct": max(hours)[0],
                            "price:import_rank": 1 + sum(1 for p, _ in hours if ref is not None and p < ref - 1e-9)})
        except Exception as exc:                          # noqa: BLE001 – Werte fehlen dann einfach
            log.debug("Preise für Loxone: %s", exc)
        try:
            if self.app.cfg.forecast.enabled:
                st = self.app.forecast.status()
                out.update({f"forecast:{k}": st.get(k) for k in ("today_kwh", "remaining_kwh", "tomorrow_kwh")})
        except Exception as exc:                          # noqa: BLE001
            log.debug("Prognose für Loxone: %s", exc)
        self._slow_cache = (time.monotonic(), out)
        return out

    def selected(self, cfg: dict | None = None) -> list[dict]:
        want = (cfg or self.config())["values"]
        return [s for s in self.sources() if want is None or s["source"] in want]

    def values(self, cfg: dict | None = None) -> dict[str, float]:
        """Gewählte Werte: Schlüssel → Zahl (ohne nicht verfügbare)."""
        snap = self.snapshot()
        out = {}
        for s in self.selected(cfg):
            v = snap.get(s["source"])
            if isinstance(v, (int, float)) and math.isfinite(v):
                out[s["key"]] = round(float(v), 3)
        return out

    # ------------------------------------------------------------------ Befehle von Loxone
    def commands(self) -> list[dict]:
        from .mqtt import BATTERY_MODES, DEVICE_MODES, EXTERNAL_NUMBERS, MODE_NUMBERS, PV_MODES
        out = []

        def add(id_, group, label, lo, hi, unit="", kind="analog", table=None):
            out.append({"id": id_, "group": group, "label": f"{label} ({_options(table)})" if table else label, "unit": unit,
                        "kind": kind, "min": lo, "max": hi})
        for k, (name, lo, hi, _step, unit) in EXTERNAL_NUMBERS.items():
            add(f"ext_{k}", "Externe Vorgaben", name, lo, hi, unit)
        add("ext_clear", "Externe Vorgaben", "Alle externen Vorgaben löschen", 0, 1, kind="digital")
        add("mode_pv_mode", "Betriebsarten", "PV-Regelung", 0, len(PV_MODES) - 1, table=PV_MODES)
        add("mode_battery_mode", "Betriebsarten", "Speicher", 0, len(BATTERY_MODES) - 1, table=BATTERY_MODES)
        for k, (name, lo, hi, _step) in MODE_NUMBERS.items():
            add(f"mode_{k}", "Betriebsarten", name, lo, hi, "W")
        for d in self.app.devices:
            if d.kind in DEVICE_MODES:
                t = DEVICE_MODES[d.kind]
                add(f"dev_{key_of(d.series_id)}_mode", "Verbraucher", f"{d.name} – Betriebsart", 0, len(t) - 1, table=t)
        for b in self.app.logic.blocks:
            bid = key_of(b["id"])
            if b["type"] == "manual":
                add(f"logic_{bid}", "Logik", b["name"], -1e9, 1e9)
            elif b["type"] == "manualswitch":
                add(f"logic_{bid}", "Logik", b["name"], 0, 1, kind="digital")
        return out

    async def command(self, cmd: str, raw: str, peer: str = "") -> dict:
        from .mqtt import BATTERY_MODES, DEVICE_MODES, PV_MODES
        if not self.config()["write"]:
            raise PermissionError("Befehle von Loxone sind nicht freigegeben (API → Loxone)")
        c = next((x for x in self.commands() if x["id"] == cmd), None)
        if c is None:
            raise KeyError(cmd)
        try:
            v = float(str(raw).strip().replace(",", "."))
        except ValueError:
            raise ValueError(f"{c['label']}: „{raw}“ ist keine Zahl") from None
        if not math.isfinite(v) or not c["min"] <= v <= c["max"]:
            raise ValueError(f"{c['label']}: erlaubt sind {number(c['min'])} bis {number(c['max'])}")

        def pick(table: dict) -> str:
            if v != int(v):
                raise ValueError(f"{c['label']}: ganze Zahl erwartet")
            return list(table)[int(v)]
        ctrl = self.app.ctrl
        if cmd == "ext_clear":
            if v:
                ctrl.external.clear()
        elif cmd.startswith("ext_"):
            ctrl.external.set(cmd[4:], v, "loxone")
            if not self.config()["expire"]:
                ctrl.external.pin(cmd[4:])
        elif cmd.startswith("mode_"):
            name = cmd[5:]
            val = pick(PV_MODES) if name == "pv_mode" else pick(BATTERY_MODES) if name == "battery_mode" else v
            if ctrl.status()["modes"].get(name) != val:              # Wiederholungen nicht jedes Mal speichern
                ctrl.update_modes(**{name: val})
                self.app.persist_modes()
        elif cmd.startswith("dev_"):
            d = next(d for d in self.app.devices if cmd == f"dev_{key_of(d.series_id)}_mode")
            mode = pick(DEVICE_MODES[d.kind])
            if self.snapshot().get(f"dev:{d.series_id}:mode") != v:
                await self.app.set_device_mode(d.id, mode)
        else:
            b = next(b for b in self.app.logic.blocks if cmd == f"logic_{key_of(b['id'])}")
            name, val = ("value", v) if b["type"] == "manual" else ("on", v > 0)
            if b["params"].get(name) != val:
                async with ctrl.lock:
                    self.app.logic.set_param(b["id"], name, val)
        self.last_cmd = {"ts": time.time(), "peer": peer, "label": c["label"], "value": v, "unit": c["unit"]}
        return {"ok": True, "command": cmd, "value": v}

    # ------------------------------------------------------------------ Vorlagen für Loxone Config
    def template(self, kind: str, base: str, key: str = "") -> tuple[str, str]:
        """(XML, Dateiname) für den Import in Loxone Config."""
        u = urlsplit(base.strip())
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.path.strip("/") or u.query:
            raise ValueError("Adresse des EMS: bitte in der Form http://<IP-Adresse>:<Port> angeben")
        addr = f"{u.scheme}://loxone:{quote(key.strip(), safe='') or 'API-KEY'}@{u.netloc}"
        cfg = self.config()

        def attr(**kw) -> str:
            return " ".join(f'{k}="{escape(str(v))}"' for k, v in kw.items())

        def value_cmds(tag: str) -> list[str]:
            extra = {"Address": ""} if tag == "VirtualInUdpCmd" else {}
            return ["\t<" + tag + " " + attr(
                Title=s["label"], Comment=s["source"], **extra, Check=f'"{s["key"]}":\\v', Signed="true", Analog="true",
                SourceValLow=0, DestValLow=0, SourceValHigh=100, DestValHigh=100, DefVal=0, MinVal=-2147483647,
                MaxVal=2147483647, Unit=_unit(s["unit"]), HintText="") + "/>" for s in self.selected(cfg)]
        out = ['<?xml version="1.0" encoding="utf-8"?>']
        if kind == "vi":
            out += ["<VirtualInHttp " + attr(HintText="", Title="EMS Werte", Comment="Werte des EMS",
                                             Address=f"{addr}/api/loxone/values", PollingTime=10) + ">",
                    *value_cmds("VirtualInHttpCmd"), "</VirtualInHttp>"]
        elif kind == "viu":
            out += ["<VirtualInUdp " + attr(HintText="", Title="EMS Werte (UDP)", Comment="Werte des EMS per UDP",
                                            Address="", Port=cfg["udp_port"]) + ">",
                    *value_cmds("VirtualInUdpCmd"), "</VirtualInUdp>"]
        elif kind == "vo":
            rows = []
            for c in self.commands():
                path, dig = f"/api/loxone/cmd/{c['id']}/", c["kind"] == "digital"
                rows.append("\t<VirtualOutCmd " + attr(
                    Title=c["label"], Comment=c["group"], CmdOnMethod="GET", CmdOffMethod="GET",
                    CmdOn=path + ("1" if dig else "<v>"), CmdOnHTTP="", CmdOnPost="",
                    CmdOff=path + "0" if dig and c["id"] != "ext_clear" else "", CmdOffHTTP="", CmdOffPost="", CmdAnswer="",
                    Analog="false" if dig else "true", Repeat=0, RepeatRate=0, HintText="") + "/>")
            out += ["<VirtualOut " + attr(HintText="", Title="EMS Befehle", Comment="Vorgaben und Betriebsarten", Address=addr,
                                          CmdInit="", CloseAfterSend="true", CmdSep=";") + ">", *rows, "</VirtualOut>"]
        else:
            raise ValueError("Unbekannte Vorlage")
        name = {"vi": "VI_EMS_Werte.xml", "viu": "VIU_EMS_Werte.xml", "vo": "VO_EMS_Befehle.xml"}[kind]
        return "\ufeff" + "\r\n".join(out) + "\r\n", name

    # ------------------------------------------------------------------ Senden an den Miniserver
    async def run(self) -> None:
        while True:
            try:
                cfg = self.config()
                now = time.monotonic()
                if cfg["udp_enabled"] and now >= self._udp_next:
                    self._udp_next = now + cfg["udp_interval_s"]
                    await self.send_udp(cfg)
                if cfg["links_enabled"] and cfg["links"] and now >= self._link_next:
                    self._link_next = now + cfg["links_interval_s"]
                    await self.send_links(cfg)
            except asyncio.CancelledError:
                self._close_udp()
                raise
            except Exception:                             # noqa: BLE001
                log.exception("Loxone: Senden fehlgeschlagen")
            await asyncio.sleep(1.0)

    def _close_udp(self) -> None:
        if self._transport:
            self._transport.close()
        self._transport = self._target = None

    @staticmethod
    def packets(vals: dict[str, float]) -> list[bytes]:
        out, cur = [], b""
        for k, v in vals.items():
            part = f'"{k}":{number(v)}\n'.encode()
            if cur and len(cur) + len(part) > UDP_MAX:
                out.append(cur)
                cur = b""
            cur += part
        return [*out, cur] if cur else out

    async def send_udp(self, cfg: dict) -> int:
        vals, now = self.values(cfg), time.monotonic()
        if not self._udp_full or now - self._udp_full >= FULL_S:
            self._udp_full, send = now, vals
        else:
            send = {k: v for k, v in vals.items() if self._udp_sent.get(k) != v}
        try:
            target = (cfg["host"], cfg["udp_port"])
            if self._transport is None or self._transport.is_closing() or self._target != target:
                self._close_udp()
                self._transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                    asyncio.DatagramProtocol, remote_addr=target)
                self._target = target
            pk = self.packets(send)
            for p in pk:
                self._transport.sendto(p)
        except OSError as exc:
            self._udp_full = 0.0
            self.udp["error"] = f"UDP an {cfg['host']}: {exc.strerror or exc}"
            return 0
        self._udp_sent = vals
        self.udp.update(packets=self.udp["packets"] + len(pk), last=time.time(), error=None)
        return len(pk)

    async def send_links(self, cfg: dict) -> int:
        snap, now, n, errors = self.snapshot(), time.monotonic(), 0, []
        ms = self.miniserver(cfg)
        try:
            for x in cfg["links"]:
                v, k = snap.get(x["source"]), (x["source"], x["item"])
                if not isinstance(v, (int, float)) or not math.isfinite(v):
                    continue
                old = self._link_sent.get(k)
                if old and old[0] == v and now - old[1] < FULL_S * 5:
                    continue
                try:
                    await ms.write(x["item"], float(v))
                except LoxoneError as exc:
                    errors.append(f"{x['item']}: {exc}")
                    if "nicht erreichbar" in str(exc) or "Anmeldung" in str(exc):
                        break
                    continue
                self._link_sent[k] = (v, now)
                n += 1
        finally:
            await ms.close()
        self.http["error"] = errors[0] if errors else None
        if n:
            self.http.update(writes=self.http["writes"] + n, last=time.time())
        return n

    def status(self) -> dict:
        cfg = self.config()
        return {"enabled": cfg["enabled"], "active": cfg["enabled"] or cfg["write"] or cfg["udp_enabled"] or cfg["links_enabled"],
                "last_poll": self.last_poll, "last_cmd": self.last_cmd, "udp": dict(self.udp), "http": dict(self.http)}
