"""Generischer Modbus-Treiber, beschrieben durch eine YAML-Registerkarte.

Profilformat (siehe ems/profiles/*.yaml):

  name: Anzeigename
  vendor: Hersteller
  kind: inverter | hybrid | meter | wallbox | heater | switch | heatpump | ems (Fremd-EMS, nur Daten)
  verified: true|false
  source: Herkunft der Registerkarte (Herstellerdokumentation, ...)
  defaults: {unit_id: 1, port: 502, word_order: big|little, request_delay_ms: 0, write_fc: 16}
  params:                       # vom Benutzer einstellbare Werte (erscheinen im UI)
    coil: {label: "Relais-Coil", default: 0, type: int}
  points:                       # Rohregister
    <name>: {addr: 30775, type: i32|u16|...|f32|f64|str, count: 5 (str), fc: holding|input|coil|discrete, scale: 1,
             label: "Anzeigename", uom: "°C", optional: true,
             every_s: 60}       # nur alle 60 s lesen (selten geänderte Werte)   # unit = abweichende Modbus-Unit-ID
  values:                       # kanonische Werte: Punktname, Zahl oder Ausdruck
  controls:
    <pv_limit|battery_power|charge|power|switch>:
      write:   [{addr: .., type: u16, value: "<Ausdruck>", when: "<Bedingung>", fc: 16|6|coil}]
      release: [...]
      refresh_s: 0              # zyklisch neu schreiben (Watchdog mancher Geräte)
      min_write_s: 5            # optional: Mindestabstand zwischen zwei Befehlen laut Hersteller
      # In Ausdrücken steht zusätzlich "unixtime" (Sekunden seit 1970) zur Verfügung.
  phase_switch: true            # Wallbox kann 1-/3-phasig umschalten (oder Ausdruck mit gelesenen Werten)
  compat: [...]                 # Prüfpunkte der Kompatibilitätsprüfung, siehe ems/compat.py
  discovery:                    # Erkennung bei der automatischen Suche
    - {port: 502, unit_ids: [1], read: {addr: .., type: .., fc: ..}, match: "<Ausdruck mit value>"}

In Adressen und Ausdrücken stehen params als Variablen zur Verfügung.
Variablen in Steuerbefehlen: pv_limit: watts, pct, rated | battery_power: watts |
charge: enabled, amps, phases | power: watts | switch: on |
battery_mode: mode (1 Normal, 2 Entladen sperren, 3 Laden aus dem Netz, 5 Entladen) –
plus alle gelesenen Werte. Punkte und Schreibschritte können mit "unit" eine abweichende Unit-ID nutzen.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path

import yaml

from .. import expr
from ..modbus import REG_COUNT, ModbusConnection, ModbusUnreachable, decode, decode_str, encode
from .base import CANONICAL, Driver

log = logging.getLogger(__name__)

PROFILE_DIR = Path(__file__).resolve().parent.parent / "profiles"


def _reg_count(p: dict) -> int:
    if p["type"] == "str":
        return int(p.get("count", 1))
    if p["type"] == "bool":
        return 1
    return REG_COUNT[p["type"]]


def find_profile(name: str, extra_dirs: list[str] | None = None) -> Path:
    name = name.split("@", 1)[0]   # "<profil>@<n>": weitere Marke derselben Registerkarte
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):          # keine Pfade: der Name kommt aus den Einstellungen
        raise FileNotFoundError(f"Profil '{name[:80]}' nicht gefunden")
    for d in [*(extra_dirs or []), str(PROFILE_DIR)]:
        p = Path(d) / f"{name}.yaml"
        if p.exists():
            return p
    raise FileNotFoundError(f"Profil '{name}' nicht gefunden")


_cache: dict[str, dict] = {}


def load_profile(path: Path) -> dict:
    key = str(path)
    if key in _cache:
        return _cache[key]
    with open(path, encoding="utf-8") as f:
        prof = yaml.safe_load(f)
    # Ausdrücke vorab prüfen, damit Fehler beim Start auffallen
    for v in (prof.get("values") or {}).values():
        if isinstance(v, str):
            expr.validate(v)
    for ctl in (prof.get("controls") or {}).values():
        for step in [*(ctl.get("write") or []), *(ctl.get("release") or [])]:
            expr.validate(str(step["value"]))
            if "when" in step:
                expr.validate(str(step["when"]))
    if isinstance(prof.get("phase_switch"), str):
        expr.validate(prof["phase_switch"])
    for c in prof.get("compat") or []:
        for e in [*(c.get("vars") or {}).values(), *(case["when"] for case in c["cases"])]:
            expr.validate(str(e))
    _cache[key] = prof
    return prof


def list_profiles(extra_dirs: list[str] | None = None) -> dict[str, dict]:
    out = {}
    for d in [str(PROFILE_DIR), *(extra_dirs or [])]:
        for p in sorted(Path(d).glob("*.yaml")):
            data = load_profile(p)
            if data.get("hidden"):
                continue
            out[p.stem] = data
    return out


def _resolve_addr(addr, params: dict) -> int:
    if isinstance(addr, int):
        return addr
    v = expr.evaluate(str(addr), params)
    if v is None:
        raise ValueError(f"Adresse nicht berechenbar: {addr}")
    return int(v)


def _build_blocks(points: dict, max_gap: int = 8, max_len: int = 100
                  ) -> list[tuple[str, int, int, list[str], int | None]]:
    """Fasst benachbarte Register zu möglichst wenigen Leseanfragen zusammen (je Funktion und Unit-ID)."""
    blocks = []
    units = sorted({p.get("unit") for p in points.values()}, key=lambda u: -1 if u is None else u)
    for unit in units:
        for fc, opt in ((f, o) for f in ("holding", "input", "coil", "discrete") for o in (False, True)):
            # optionale Punkte (z. B. BMS-Daten, die nicht jedes Gerät liefert) in eigenen Blöcken
            items = sorted((p["addr"], n) for n, p in points.items()
                           if p.get("fc", "holding") == fc and p.get("unit") == unit
                           and bool(p.get("optional")) == opt)
            cur = None
            for addr, name in items:
                end = addr + _reg_count(points[name])
                if cur and addr - cur[2] <= max_gap and end - cur[1] <= max_len and not points[name].get("separate"):
                    cur[2] = max(cur[2], end)
                    cur[3].append(name)
                else:
                    if cur:
                        blocks.append(cur)
                    cur = [fc, addr, end, [name], unit]
            if cur:
                blocks.append(cur)
    return [(fc, start, end - start, names, unit) for fc, start, end, names, unit in blocks]


class ProfileDriver(Driver):
    def __init__(self, conn: ModbusConnection, unit_id: int, options: dict | None, profile: dict):
        super().__init__(options)
        self.conn = conn
        self.unit_id = unit_id
        self.profile = profile
        self.vendor = profile.get("vendor", "generic")
        self.model = profile.get("name", "")
        self.kind = profile.get("kind", "inverter")
        self.verified = bool(profile.get("verified", False))
        d = profile.get("defaults") or {}
        self.word_order = d.get("word_order", "big")
        self.write_fc = int(d.get("write_fc", 16))
        # Parameter: Profil-Standardwerte, überschrieben durch Geräteoptionen
        self.params: dict = {k: v.get("default") for k, v in (profile.get("params") or {}).items()}
        self.params.update({k: v for k, v in self.options.items() if k in self.params})
        self.consts: dict = {**(profile.get("constants") or {}), **(self.options.get("constants") or {})}
        self.points: dict = {}
        for name, p in (profile.get("points") or {}).items():
            self.points[name] = {**p, "addr": _resolve_addr(p["addr"], self.params)}
        # Anzeigename und Einheit je Rohpunkt (optional: label, unit), für Oberfläche und Sensoren
        # (uom = Maßeinheit; "unit" ist bei Punkten die Modbus-Unit-ID)
        self.point_meta: dict = {n: {"label": p.get("label"), "unit": p.get("uom")}
                                 for n, p in self.points.items() if p.get("label") or p.get("uom")}
        self.values: dict = profile.get("values") or {}
        self.controls: dict = profile.get("controls") or {}
        self.blocks = _build_blocks(self.points, max_len=int(d.get("max_block", 100)))
        self.capabilities = set(self.controls)
        # Ausdruck: hängt vom gelesenen Gerät ab und steht erst nach dem ersten Lesen fest
        ps = profile.get("phase_switch", False)
        self._phase_expr = ps if isinstance(ps, str) else None
        self.supports_phase_switch = False if self._phase_expr else bool(ps)
        self._slow_until: dict = {}
        self._optional_skip: dict = {}             # nicht lesbare Zusatzdaten: Block -> nächster Versuch
        self._block_ok: set = set()                # Blöcke, die dieses Gerät schon einmal geliefert hat
        self._block_split: dict = {}               # abgelehnte Blöcke: wie oft hintereinander einzeln gelesen
        self._single: set = set()                  # daraus entstandene Einzelabfragen (dürfen fehlen)
        self.battery_modes = tuple(int(m) for m in (self.controls.get("battery_mode") or {}).get("modes", (1, 2, 3)))

    def _env(self, extra: dict | None = None) -> dict:
        return {**self.consts, **self.params, **self.last, **(extra or {})}

    async def _read_block(self, fc: str, start: int, count: int, unit: int | None = None) -> list:
        unit = self.unit_id if unit is None else unit
        if fc in ("coil", "discrete"):
            return await self.conn.read_bits(start, count, unit, fc)
        return await self.conn.read(start, count, unit, fc)

    async def read(self) -> dict:
        raw: dict = {}
        now = time.monotonic()
        slow: dict = {}
        skip = self._optional_skip
        answered = False                           # hat das Gerät in diesem Durchgang überhaupt etwas geliefert?
        silent = False                             # ein Zusatzblock blieb unbeantwortet: übrige erst beim nächsten Mal
        error: Exception | None = None
        for fc, start, count, names, unit in list(self.blocks):
            key = (fc, start, unit)
            optional = all(self.points[n].get("optional") for n in names)
            every = min(float(self.points[n].get("every_s") or 0) for n in names)
            if every and self._slow_until.get(key, 0) > now:
                raw.update({n: self.last.get(n) for n in names})
                continue
            if (optional and silent) or skip.get(key, 0) > now:
                raw.update({n: self.last.get(n) if silent and key in self._block_ok else None for n in names})
                continue
            try:
                regs = await self._read_block(fc, start, count, unit)
            except Exception as exc:
                unreachable = isinstance(exc, ModbusUnreachable)
                if unreachable and key in self._block_ok:
                    raise                          # hat schon funktioniert: Gerät bzw. Verbindung ist ausgefallen
                error = exc
                if optional:
                    # Gerät liefert diese Zusatzdaten nicht: leer lassen, 10 min später erneut versuchen
                    log.debug("Optionale Register %s ab %s nicht lesbar: %s", fc, start, exc)
                    skip[key] = now + 600
                    silent = unreachable
                    raw.update({n: None for n in names})
                    continue
                if key in self._single and not unreachable:
                    if key not in self._block_ok:  # Register gibt es hier nicht: nicht jedes Mal erneut fragen
                        skip[key] = now + 600
                    raw[names[0]] = None
                    continue
                if len(names) == 1:
                    raise
                # Fallback: Einzelabfrage (manche Geräte lehnen Lücken im Block ab oder antworten dann nicht)
                got = 0
                for n in names:
                    p = self.points[n]
                    try:
                        r = await self._read_block(fc, p["addr"], _reg_count(p), unit)
                        raw[n] = self._decode_point(p, r, 0)
                        got += 1
                    except ModbusUnreachable:
                        raise                      # auch einzeln keine Antwort: nicht jeden Punkt abwarten
                    except Exception as exc:
                        log.debug("Punkt %s nicht lesbar: %s", n, exc)
                        error = exc
                        raw[n] = None
                if got:
                    answered = True
                    self._split_block(key)
                continue
            answered = True
            self._block_ok.add(key)
            self._block_split.pop(key, None)
            for n in names:
                raw[n] = self._decode_point(self.points[n], regs, self.points[n]["addr"] - start)
            if every:
                slow[key] = now + every
        if error is not None and not answered:
            raise error                            # nichts lesbar: nicht mit lauter leeren Werten „online“ melden
        env = {**self.consts, **self.params, **raw}
        out: dict = {}
        for key, src in self.values.items():
            if isinstance(src, (int, float)):
                val = src
            elif src in env:
                val = env[src]
            else:
                val = expr.evaluate(src, env)
            if isinstance(val, bool):
                val = int(val)
            out[key] = val if (val is None or isinstance(val, str)) else float(val)
            env[key] = out[key]
        if out.get("battery_capacity_kwh") is not None and "battery_capacity_wh" not in out:
            out["battery_capacity_wh"] = out["battery_capacity_kwh"] * 1000
        self.last = {**raw, **out}
        self._slow_until.update(slow)      # erst nach vollständigem Lesen, sonst fehlt der Wert in self.last
        if self._phase_expr:
            self.supports_phase_switch = bool(expr.evaluate(self._phase_expr, self._env()))
        return {k: out.get(k) for k in CANONICAL if k in out}

    def _split_block(self, key: tuple) -> None:
        """Lehnt das Gerät einen Block dreimal hintereinander ab, ihn künftig gleich einzeln lesen (spart die Anfrage)."""
        self._block_split[key] = self._block_split.get(key, 0) + 1
        if self._block_split[key] < 3:
            return
        del self._block_split[key]
        blocks: list = []
        for b in self.blocks:
            if (b[0], b[1], b[4]) == key:
                parts = [(b[0], self.points[n]["addr"], _reg_count(self.points[n]), [n], b[4]) for n in b[3]]
                blocks += parts
                self._single.update((x[0], x[1], x[4]) for x in parts)
            else:
                blocks.append(b)
        self.blocks = blocks

    def _decode_point(self, p: dict, regs: list, offset: int):
        if p.get("fc") in ("coil", "discrete"):
            return int(bool(regs[offset]))
        n = _reg_count(p)
        chunk = regs[offset:offset + n]
        if p["type"] == "str":
            return decode_str(chunk)
        val = decode(chunk, p["type"], p.get("word_order", self.word_order), nan_check=p.get("nan_check", True))
        if val is None:
            return None
        return val * p.get("scale", 1)

    async def _run_steps(self, steps: list[dict], env: dict) -> None:
        for step in steps:
            if "when" in step and not expr.evaluate(step["when"], env):
                continue
            value = expr.evaluate(step["value"], env)
            if value is None:
                raise ValueError(f"Schreibwert nicht berechenbar: {step['value']}")
            addr = _resolve_addr(step["addr"], env)
            fc = step.get("fc", self.write_fc)
            unit = int(step.get("unit", self.unit_id))
            if fc == "coil":
                await self.conn.write_coil(addr, bool(value), unit)
                continue
            dtype = step.get("type", "u16")
            regs = encode(value, dtype, step.get("word_order", self.word_order))
            await self.conn.write(addr, regs, unit, int(fc))

    async def control(self, name: str, params: dict | None) -> None:
        ctl = self.controls[name]
        extra = dict(params or {})
        if name == "pv_limit":
            rated = extra.get("rated") or self.last.get("rated_power") or 0
            extra["rated"] = rated
            if params is not None:
                pct = (extra["watts"] / rated * 100.0) if rated else 100.0
                extra["pct"] = max(0.0, min(100.0, pct))
        if name == "charge" and params is not None:
            extra.setdefault("phases", 0)
            extra["enabled"] = 1 if extra.get("enabled") else 0
        if name == "battery_mode" and params is not None:
            extra["mode"] = int(extra.get("mode", 1))
        if name == "switch" and params is not None:
            extra["on"] = 1 if extra.get("on") else 0
        extra["unixtime"] = int(time.time())
        steps = ctl.get("release") if params is None else ctl.get("write")
        await self._run_steps(steps or [], self._env(extra))

    def control_refresh_s(self, name: str) -> float:
        return float((self.controls.get(name) or {}).get("refresh_s", 0))

    def control_min_write_s(self, name: str) -> float | None:
        gap = (self.controls.get(name) or {}).get("min_write_s")
        return None if gap is None else float(gap)
