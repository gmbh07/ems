"""Wandelt evcc-Gerätevorlagen (Wechselrichter, Hybride, Speicher) in EMS-Registerkarten um.

Ablauf (siehe tools/evcc/README.md):
  1. evcc-Quellcode holen und tools/evcc/dump/main.go darin bauen; das Programm rendert jede
     Meter-Vorlage für die Verwendungen grid/pv/battery mit evcc selbst und gibt JSON aus.
  2. python3 -I tools/evcc/convert.py rendered.json <evcc-Quellverzeichnis> ems/profiles

Übernommen werden alle Werte, die sich auf Modbus-Register und einfache Rechnungen (calc/const)
zurückführen lassen. Steuerungen: evcc "batterymode" (Normal/Halten/Laden/Entladen) wird zur
Steuerung battery_mode, "curtail" (Einspeisung in % der Nennleistung) zu pv_limit.
Teile mit Skripten (go/js), HTTP, Cloud oder herstellereigenen Protokollen werden ausgelassen.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

# Vorlagen, die der eingebaute SunSpec-Treiber bereits abdeckt, und reine Zähler
SKIP_TEMPLATES = {"demo-battery", "demo-meter"}
SENTINEL_MIN, SENTINEL_MAX = 987000, 988000

TYPES = {"int16": "i16", "uint16": "u16", "int32": "i32", "uint32": "u32", "float32": "f32",
         "int64": "i64", "uint64": "u64", "float64": "f64", "bool16": "u16", "bool8": "u16"}

VALUE_MAP = {  # evcc-Schlüssel je Verwendung -> (EMS-Wert, Faktor)
    "grid": {"power": ("grid_power", 1), "energy": ("energy_import_wh", 1000),
             "returnenergy": ("energy_export_wh", 1000)},
    "pv": {"power": ("pv_power", 1), "energy": ("energy_total_wh", 1000), "maxacpower": ("rated_power", 1)},
    "battery": {"power": ("battery_power", -1), "soc": ("battery_soc", 1),
                "maxchargepower": ("max_charge_w", 1), "maxdischargepower": ("max_discharge_w", 1),
                "energy": ("battery_discharge_wh", 1000), "returnenergy": ("battery_charge_wh", 1000),
                "capacity": ("battery_capacity_kwh", 1)},
}
PHASE_MAP = {"currents": "current_l{}", "voltages": "voltage_l{}", "powers": "power_l{}"}


class Unsupported(Exception):
    pass


PARAM_NAMES = {"maxacpower": "max_ac_power_w", "maxchargepower": "max_charge_power_w",
               "maxdischargepower": "max_discharge_power_w", "capacity": "capacity_kwh"}
_SENT: dict[int, str] = {}      # Platzhalterwert -> Parametername (je Vorlage gesetzt)
_USED: set[str] = set()


def _fmt(v) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, (int, float)):
        for k in (1, 10, 100, 1000, 0.1, 0.01, 0.001):
            x = abs(v) * k
            if SENTINEL_MIN <= round(x) < SENTINEL_MAX and abs(x - round(x)) < 1e-6:
                name = _SENT.get(round(x))
                if name is None:
                    raise Unsupported("Parameterwert ohne Gerätebezug")
                _USED.add(name)
                e = name if k == 1 else (f"({name} / {k})" if k > 1 else f"({name} * {round(1 / k)})")
                return f"(-{e})" if v < 0 else e
        return repr(v)
    try:
        return _fmt(float(v))
    except (TypeError, ValueError):
        raise Unsupported(f"Konstante {v!r}") from None


def _dtype(reg: dict) -> tuple[str, str, bool]:
    raw = str(reg.get("decode") or reg.get("encoding") or "uint16").lower()
    nan = "nan" in raw
    base = raw.replace("nan", "")
    little = base.endswith("s") and base[:-1] in TYPES
    base = base[:-1] if little else base
    if base not in TYPES:
        raise Unsupported(f"Datentyp {raw}")
    return TYPES[base], ("little" if little else "big"), nan


def _port(uri: str | None) -> int | None:
    if uri and ":" in str(uri):
        try:
            return int(str(uri).rsplit(":", 1)[1])
        except ValueError:
            return None
    return None


class Builder:
    def __init__(self):
        self.points: dict[str, dict] = {}
        self.units: dict[int, int] = {}
        self.ports: dict[int, int] = {}
        self.unit = None

    def note_conn(self, cfg: dict):
        if cfg.get("rtu"):
            raise Unsupported("Modbus RTU über TCP")
        uid = int(cfg.get("id") or 1)
        self.units[uid] = self.units.get(uid, 0) + 1
        p = _port(cfg.get("uri"))
        if p:
            self.ports[p] = self.ports.get(p, 0) + 1
        return uid

    # ---------------------------------------------------------------- Lesen
    def point(self, cfg: dict) -> str:
        uid = self.note_conn(cfg)
        reg = cfg.get("register") or {}
        if cfg.get("model") or cfg.get("value"):
            raise Unsupported("SunSpec-Wert")
        rtype = str(reg.get("type", "holding")).lower()
        fc = {"holding": "holding", "input": "input", "coil": "coil", "discrete": "discrete"}.get(rtype)
        if fc is None:
            raise Unsupported(f"Registertyp {rtype}")
        addr = int(reg["address"])
        if fc in ("coil", "discrete"):
            dtype, order, nan = "u16", "big", False
        else:
            dtype, order, nan = _dtype(reg)
        name = f"{fc[0]}{addr}_{dtype}" + ("s" if order == "little" else "") + ("n" if nan else "")
        name += f"_u{uid}"
        p = {"addr": addr, "type": dtype}
        if fc != "holding":
            p["fc"] = fc
        if order == "little":
            p["word_order"] = "little"
        p["nan_check"] = nan
        p["unit"] = uid
        self.points[name] = p
        return name

    def read(self, cfg) -> str:
        if not isinstance(cfg, dict):
            return _fmt(cfg)
        src = cfg.get("source")
        if src == "modbus":
            e = self.point(cfg)
        elif src == "const":
            e = _fmt(cfg.get("value"))
        elif src == "calc":
            e = self._calc(cfg)
        else:
            raise Unsupported(f"Quelle {src}")
        scale = cfg.get("scale")
        if scale not in (None, 1, 1.0):
            e = f"({e}) * {_fmt(scale)}"
        return e

    def _calc(self, cfg: dict) -> str:
        for op, sep in (("add", " + "), ("mul", " * "), ("div", " / ")):
            if cfg.get(op):
                return "(" + sep.join(self.read(c) for c in cfg[op]) + ")"
        for op in ("min", "max"):
            if cfg.get(op):
                return f"{op}(" + ", ".join(self.read(c) for c in cfg[op]) + ")"
        if cfg.get("abs"):
            return f"abs({self.read(cfg['abs'])})"
        if cfg.get("sign"):
            v = self.read(cfg["sign"])
            return f"(1 if {v} >= 0 else -1)"
        raise Unsupported("calc")

    # ---------------------------------------------------------------- Schreiben
    def write(self, cfg, value: str, cond: list[str]) -> tuple[list[dict], float]:
        """Liefert Schreibschritte und (optional) Wiederholintervall in s."""
        if not isinstance(cfg, dict):
            raise Unsupported("Schreibziel")
        src = cfg.get("source")
        if src == "modbus":
            uid = self.note_conn(cfg)
            reg = cfg.get("register") or {}
            rtype = str(reg.get("type", "writemultiple")).lower()
            fc = {"writesingle": 6, "writemultiple": 16, "writecoil": "coil", "coil": "coil",
                  "holding": 16}.get(rtype)
            if fc is None:
                raise Unsupported(f"Schreibtyp {rtype}")
            dtype, order, _ = _dtype(reg)
            if fc == 6 and dtype not in ("u16", "i16"):
                dtype = "u16"
            v = value
            if cfg.get("scale") not in (None, 1, 1.0):
                v = f"({v}) * {_fmt(cfg['scale'])}"
            step = {"addr": int(reg["address"]), "type": dtype, "value": v, "fc": fc}
            if order == "little":
                step["word_order"] = "little"
            step["unit"] = uid
            if cond:
                step["when"] = " and ".join(f"({c})" for c in cond)
            return [step], 0.0
        if src == "const":
            return self.write(cfg.get("set"), _fmt(cfg.get("value")), cond)
        if src == "sequence":
            steps, refresh = [], 0.0
            for c in cfg.get("set") or []:
                s, r = self.write(c, value, cond)
                steps += s
                refresh = max(refresh, r)
            return steps, refresh
        if src == "switch":
            steps, refresh = [], 0.0
            for case in cfg.get("switch") or []:
                if "case" not in case:
                    raise Unsupported("switch ohne case")
                s, r = self.write(case.get("set"), value, cond + [f"{value} == {_fmt(case['case'])}"])
                steps += s
                refresh = max(refresh, r)
            if cfg.get("default") is not None:
                d = cfg["default"]
                if not (isinstance(d, dict) and d.get("source") == "error"):  # error: nichts schreiben
                    others = [f"{value} != {_fmt(c['case'])}" for c in cfg.get("switch") or []]
                    s, r = self.write(d, value, cond + others)
                    steps += s
                    refresh = max(refresh, r)
            return steps, refresh
        if src == "watchdog":
            steps, _ = self.write(cfg.get("set"), value, cond)
            m = re.match(r"(\d+)\s*([smh]?)", str(cfg.get("timeout") or "60s"))
            sec = int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)] if m else 60
            return steps, max(5.0, sec / 2)
        if src == "ignore":
            return self.write(cfg.get("set"), value, cond)
        if src == "sleep":
            return [], 0.0
        if src == "scale" or src is None:
            raise Unsupported("Schreibziel")
        raise Unsupported(f"Schreibquelle {src}")


def _tr(desc) -> str:
    if isinstance(desc, dict):
        return desc.get("de") or desc.get("generic") or desc.get("en") or ""
    return str(desc or "")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def convert(template: str, renders: dict[str, dict], tdef: dict) -> tuple[dict | None, list[str]]:
    b = Builder()
    _SENT.clear()
    _USED.clear()
    for r in renders.values():
        for pname, val in (r.get("sentinels") or {}).items():
            _SENT[int(val)] = PARAM_NAMES.get(pname, pname)
    values: dict[str, str] = {}
    notes: list[str] = []
    controls: dict = {}
    for usage in ("grid", "pv", "battery"):
        cfg = (renders.get(usage) or {}).get("config")
        if not cfg or cfg.get("type") != "custom":
            continue
        for key, (target, factor) in VALUE_MAP[usage].items():
            if cfg.get(key) is None:
                continue
            try:
                e = b.read(cfg[key])
            except Unsupported as exc:
                notes.append(f"{usage}.{key}: {exc}")
                continue
            if factor != 1:
                e = f"({e}) * {factor}"
            if usage == "battery" and key == "power" and "battery_power" in values:
                continue
            values[target] = e
        if usage == "pv" and "pv_power" in values and "ac_power" not in values:
            pass
        if usage == "grid":
            for key, fmt in PHASE_MAP.items():
                lst = cfg.get(key)
                if not isinstance(lst, list):
                    continue
                try:
                    exprs = [b.read(c) for c in lst[:3]]
                except Unsupported as exc:
                    notes.append(f"grid.{key}: {exc}")
                    continue
                for i, e in enumerate(exprs, 1):
                    values[fmt.format(i)] = e
        if usage == "battery" and cfg.get("batterymode"):
            try:
                steps, refresh = b.write(cfg["batterymode"], "mode", [])
                if not steps:
                    raise Unsupported("keine Schreibschritte")
                normal = [dict(s) for s in steps if "when" in s and _only_mode(s["when"], 1)]
                for s in normal:
                    s.pop("when")
                modes = sorted({int(m) for s in steps for m in re.findall(r"mode == (\d+)", s.get("when", ""))})
                ctl = {"write": steps, "release": normal or [], "modes": modes}
                if refresh:
                    ctl["refresh_s"] = refresh
                controls["battery_mode"] = ctl
            except Unsupported as exc:
                notes.append(f"battery.batterymode: {exc}")
        if usage == "pv" and cfg.get("curtail"):
            try:
                steps, refresh = b.write(cfg["curtail"], "pct", [])
                if not steps:
                    raise Unsupported("keine Schreibschritte")
                release = []
                for s in steps:
                    r = dict(s)
                    r["value"] = re.sub(r"\bpct\b", "100", str(r["value"]))
                    if "when" in r:
                        r["when"] = re.sub(r"\bpct\b", "100", r["when"])
                    release.append(r)
                ctl = {"write": steps, "release": release}
                if refresh:
                    ctl["refresh_s"] = refresh
                controls["pv_limit"] = ctl
            except Unsupported as exc:
                notes.append(f"pv.curtail: {exc}")
    if not values:
        return None, notes
    has_batt = "battery_power" in values or "battery_soc" in values
    has_pv = "pv_power" in values
    if not (has_batt or has_pv):
        return None, notes + ["weder PV- noch Batteriewerte"]
    if "battery_power" not in values and "battery_mode" in controls:
        controls.pop("battery_mode")
    kind = "hybrid" if has_batt else "inverter"
    products = renders[next(iter(renders))].get("products") or []
    brands = []
    for p in products:
        brand = " ".join(str(p.get("Brand") or "").split())
        desc = " ".join(_tr(p.get("Description")).split())
        if brand or desc:
            brands.append((brand or desc, desc))
    if not brands:
        brands = [(template, "")]
    unit = max(b.units, key=b.units.get) if b.units else 1
    port = max(b.ports, key=b.ports.get) if b.ports else 502
    for p in b.points.values():
        if p.get("unit") == unit:
            p.pop("unit")
    for c in controls.values():
        for s in c["write"] + c["release"]:
            if s.get("unit") == unit:
                s.pop("unit")
    # Punktnamen: Unit-Zusatz nur, wenn sie von der Standard-Unit der Registerkarte abweicht
    names = {n: (n[: -len(f"_u{unit}")] if n.endswith(f"_u{unit}") else n) for n in b.points}
    pat = re.compile(r"\b(" + "|".join(map(re.escape, sorted(names, key=len, reverse=True))) + r")\b") if names else None
    b.points = {names[n]: p for n, p in b.points.items()}
    if pat:
        values = {k: pat.sub(lambda m: names[m.group(1)], v) for k, v in values.items()}
    reqs = tdef.get("requirements") or {}
    hint_parts = [_tr(reqs.get("description"))] if reqs.get("description") else []
    params = {p.get("name"): p for p in tdef.get("params") or [] if isinstance(p, dict)}
    for name in ("modbus",):
        pdef = params.get(name) or {}
        if pdef.get("id") and int(pdef["id"]) != unit:
            pass
    hint_parts.append(f"Unit-ID {unit}, Port {port} (evcc-Standard).")
    if "pv_limit" in controls:
        hint_parts.append("Leistungsbegrenzung wirkt wie in evcc auf die Einspeisung (in % der Nennleistung).")
    if "battery_mode" in controls:
        hint_parts.append("Batteriesteuerung nur über Betriebsarten (Normal/Halten/Laden) wie in evcc – "
                          "keine Vorgabe in Watt.")
    vendor, desc = brands[0]
    name = desc or template
    also = [{"vendor": b_, "name": f"{d or name} (evcc)"} for b_, d in brands[1:]]
    prof = {
        "name": f"{name} (evcc)",
        "vendor": vendor,
        "kind": kind,
        "verified": False,
        "source": f"evcc-Vorlage {template} (MIT-Lizenz), automatisch übernommen",
        "hint": " ".join(h.strip() for h in hint_parts if h and h.strip()),
        "defaults": {"unit_id": unit, "port": port, "word_order": "big", "request_delay_ms": 20},
        "points": b.points,
        "values": values,
    }
    if _USED:
        pdefs = {}
        for evname, pdef in params.items():
            pname = PARAM_NAMES.get(evname, evname)
            if pname in _USED:
                pdefs[pname] = {"label": _tr(pdef.get("description")) or evname,
                                "type": "float" if pname == "capacity_kwh" else "int",
                                "help": (_tr(pdef.get("help")) + " Pflichtangabe (aus evcc).").strip()}
        labels = {"max_ac_power_w": "Max. AC-Leistung des Wechselrichters (W)",
                  "max_charge_power_w": "Max. Ladeleistung der Batterie (W)",
                  "max_discharge_power_w": "Max. Entladeleistung der Batterie (W)",
                  "capacity_kwh": "Batteriekapazität (kWh)"}
        for pname in sorted(_USED - set(pdefs)):
            pdefs[pname] = {"label": labels.get(pname, pname), "type": "float" if pname == "capacity_kwh" else "int",
                            "help": "Pflichtangabe (aus evcc), wird für Steuerbefehle benötigt."}
        prof["params"] = pdefs
    if also:
        prof["also"] = also
    if controls:
        prof["controls"] = controls
    return prof, notes


def _only_mode(cond: str, mode: int) -> bool:
    return re.fullmatch(rf"\(mode == {mode}\)", cond) is not None


def main(rendered: str, evcc_src: str, out_dir: str) -> None:
    data = json.loads(Path(rendered).read_text())
    tdefs = {}
    for f in Path(evcc_src, "templates/definition/meter").glob("*.yaml"):
        try:
            t = yaml.safe_load(f.read_text())
        except yaml.YAMLError:
            continue
        if isinstance(t, dict) and t.get("template"):
            tdefs[t["template"]] = t
    by_t: dict[str, dict[str, dict]] = {}
    for x in data:
        if x.get("error"):
            continue
        by_t.setdefault(x["template"], {})[x["usage"]] = x
    out = Path(out_dir)
    report = {"converted": {}, "skipped": {}}
    for f in out.glob("evcc_*.yaml"):
        f.unlink()
    for t, renders in sorted(by_t.items()):
        tdef = tdefs.get(t) or {}
        choice = next((p.get("choice") for p in tdef.get("params") or []
                       if isinstance(p, dict) and p.get("name") == "usage"), None) or []
        if t in SKIP_TEMPLATES or not ({"pv", "battery"} & set(renders)) or "charge" in choice:
            continue
        try:
            prof, notes = convert(t, renders, tdef)
        except Unsupported as exc:
            prof, notes = None, [str(exc)]
        if prof is None:
            report["skipped"][t] = notes
            continue
        pid = "evcc_" + _slug(t)
        text = (f"# Automatisch aus der evcc-Vorlage '{t}' erzeugt (tools/evcc/convert.py).\n"
                f"# evcc: https://github.com/evcc-io/evcc – MIT-Lizenz. Nicht von Hand ändern.\n")
        for key, val in prof.items():
            flow = None if key in ("defaults", "points", "params", "controls") else False
            text += yaml.safe_dump({key: val}, sort_keys=False, allow_unicode=True, width=200,
                                   default_flow_style=flow)
        (out / f"{pid}.yaml").write_text(text)
        report["converted"][t] = {"id": pid, "kind": prof["kind"], "notes": notes,
                                  "controls": sorted(prof.get("controls") or {})}
    print(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main(*sys.argv[1:4])
