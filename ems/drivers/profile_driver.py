"""Generischer Treiber, der durch eine YAML-Registerkarte beschrieben wird.

Profilformat (siehe ems/profiles/*.yaml):

  name: Anzeigename
  vendor: Hersteller
  kind: inverter | hybrid | meter
  verified: true|false
  defaults: {unit_id: 1, word_order: big|little, request_delay_ms: 0, write_fc: 16}
  points:                       # Rohregister
    <name>: {addr: 30775, type: i32, fc: holding|input, scale: 1}
  values:                       # Abbildung auf kanonische Werte: Punktname, Zahl oder Ausdruck
    ac_power: ac_power_raw
    grid_power: "-meter_power"
  controls:
    pv_limit:
      write:   [{addr: .., type: u16, value: "<Ausdruck>"}]   # Variablen: watts, pct, rated + alle Werte
      release: [{addr: .., type: u16, value: 0}]
      refresh_s: 0              # zyklisch neu schreiben (Watchdog mancher Geräte)
    battery_power: {...}
"""
from __future__ import annotations

import logging
from pathlib import Path

import yaml

from .. import expr
from ..modbus import REG_COUNT, decode, encode
from .base import CANONICAL, Driver

log = logging.getLogger(__name__)

PROFILE_DIR = Path(__file__).resolve().parent.parent / "profiles"


def find_profile(name: str, extra_dirs: list[str] | None = None) -> Path:
    for d in [*(extra_dirs or []), str(PROFILE_DIR)]:
        p = Path(d) / f"{name}.yaml"
        if p.exists():
            return p
    raise FileNotFoundError(f"Profil '{name}' nicht gefunden (gesucht in {extra_dirs or []} und {PROFILE_DIR})")


def list_profiles(extra_dirs: list[str] | None = None) -> dict[str, dict]:
    out = {}
    for d in [str(PROFILE_DIR), *(extra_dirs or [])]:
        for p in sorted(Path(d).glob("*.yaml")):
            with open(p, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            out[p.stem] = {"name": data.get("name", p.stem), "vendor": data.get("vendor"),
                           "kind": data.get("kind"), "verified": data.get("verified", False)}
    return out


def load_profile(path: Path) -> dict:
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
    return prof


def _build_blocks(points: dict, max_gap: int = 8, max_len: int = 100) -> list[tuple[str, int, int, list[str]]]:
    """Fasst benachbarte Register zu möglichst wenigen Leseanfragen zusammen."""
    blocks = []
    for fc in ("holding", "input"):
        items = sorted(((p["addr"], n) for n, p in points.items() if p.get("fc", "holding") == fc))
        cur = None
        for addr, name in items:
            end = addr + REG_COUNT[points[name]["type"]]
            if cur and addr - cur[2] <= max_gap and end - cur[1] <= max_len and not points[name].get("separate"):
                cur[2] = max(cur[2], end)
                cur[3].append(name)
            else:
                if cur:
                    blocks.append(cur)
                cur = [fc, addr, end, [name]]
        if cur:
            blocks.append(cur)
    return [(fc, start, end - start, names) for fc, start, end, names in blocks]


class ProfileDriver(Driver):
    def __init__(self, conn, unit_id, options, profile: dict):
        super().__init__(conn, unit_id, options)
        self.profile = profile
        self.vendor = profile.get("vendor", "generic")
        self.model = profile.get("name", "")
        self.kind = profile.get("kind", "inverter")
        self.verified = bool(profile.get("verified", False))
        d = profile.get("defaults") or {}
        self.word_order = d.get("word_order", "big")
        self.write_fc = int(d.get("write_fc", 16))
        self.points: dict = profile.get("points") or {}
        self.values: dict = profile.get("values") or {}
        self.controls: dict = profile.get("controls") or {}
        # optional: Profil-Konstanten aus options überschreiben (z. B. rated_power)
        self.consts: dict = {**(profile.get("constants") or {}), **(self.options.get("constants") or {})}
        self.blocks = _build_blocks(self.points, max_len=int(d.get("max_block", 100)))
        if "pv_limit" in self.controls:
            self.capabilities.add("pv_limit")
        if "battery_power" in self.controls:
            self.capabilities.add("battery_power")

    async def read(self) -> dict:
        raw: dict[str, float | None] = {}
        for fc, start, count, names in self.blocks:
            try:
                regs = await self.conn.read(start, count, self.unit_id, fc)
            except Exception:
                if len(names) == 1:
                    raise
                # Fallback: Einzelabfrage (manche Geräte lehnen Lücken im Block ab)
                for n in names:
                    p = self.points[n]
                    try:
                        r = await self.conn.read(p["addr"], REG_COUNT[p["type"]], self.unit_id, fc)
                        raw[n] = self._decode_point(p, r, 0)
                    except Exception as exc:
                        log.debug("Punkt %s nicht lesbar: %s", n, exc)
                        raw[n] = None
                continue
            for n in names:
                raw[n] = self._decode_point(self.points[n], regs, self.points[n]["addr"] - start)
        env = {**self.consts, **raw}
        out: dict[str, float | None] = {}
        for key, src in self.values.items():
            val = src if isinstance(src, (int, float)) else (
                env.get(src) if src in env else expr.evaluate(src, env))
            out[key] = None if val is None else float(val)
            env[key] = out[key]
        self.last = {**raw, **out}
        return {k: out.get(k) for k in CANONICAL if k in out}

    def _decode_point(self, p: dict, regs: list[int], offset: int):
        val = decode(regs[offset:offset + REG_COUNT[p["type"]]], p["type"],
                     p.get("word_order", self.word_order), nan_check=p.get("nan_check", True))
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
            dtype = step.get("type", "u16")
            regs = encode(value, dtype, step.get("word_order", self.word_order))
            await self.conn.write(int(step["addr"]), regs, self.unit_id, int(step.get("fc", self.write_fc)))

    async def set_pv_limit(self, watts, rated):
        ctl = self.controls["pv_limit"]
        rated = rated or self.last.get("rated_power") or 0
        if watts is None:
            await self._run_steps(ctl.get("release") or [], {**self.consts, **self.last, "rated": rated})
            return
        pct = (watts / rated * 100.0) if rated else 100.0
        env = {**self.consts, **self.last, "watts": watts, "pct": max(0.0, min(100.0, pct)), "rated": rated}
        await self._run_steps(ctl.get("write") or [], env)

    async def set_battery_power(self, watts):
        ctl = self.controls["battery_power"]
        if watts is None:
            await self._run_steps(ctl.get("release") or [], {**self.consts, **self.last})
            return
        env = {**self.consts, **self.last, "watts": watts}
        await self._run_steps(ctl.get("write") or [], env)

    def control_refresh_s(self, name: str) -> float:
        return float((self.controls.get(name) or {}).get("refresh_s", 0))
