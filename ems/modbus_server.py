"""Modbus-TCP-Server („Modbus-Relay“): stellt die Werte des EMS für andere Systeme bereit.

Visualisierungen und Steuerungen (Loxone, Home Assistant, ioBroker, SPS, …) lesen die Werte, die das EMS von allen
Geräten einliest, gesammelt an einer Stelle: Anlagenwerte, Energiezähler, Messwerte und Online-Status der Geräte.

- Lesen: FC 3 (Holding) und FC 4 (Input) liefern dieselben Register.
- Schreiben (nur wenn freigegeben, optional nur von bestimmten Adressen): FC 6 und FC 16 auf die Register der
  externen Vorgaben (ext:…) – wirken wie dieselben Vorgaben per REST oder MQTT (Betriebsart „Externe Vorgabe“),
  verfallen nach der eingestellten Zeit und müssen deshalb regelmäßig neu geschrieben werden. Der Kennwert
  „nicht verfügbar“ (0x8000…, NaN) löscht die Vorgabe. Alle anderen Register sind schreibgeschützt.
- Registerliste: automatisch vergeben (feste Blöcke, bestehende Adressen bleiben beim Ergänzen erhalten) oder von
  Hand angelegt; jederzeit änderbar. Je Eintrag Quelle, Adresse, Datentyp, Faktor, Bezeichnung und Einheit.
- Rohwert = Wert × Faktor (gerundet); der Empfänger teilt durch den Faktor.
- Export als CSV, JSON und als Vorlage für Home Assistant (YAML), ioBroker (Modbus-Adapter) und Loxone (XML).

Quellen (stabil, auch wenn ein Gerät ersetzt wird – Geräte über ihre Messreihe):
  sys:heartbeat, sys:devices_online                 Lebenszeichen (Sekundenzähler), Geräte online
  site:<wert>                                       Anlage: Netz, PV, Speicher, Hausverbrauch, …
  site_energy:<zähler>                              Anlage: Energie in kWh seit Aufzeichnungsbeginn
  dev:<messreihe>:<wert>                            Gerät: Messwert oder gewählter Sensor
  dev:<messreihe>:online                            Gerät erreichbar (1/0)
  dev:<messreihe>:energy:<zähler>                   Gerät: Energie in kWh (vom EMS gezählt)
  ext:<vorgabe>                                     externe Vorgabe (lesen: aktuell gültiger Wert, schreiben: setzen)
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import math
import re
import struct
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import EmsApp

log = logging.getLogger("ems.modbus_server")

META_KEY = "modbus_server"
MAX_ADDR = 9999                     # Register 0 … 9999
TYPES = {"int16": 1, "uint16": 1, "int32": 2, "uint32": 2, "float32": 2}
_FMT = {"int16": ">h", "uint16": ">H", "int32": ">i", "uint32": ">I", "float32": ">f"}
_RANGE = {"int16": (-32768, 32767), "uint16": (0, 65535), "int32": (-2**31, 2**31 - 1), "uint32": (0, 2**32 - 1)}
# Kennwert „nicht verfügbar“ (wie bei SunSpec)
_NAN = {"int16": 0x8000, "uint16": 0xFFFF, "int32": 0x80000000, "uint32": 0xFFFFFFFF}

DEFAULTS = {"enabled": False, "host": "0.0.0.0", "port": 502, "unit_id": 1, "any_unit": True,
            "word_order": "big", "unavailable": "zero", "write": False, "write_hosts": "", "registers": []}

# Vorschlag Datentyp/Faktor je Einheit (automatische Vergabe)
_UNIT_DEFAULT = {"W": ("int32", 1), "var": ("int32", 1), "VA": ("int32", 1), "Wh": ("uint32", 1),
                 "kWh": ("uint32", 1000), "kW": ("int32", 1000), "%": ("int16", 10), "°C": ("int16", 10), "V": ("uint16", 10),
                 "A": ("int16", 100), "Hz": ("uint16", 100), "": ("int32", 1)}

SYS_SOURCES = {"sys:heartbeat": ("Lebenszeichen (Sekundenzähler)", "s", "uint16", 1),
               "sys:devices_online": ("Geräte online", "", "uint16", 1)}

# Externe Vorgaben (schreibbar): Quelle → (Bezeichnung, Einheit, Datentyp, Faktor, kleinster, größter Wert)
EXT_SOURCES = {
    "ext:battery_power_w": ("Vorgabe Speicherleistung (+ laden / − entladen)", "W", "int32", 1, None, None),
    "ext:grid_target_w": ("Vorgabe Ziel-Netzleistung", "W", "int32", 1, None, None),
    "ext:pv_limit_w": ("Vorgabe PV-Grenze", "W", "int32", 1, 0, None),
    "ext:pv_limit_pct": ("Vorgabe PV-Grenze in % der Nennleistung", "%", "int16", 10, 0, 100),
    "ext:export_limit_w": ("Vorgabe Einspeisegrenze", "W", "int32", 1, 0, None),
}
BLOCK_EXT = 400

# Abgeleitete, nur lesbare Quellen: aus dem vorzeichenbehafteten grid_power (positiv = Netzbezug,
# negativ = Einspeisung) die getrennte, nicht-negative Bezug- bzw. Einspeise-Leistung. Verbraucher, die
# eine Leistung selbst zu Energie integrieren (z. B. ein Fronius-smart1 mit getrennten Zählern für Bezug
# und Einspeisung), brauchen zwei getrennte W-Werte statt des einen vorzeichenbehafteten grid_power.
GRID_SPLIT = {"grid_import_w": "Netzbezug-Leistung", "grid_export_w": "Netzeinspeise-Leistung"}
# Dasselbe für den Speicher: battery_power (positiv = Laden, negativ = Entladen) getrennt in Lade- und Entladeleistung.
# Liefert ein Gerät unter diesen Schlüsseln einen eigenen Messwert, hat dieser Vorrang vor dem abgeleiteten.
BATTERY_SPLIT = {"battery_charge_w": "Speicher-Ladeleistung", "battery_discharge_w": "Speicher-Entladeleistung"}
# vorzeichenbehafteter Wert → abgeleitete Quellen (Schlüssel → Bezeichnung): erst der positive, dann der negative Anteil
POWER_SPLIT = {"grid_power": GRID_SPLIT, "battery_power": BATTERY_SPLIT}

# Blöcke der automatischen Vergabe
BLOCK_SYS, BLOCK_SITE, BLOCK_SITE_ENERGY, BLOCK_DEV0, BLOCK_DEV = 0, 100, 200, 1000, 100
BLOCK_LOGIC = 300
MAX_CONNS, IDLE_S = 64, 900.0          # gleichzeitige Verbindungen; ohne Anfrage wird nach 15 min getrennt


def _slug(text: str) -> str:
    t = str(text).lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")[:60] or "wert"


def encode(value, typ: str, scale: float, word_order: str = "big", unavailable: str = "zero") -> list[int]:
    """Wert → Registerinhalt (Liste 16-Bit-Wörter, höherwertiges Wort zuerst bei word_order "big")."""
    n = TYPES[typ]
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))
    if isinstance(value, bool):
        value, ok = float(value), True
    if not ok:
        if unavailable == "nan":
            raw = struct.pack(">f", float("nan")) if typ == "float32" else _NAN[typ].to_bytes(2 * n, "big")
        else:
            raw = bytes(2 * n)
    elif typ == "float32":
        raw = struct.pack(">f", float(value) * scale)
    else:
        lo, hi = _RANGE[typ]
        raw = struct.pack(_FMT[typ], max(lo, min(hi, int(round(float(value) * scale)))))
    words = [int.from_bytes(raw[i:i + 2], "big") for i in range(0, 2 * n, 2)]
    return words[::-1] if word_order == "little" and n == 2 else words


def _power_split(value) -> tuple[float | None, float | None]:
    """Vorzeichenbehaftete Leistung → (positiver, negativer Anteil), beide nicht-negativ; None bleibt None.
    Netz: (Bezug, Einspeisung), Speicher: (Laden, Entladen)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None, None
    return max(0.0, float(value)), max(0.0, -float(value))         # 0.0 zuerst: sonst wird aus 0 W eine −0


def decode(words: list[int], typ: str, scale: float, word_order: str = "big") -> float:
    if TYPES[typ] == 2 and word_order == "little":
        words = words[::-1]
    raw = b"".join(w.to_bytes(2, "big") for w in words)
    v = struct.unpack(_FMT[typ], raw)[0]
    return v / scale if scale else v


class ModbusRelay:
    def __init__(self, app: EmsApp):
        self.app = app
        self.regs = [0] * (MAX_ADDR + 2)
        self._server: asyncio.base_events.Server | None = None
        self._task: asyncio.Task | None = None
        self.error: str | None = None
        self.clients: dict[str, float] = {}         # Adresse → letzte Anfrage
        self._conns = 0
        self.requests = 0
        self.last_update: float | None = None
        self._started = time.monotonic()
        self.writes = 0
        self.last_write: dict | None = None          # letzte Vorgabe per Modbus (für die Oberfläche)

    # ------------------------------------------------------------------ Einstellungen
    def config(self) -> dict:
        raw = self.app.db.get_meta(META_KEY)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return {**DEFAULTS, **data, "registers": self._named(data.get("registers") or [])}

    # ------------------------------------------------------------------ Bezeichnungen
    def _labels(self) -> dict[str, tuple[str, set[str]]]:
        """Quelle → (Bezeichnung nach den heutigen Einstellungen, mögliche Endungen „– Wert“ früherer Vorschläge)."""
        from .mqtt import SITE_ENERGY, SITE_VALUES
        out = {src: (v[0], set()) for src, v in {**SYS_SOURCES, **EXT_SOURCES}.items()}
        out |= {f"site:{k}": (v, set()) for k, v in SITE_VALUES.items()} | {"site:battery_soc": ("Ladezustand Speicher", set())}
        out |= {f"site:{k}": (lbl, set()) for split in POWER_SPLIT.values() for k, lbl in split.items()}
        out |= {f"site_energy:{k}": (v, set()) for k, v in SITE_ENERGY.items()}
        logic = getattr(self.app, "logic", None)
        out |= {f"logic:{b['id']}": (b["name"], set()) for b in (logic.blocks if logic is not None else [])}
        return out

    @staticmethod
    def _value_label(d, k: str) -> tuple[str, set[str]]:
        """Name eines Gerätewerts – auch wenn das Gerät gerade keine Werte liefert."""
        from .mqtt import DEVICE_ENERGY, METRICS
        if k == "online":
            return "online", {"online"}
        if k.startswith("energy:"):
            v = DEVICE_ENERGY.get(k[7:], k)
            return v, {v}
        if k in GRID_SPLIT:
            return GRID_SPLIT[k], {GRID_SPLIT[k]}
        sc, base = d.cfg.sensors.get(k), METRICS.get(k)
        meta = (getattr(d.driver, "point_meta", {}) or {}).get(k, {}).get("label")
        known = [x for x in (sc.label if sc else None, base[0] if base else None, meta, BATTERY_SPLIT.get(k), k) if x]
        return known[0], set(known)

    def _named(self, regs: list[dict]) -> list[dict]:
        """Register mit heutiger Bezeichnung: folgt Gerät, Messwert und Logikbaustein, außer sie wurde selbst eingetragen (own).
        Einträge ohne Kennzeichen (ältere Fassung) gelten als automatisch, wenn sie wie „Gerätename – Messwert“ aussehen."""
        if not regs:
            return []
        fixed, devs, out = self._labels(), {d.series_id: d for d in self.app.devices}, []
        for r in regs:
            src, label = r["source"], str(r.get("label") or "")
            auto, ends = fixed.get(src, (None, set()))
            if src.startswith("dev:"):
                _, sid, k = src.split(":", 2)
                if sid in devs:
                    name, ends = self._value_label(devs[sid], k)
                    auto = f"{devs[sid].name} – {name}"
            own = r.get("own")
            if auto is not None:                      # sonst Gerät gerade nicht vorhanden: Name bleibt, später entscheiden
                auto = auto[:80]
                if own is None:
                    own = not any(label.endswith(f" – {e}") for e in ends)
                own = own and label not in ("", auto)
            out.append({**r, "label": label if own or auto is None else auto, "own": own, "auto": auto})
        return out

    def sync_labels(self) -> None:
        """Geänderte Bezeichnungen speichern, damit sie auch nach dem Entfernen des Geräts stimmen."""
        raw = self.app.db.get_meta(META_KEY)
        if not raw:
            return
        cfg = self.config()
        for r in cfg["registers"]:
            r.pop("auto")
            if r["own"] is None:
                r.pop("own")
        new = json.dumps(cfg)
        if new != raw:
            self.app.db.set_meta(META_KEY, new)

    def validate(self, cfg: dict) -> dict:
        out = {**DEFAULTS}
        out["enabled"] = bool(cfg.get("enabled"))
        out["host"] = str(cfg.get("host") or "0.0.0.0").strip()[:64]
        try:
            out["port"] = int(cfg.get("port") or 502)
            out["unit_id"] = int(cfg.get("unit_id") if cfg.get("unit_id") is not None else 1)
        except (TypeError, ValueError):
            raise ValueError("Port und Unit-ID müssen Zahlen sein") from None
        if not 1 <= out["port"] <= 65535:
            raise ValueError("Port 1–65535")
        if not 0 <= out["unit_id"] <= 247:
            raise ValueError("Unit-ID 0–247")
        out["any_unit"] = bool(cfg.get("any_unit", True))
        out["word_order"] = "little" if cfg.get("word_order") == "little" else "big"
        out["unavailable"] = "nan" if cfg.get("unavailable") == "nan" else "zero"
        out["write"] = bool(cfg.get("write"))
        hosts = [h.strip() for h in re.split(r"[,;\s]+", str(cfg.get("write_hosts") or "")) if h.strip()]
        for h in hosts:
            if not re.fullmatch(r"[0-9A-Fa-f.:]{2,45}", h):
                raise ValueError(f"Schreibberechtigte Adresse „{h[:40]}“ ist keine IP-Adresse")
        out["write_hosts"] = ", ".join(hosts)
        regs, used = [], {}
        for i, r in enumerate(cfg.get("registers") or []):
            src = str(r.get("source") or "").strip()
            if not re.fullmatch(r"(sys|site|site_energy|dev|logic|ext):[A-Za-z0-9_:.\-]{1,120}", src):
                raise ValueError(f"Zeile {i + 1}: ungültige Quelle „{src[:40]}“")
            typ = str(r.get("type") or "int32")
            if typ not in TYPES:
                raise ValueError(f"Zeile {i + 1}: unbekannter Datentyp {typ}")
            try:
                addr = int(r.get("addr"))
                scale = float(r.get("scale") if r.get("scale") not in (None, "") else 1)
            except (TypeError, ValueError):
                raise ValueError(f"Zeile {i + 1}: Adresse/Faktor ungültig") from None
            if not 0 <= addr <= MAX_ADDR + 1 - TYPES[typ]:
                raise ValueError(f"Zeile {i + 1}: Adresse 0–{MAX_ADDR}")
            if not math.isfinite(scale) or scale == 0:
                raise ValueError(f"Zeile {i + 1}: Faktor darf nicht 0 sein")
            for a in range(addr, addr + TYPES[typ]):
                if a in used:
                    raise ValueError(f"Register {a} doppelt belegt (Zeile {used[a] + 1} und {i + 1})")
                used[a] = i
            if src.startswith("ext:") and src not in EXT_SOURCES:
                raise ValueError(f"Zeile {i + 1}: unbekannte Vorgabe „{src[:40]}“")
            own = {} if r.get("own") is None else {"own": bool(r["own"])}
            regs.append({"addr": addr, "source": src, "type": typ, "scale": scale, **own,
                         "label": str(r.get("label") or "").strip()[:80],
                         "unit": str(r.get("unit") or "").strip()[:12]})
        out["registers"] = sorted(regs, key=lambda x: x["addr"])
        return out

    async def save(self, cfg: dict) -> dict:
        data = self.validate(cfg)
        old = self.config()
        named = {r["source"]: r["label"] for r in old["registers"]}
        for r in data["registers"]:                  # über die API umbenannt, ohne das Kennzeichen zu setzen
            if r.get("own") is False and r["label"] and r["label"] != named.get(r["source"]):
                r.pop("own")
        self.app.db.set_meta(META_KEY, json.dumps(data))
        self.sync_labels()
        if any(old.get(k) != data[k] for k in ("enabled", "host", "port")) or (data["enabled"] and not self._server):
            await self.restart()
        self.update()
        return data

    # ------------------------------------------------------------------ Quellen
    def sources(self) -> list[dict]:
        """Alle verfügbaren Werte mit Vorschlag für Bezeichnung, Einheit, Datentyp und Faktor."""
        from .mqtt import DEVICE_ENERGY, METRICS, SITE_ENERGY, SITE_VALUES
        out = []

        def add(src, group, label, unit, typ=None, scale=None):
            t, s = _UNIT_DEFAULT.get(unit, _UNIT_DEFAULT[""])
            out.append({"source": src, "group": group, "label": label, "unit": unit,
                        "type": typ or t, "scale": scale if scale is not None else s})

        for src, (label, unit, typ, scale) in SYS_SOURCES.items():
            add(src, "System", label, unit, typ, scale)
        for k, label in SITE_VALUES.items():
            add(f"site:{k}", "Anlage", label, "W")
        add("site:battery_soc", "Anlage", "Ladezustand Speicher", "%")
        for split in POWER_SPLIT.values():
            for k, label in split.items():
                add(f"site:{k}", "Anlage", label, "W")
        for k, label in SITE_ENERGY.items():
            add(f"site_energy:{k}", "Anlage – Energie", label, "kWh")
        for src, (label, unit, typ, scale, _lo, _hi) in EXT_SOURCES.items():
            add(src, "Externe Vorgaben (schreibbar)", label, unit, typ, scale)
        logic = getattr(self.app, "logic", None)
        for b in (logic.blocks if logic is not None else []):
            if b["type"] == "out_value":
                add(f"logic:{b['id']}", "Logik", b["name"], b["params"].get("unit") or "")
        for d in self.app.devices:
            sid, grp = d.series_id, d.name
            add(f"dev:{sid}:online", grp, f"{d.name} – online", "", "uint16", 1)
            keys = [k for k in d.state.values if k in METRICS or isinstance(d.state.values.get(k), (int, float))]
            dev_keys = [*keys, *[s for s in d.cfg.sensors if s not in keys]]
            for k in dev_keys:
                base = METRICS.get(k)
                sc = d.cfg.sensors.get(k)
                meta = (getattr(d.driver, "point_meta", {}) or {}).get(k, {})
                label = self._value_label(d, k)[0]
                unit = (sc.unit if sc and sc.unit else None) or (base[1] if base else None) or meta.get("unit") or ""
                fine = ("int16", 1000) if k == "power_factor" else (None, None)      # 0…1: drei Nachkommastellen
                add(f"dev:{sid}:{k}", grp, f"{d.name} – {label}", unit or "", *fine)
            for base, split in POWER_SPLIT.items():      # Netzzähler/EMS: Bezug/Einspeisung, Speicher: Laden/Entladen
                if base not in dev_keys:
                    continue
                for k, label in split.items():
                    if k in BATTERY_SPLIT and k in dev_keys:
                        continue                         # eigener Messwert des Geräts, steht schon in der Liste
                    add(f"dev:{sid}:{k}", grp, f"{d.name} – {label}", "W")
            if d.kind in ("inverter", "hybrid", "ems", "meter", "wallbox", "heater", "switch", "heatpump"):
                for k, label in DEVICE_ENERGY.items():
                    if (k in ("charge", "discharge") and "battery_power" not in d.state.values) or \
                            (k in ("import", "export") and d.kind != "meter") or \
                            (k == "pv" and d.kind not in ("inverter", "hybrid", "ems")) or \
                            (k == "in" and d.kind not in ("wallbox", "heater", "switch", "heatpump")):
                        continue
                    add(f"dev:{sid}:energy:{k}", grp, f"{d.name} – {label}", "kWh")
        return out

    def snapshot(self) -> dict[str, float | None]:
        """Aktuelle Werte aller Quellen."""
        from .mqtt import device_state, site_state
        vals: dict[str, float | None] = {}
        vals["sys:heartbeat"] = int(time.monotonic() - self._started) % 65536
        vals["sys:devices_online"] = sum(1 for d in self.app.devices if d.state.online)
        try:
            st = site_state(self.app)
        except Exception:                          # noqa: BLE001 – vor dem ersten Regelzyklus
            st = {}
        for k, v in st.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals[f"site:{k}"] = v
        for k, v in (st.get("energy") or {}).items():
            vals[f"site_energy:{k}"] = v
        for d in self.app.devices:
            p = f"dev:{d.series_id}:"
            ds = device_state(self.app, d)
            vals[p + "online"] = ds["online"]
            if d.state.online:
                for k, v in ds["values"].items():
                    vals[p + k] = v
            for k, v in ds["energy"].items():
                vals[p + "energy:" + k] = v
        # abgeleitet: getrennte, nicht-negative Netzleistung (Bezug/Einspeisung) und Speicherleistung (Laden/Entladen)
        # aus dem vorzeichenbehafteten Wert – site-weit und je Gerät mit eigenem Netzzähler bzw. Speicher
        for base, split in POWER_SPLIT.items():
            for src in [k for k in vals if k.endswith(f":{base}")]:
                prefix = src[:-len(base)]
                for k, v in zip(split, _power_split(vals[src])):
                    if k in BATTERY_SPLIT and prefix + k in vals:
                        continue                         # eigener Messwert des Geräts hat Vorrang
                    vals[prefix + k] = v
        ctrl = getattr(self.app, "ctrl", None)
        if ctrl is not None:
            for k, e in ctrl.external.to_dict(self.app.cfg.external.timeout_s).items():
                vals[f"ext:{k}"] = e["value"] if e["valid"] else None
        logic = getattr(self.app, "logic", None)
        if logic is not None:
            for b in logic.blocks:
                if b["type"] == "out_value":
                    v = logic.values.get(f"blk:{b['id']}.out")
                    vals[f"logic:{b['id']}"] = (1 if v else 0) if isinstance(v, bool) else v
        return vals

    # ------------------------------------------------------------------ automatische Vergabe
    @staticmethod
    def _block(src: str, regs: list[dict]) -> int:
        if src.startswith("sys:"):
            return BLOCK_SYS
        if src.startswith("site:"):
            return BLOCK_SITE
        if src.startswith("site_energy:"):
            return BLOCK_SITE_ENERGY
        if src.startswith("logic:"):
            return BLOCK_LOGIC
        if src.startswith("ext:"):
            return BLOCK_EXT
        sid = src.split(":")[1]
        mine = [r["addr"] for r in regs if r["source"].startswith(f"dev:{sid}:")]
        if mine:
            return min(mine) // BLOCK_DEV * BLOCK_DEV
        used_blocks = {r["addr"] // BLOCK_DEV for r in regs if r["addr"] >= BLOCK_DEV0}
        b = BLOCK_DEV0 // BLOCK_DEV
        while b in used_blocks:
            b += 1
        return b * BLOCK_DEV

    def auto_assign(self, cfg: dict, mode: str = "append", sources: list[str] | None = None) -> dict:
        """Register vergeben. append: vorhandene Einträge bleiben, neue Werte kommen dazu;
        rebuild: Liste neu aufbauen. sources: nur diese Quellen (sonst alle)."""
        regs = [] if mode == "rebuild" else [dict(r) for r in cfg.get("registers") or []]
        have = {r["source"] for r in regs}
        avail = self.sources()
        if sources is not None:
            want = set(sources)
            avail = [s for s in avail if s["source"] in want]
        added = 0
        for s in avail:
            if s["source"] in have:
                continue
            n = TYPES[s["type"]]
            # 32-Bit-Werte auf gerade Adressen (übersichtlicher für Visualisierungen)
            step = 2 if n == 2 else 1
            busy = {a for r in regs for a in range(r["addr"], r["addr"] + TYPES[r["type"]])}
            a = self._block(s["source"], regs)
            if n == 2 and a % 2:
                a += 1
            while any(x in busy for x in range(a, a + n)):
                a += step
            if a + n - 1 > MAX_ADDR:
                raise ValueError("Kein freier Registerbereich mehr")
            regs.append({"addr": a, "source": s["source"], "type": s["type"], "scale": s["scale"],
                         "label": s["label"], "unit": s["unit"], "own": False})
            have.add(s["source"])
            added += 1
        out = self.validate({**cfg, "registers": regs})
        out["added"] = added
        return out

    # ------------------------------------------------------------------ Registerinhalt
    def update(self) -> None:
        cfg = self.config()
        regs = [0] * (MAX_ADDR + 2)
        vals = self.snapshot() if cfg["registers"] else {}
        for r in cfg["registers"]:
            words = encode(vals.get(r["source"]), r["type"], r["scale"], cfg["word_order"], cfg["unavailable"])
            regs[r["addr"]:r["addr"] + len(words)] = words
        self.regs = regs
        self.last_update = time.time()

    def table(self) -> list[dict]:
        """Registerliste mit aktuellem Wert (für die Oberfläche)."""
        cfg = self.config()
        vals = self.snapshot()
        avail = {s["source"] for s in self.sources()}
        out = []
        for r in cfg["registers"]:
            n = TYPES[r["type"]]
            words = self.regs[r["addr"]:r["addr"] + n]
            out.append({**r, "value": vals.get(r["source"]), "raw": words, "orphan": r["source"] not in avail})
        return out

    # ------------------------------------------------------------------ Server
    async def run(self) -> None:
        await self.restart()
        while True:
            try:
                self.sync_labels()
                if self._server:
                    self.update()
            except Exception as exc:                 # noqa: BLE001
                log.warning("Modbus-Server: Aktualisierung fehlgeschlagen: %s", exc)
            await asyncio.sleep(1.0)

    async def restart(self) -> None:
        await self.stop()
        cfg = self.config()
        self.error = None
        if not cfg["enabled"]:
            return
        try:
            self.update()
            self._server = await asyncio.start_server(self._handle, cfg["host"] or None, cfg["port"])
            log.info("Modbus-Server lauscht auf %s:%s", cfg["host"], cfg["port"])
        except OSError as exc:
            self._server = None
            hint = " – Ports unter 1024 brauchen eine Freigabe (EMS-Update einspielen) oder Port 1502 verwenden" \
                if cfg["port"] < 1024 and exc.errno in (13, 1) else ""
            self.error = f"Port {cfg['port']} nicht verfügbar: {exc.strerror or exc}{hint}"
            log.warning("Modbus-Server: %s", self.error)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2)
            except (asyncio.TimeoutError, Exception):   # noqa: BLE001
                pass
            self._server = None
        self.clients = {}

    def status(self) -> dict:
        cfg = self.config()
        now = time.time()
        return {"running": self._server is not None, "error": self.error, "enabled": cfg["enabled"],
                "port": cfg["port"], "requests": self.requests, "last_update": self.last_update,
                "writes": self.writes, "last_write": self.last_write,
                "clients": [{"addr": a, "last": t} for a, t in sorted(self.clients.items()) if now - t < 300]}

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        name = f"{peer[0]}" if peer else "?"
        if self._conns >= MAX_CONNS:                    # sonst belegt ein einzelnes Gerät alle Verbindungen des EMS
            writer.close()
            return
        self._conns += 1
        try:
            while True:
                head = await asyncio.wait_for(reader.readexactly(7), IDLE_S)
                tid, pid, length, unit = struct.unpack(">HHHB", head)
                if length < 2 or length > 256:
                    break
                pdu = await asyncio.wait_for(reader.readexactly(length - 1), 30)
                if len(self.clients) > 500:
                    self.clients.clear()
                self.clients[name] = time.time()
                self.requests += 1
                cfg = self.config()
                if not cfg["any_unit"] and unit not in (cfg["unit_id"], 0, 255):
                    continue                              # andere Unit-ID: keine Antwort (wie ein Gateway ohne Gerät)
                resp = self._pdu(pdu, name, cfg)
                writer.write(struct.pack(">HHHB", tid, pid, len(resp) + 1, unit) + resp)
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            self._conns -= 1
            try:
                writer.close()
            except Exception:                              # noqa: BLE001
                pass

    def _pdu(self, pdu: bytes, peer: str = "", cfg: dict | None = None) -> bytes:
        fc = pdu[0]
        if fc in (6, 16):
            return self._write(pdu, peer, cfg or self.config())
        if fc in (3, 4):
            if len(pdu) < 5:
                return bytes([fc | 0x80, 3])
            start, count = struct.unpack(">HH", pdu[1:5])
            if not 1 <= count <= 125:
                return bytes([fc | 0x80, 3])
            if start + count > MAX_ADDR + 1:
                return bytes([fc | 0x80, 2])
            data = b"".join(w.to_bytes(2, "big") for w in self.regs[start:start + count])
            return bytes([fc, len(data)]) + data
        if fc in (5, 15, 22, 23):
            return bytes([fc | 0x80, 1])                   # Spulen/Maskieren nicht unterstützt
        return bytes([fc | 0x80, 1])

    def _write(self, pdu: bytes, peer: str, cfg: dict) -> bytes:
        """FC 6/16 auf Vorgabe-Register: Ausnahme 1 = Schreiben nicht freigegeben, 2 = Register nicht schreibbar
        (oder 32-Bit-Wert nur zur Hälfte geschrieben), 3 = Wert außerhalb des erlaubten Bereichs."""
        fc = pdu[0]
        if not cfg.get("write"):
            return bytes([fc | 0x80, 1])
        allowed = [h.strip() for h in str(cfg.get("write_hosts") or "").split(",") if h.strip()]
        if allowed and peer not in allowed:
            log.warning("Modbus-Server: Schreibversuch von %s abgewiesen (nicht freigegeben)", peer)
            return bytes([fc | 0x80, 1])
        if fc == 6:
            if len(pdu) < 5:
                return bytes([fc | 0x80, 3])
            start, w = struct.unpack(">HH", pdu[1:5])
            words = [w]
        else:
            if len(pdu) < 6:
                return bytes([fc | 0x80, 3])
            start, count, nbytes = struct.unpack(">HHB", pdu[1:6])
            if not 1 <= count <= 123 or nbytes != 2 * count or len(pdu) < 6 + nbytes:
                return bytes([fc | 0x80, 3])
            words = [int.from_bytes(pdu[6 + 2 * i:8 + 2 * i], "big") for i in range(count)]
        end = start + len(words)
        hit = [r for r in cfg["registers"] if r["addr"] < end and r["addr"] + TYPES[r["type"]] > start]
        covered = sum(TYPES[r["type"]] for r in hit)
        if not hit or covered != len(words) or any(
                not r["source"].startswith("ext:") or r["addr"] < start or r["addr"] + TYPES[r["type"]] > end
                for r in hit):
            return bytes([fc | 0x80, 2])
        todo = []
        for r in hit:
            part = words[r["addr"] - start:r["addr"] - start + TYPES[r["type"]]]
            raw = part[::-1] if TYPES[r["type"]] == 2 and cfg["word_order"] == "little" else part
            raw_int = int.from_bytes(b"".join(x.to_bytes(2, "big") for x in raw), "big")
            val: float | None = decode(part, r["type"], r["scale"], cfg["word_order"])
            if (r["type"] in _NAN and raw_int == _NAN[r["type"]]) or not math.isfinite(val):
                val = None                                  # Kennwert „nicht verfügbar“ → Vorgabe löschen
            _l, _u, _t, _s, lo, hi = EXT_SOURCES[r["source"]]
            if val is not None and ((lo is not None and val < lo) or (hi is not None and val > hi)):
                return bytes([fc | 0x80, 3])
            todo.append((r, val))
        for r, val in todo:
            self.app.ctrl.external.set(r["source"][4:], val, "modbus")
            self.regs[r["addr"]:r["addr"] + TYPES[r["type"]]] = \
                encode(val, r["type"], r["scale"], cfg["word_order"], cfg["unavailable"])
            self.last_write = {"source": r["source"], "label": r["label"], "value": val, "peer": peer,
                               "ts": time.time()}
        self.writes += 1
        return pdu[:5] if fc == 6 else bytes([fc]) + struct.pack(">HH", start, len(words))

    # ------------------------------------------------------------------ Export
    def export(self, fmt: str, host: str = "") -> tuple[str, str, str]:
        """→ (Inhalt, Medientyp, Dateiname)."""
        cfg = self.config()
        regs = cfg["registers"]
        host = host or "IP-DES-EMS"
        names, seen = [], set()
        for r in regs:
            n = _slug(r["label"] or r["source"])
            base, i = n, 2
            while n in seen:
                n, i = f"{base}_{i}", i + 1
            seen.add(n)
            names.append(n)
        wo = cfg["word_order"]
        if fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf, delimiter=";")
            w.writerow(["Adresse", "Register (1-basiert)", "Anzahl", "Datentyp", "Wortfolge", "Faktor", "Einheit",
                        "Bezeichnung", "Quelle", "Zugriff"])
            for r in regs:
                w.writerow([r["addr"], r["addr"] + 1, TYPES[r["type"]], r["type"],
                            "high-low" if wo == "big" else "low-high", _num(r["scale"]), r["unit"], r["label"],
                            r["source"], "lesen/schreiben (FC 6/16)" if r["source"].startswith("ext:") and cfg["write"]
                            else "lesen"])
            return "\ufeff" + buf.getvalue(), "text/csv; charset=utf-8", "ems-modbus-register.csv"
        if fmt == "json":
            data = {"server": {"port": cfg["port"], "unit_id": cfg["unit_id"], "word_order": wo,
                               "functions": [3, 4, 6, 16] if cfg["write"] else [3, 4], "value": "Rohwert / Faktor"},
                    "registers": [{**{k: v for k, v in r.items() if k not in ("own", "auto")}, "writable": bool(cfg["write"] and r["source"].startswith("ext:"))}
                                  for r in regs]}
            return json.dumps(data, ensure_ascii=False, indent=2), "application/json", "ems-modbus-register.json"
        if fmt == "homeassistant":
            lines = ["# Home Assistant: in configuration.yaml einfügen (oder per !include). Adresse anpassen.",
                     "modbus:", "  - name: ems", "    type: tcp", f"    host: {host}", f"    port: {cfg['port']}",
                     "    sensors:"]
            for r, n in zip(regs, names):
                ha_type = {"int16": "int16", "uint16": "uint16", "int32": "int32", "uint32": "uint32",
                           "float32": "float32"}[r["type"]]
                lines += [f"      - name: {_yaml(r['label'] or n)}", f"        unique_id: ems_mb_{n}",
                          f"        slave: {cfg['unit_id']}", f"        address: {r['addr']}",
                          "        input_type: holding", f"        data_type: {ha_type}",
                          f"        scale: {_num(1 / r['scale'])}", f"        precision: {_prec(r['scale'])}",
                          "        scan_interval: 5"]
                if TYPES[r["type"]] == 2 and wo == "little":
                    lines.append("        swap: word")
                if r["unit"]:
                    lines.append(f"        unit_of_measurement: {_yaml(r['unit'])}")
                dc = {"W": "power", "kWh": "energy", "Wh": "energy", "%": None, "°C": "temperature", "V": "voltage",
                      "A": "current", "Hz": "frequency"}.get(r["unit"])
                if r["source"].endswith(":battery_soc") or r["source"] == "site:battery_soc":
                    dc = "battery"
                if dc:
                    lines.append(f"        device_class: {dc}")
                if r["unit"] in ("kWh", "Wh"):
                    lines.append("        state_class: total_increasing")
                elif r["unit"]:
                    lines.append("        state_class: measurement")
            ext = [r for r in regs if r["source"].startswith("ext:")]
            if ext and cfg["write"]:
                lines += ["", "# Vorgaben schreiben (Betriebsart „Externe Vorgabe“; regelmäßig wiederholen, z. B. per",
                          "# Automation alle 30 s – sonst verfällt die Vorgabe). Rohwert = Wert × Faktor; negative",
                          "# 32-Bit-Werte als Zweierkomplement in zwei Registern, z. B. mit value: [hi, lo]:"]
                for r in ext:
                    lines += [f"#   {r['label'] or r['source']}: action modbus.write_register, hub: ems, "
                              f"slave: {cfg['unit_id']}, address: {r['addr']}, {r['type']}, Faktor {_num(r['scale'])}"]
            return "\n".join(lines) + "\n", "text/yaml; charset=utf-8", "ems-modbus-homeassistant.yaml"
        if fmt == "iobroker":
            # Import-Format des ioBroker-Modbus-Adapters (Holding-Register, Tabulator-getrennt)
            buf = io.StringIO()
            buf.write("\t".join(["_address", "name", "description", "unit", "type", "len", "factor", "offset",
                                 "formula", "role", "room", "poll", "wp", "cw", "isScale"]) + "\n")
            for r, n in zip(regs, names):
                t = {"int16": "int16be", "uint16": "uint16be", "int32": "int32be", "uint32": "uint32be",
                     "float32": "floatbe"}[r["type"]]
                if TYPES[r["type"]] == 2 and wo == "little":
                    t = {"int32be": "int32sw", "uint32be": "uint32sw", "floatbe": "floatsw"}[t]
                role = "value.power" if r["unit"] == "W" else "value.energy" if r["unit"] in ("kWh", "Wh") else \
                    "value.battery" if "soc" in r["source"] else "value.temperature" if r["unit"] == "°C" else "value"
                buf.write("\t".join([str(r["addr"]), n, r["label"].replace("\t", " "), r["unit"], t,
                                     str(TYPES[r["type"]]), _num(1 / r["scale"]), "0", "", role, "", "true",
                                     "false", "false", "false"]) + "\n")
            return buf.getvalue(), "text/tab-separated-values; charset=utf-8", "ems-modbus-iobroker.tsv"
        if fmt == "loxone":
            # Loxone Config: Modbus-Server-Vorlage (Peripherie → Modbus Server → Vorlage importieren)
            lox_type = {"uint16": 32, "int16": 33, "uint32": 98, "int32": 99, "float32": 36}
            out = ['<?xml version="1.0" encoding="utf-8"?>',
                   f'<Modbus Title="EMS" Comment="EMS Modbus-Relay" HintText="Modbus TCP, Port {cfg["port"]}, '
                   f'Unit-ID {cfg["unit_id"]}. Werte = Rohwert / Faktor (bereits eingestellt)." Channel="{cfg["unit_id"]}">',
                   '\t<Info templateType="7" minVersion="15000227"/>']
            for r in regs:
                unit, factor = _lox_unit(r["unit"], r["scale"]), r["scale"]
                if r["unit"] == "W" and not r["source"].startswith("ext:"):      # Loxone rechnet Leistung in kW; Vorgaben bleiben in W
                    unit, factor = "<v.3> kW", factor * 1000
                src_hi, dst_hi = (_num(factor), "1") if abs(factor) >= 1 else ("1", _num(1 / factor))
                out.append(f'\t<ModbusCmd Title="{_xml(r["label"] or r["source"])}" Comment="{_xml(r["source"])}" '
                           f'ModbusAddress="{r["addr"]}" ModbusCmd="3" ModbusDataType="{lox_type[r["type"]]}" '
                           f'ModbusPollingCycle="10" Unit="{_xml(unit)}" Analog="true" Sensor="true" '
                           f'SourceValLow="0" SourceValHigh="{src_hi}" DestValLow="0" DestValHigh="{dst_hi}" '
                           f'RepeatRate="0" ST="0" HintText=""/>')
            out.append("</Modbus>")
            return "\ufeff" + "\r\n".join(out) + "\r\n", "application/xml", "ems-modbus-loxone.xml"
        raise ValueError(f"Unbekanntes Format: {fmt}")


def _num(x: float) -> str:
    return f"{x:.6f}".rstrip("0").rstrip(".") if isinstance(x, float) and not x.is_integer() else str(int(x))


def _prec(scale: float) -> int:
    return max(0, round(math.log10(scale))) if scale > 1 else 0


def _yaml(s: str) -> str:
    return json.dumps(str(s), ensure_ascii=False)


def _xml(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("'", "&apos;").replace("\n", "&#10;"))


def _lox_unit(unit: str, scale: float) -> str:
    dec = _prec(scale)
    return f"<v.{dec}>{(' ' + unit) if unit and unit not in ('%', '°C') else unit}" if dec else \
        f"<v>{(' ' + unit) if unit and unit not in ('%', '°C') else unit}"
