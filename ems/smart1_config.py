"""smart1-Konfiguration lesen und als EMS-Geräte vorschlagen (nur lesen, nichts wird am smart1 geändert).

Quelle ist entweder die lokale XML-RPC-Schnittstelle (Konfigurationsdatei abrufen) oder eine Sicherungsdatei
(.s1conf), die man im Konfigurationsprogramm des smart1 speichert. Beide enthalten die Hauptkonfiguration als
Qt-INI-Datei (eine Sektion [General], Schlüssel <typ>_<id>_<feld>=wert), meist als gzip-komprimiertes TAR-Archiv.

Daraus werden vorgeschlagen:
- Speicher (Kapazität, Leistung, SOC-Grenzen) mit passendem EMS-Profil,
- Zähler, Heizstäbe und andere Remote-IO-Geräte mit Netzwerkadresse,
- Geräte mit frei definierten Modbus-Registern („Dynamic Modbus“) als eigenes EMS-Profil,
- PV-Wechselrichter und Modulfelder (kWp, Neigung, Ausrichtung) für die PV-Prognose,
- Regelungen des smart1 mit dem entsprechenden EMS-Logik-Baustein (Handwerte werden übernommen).

Eigener Code nach dem dokumentierten Dateiformat; Herstellertexte werden nicht übernommen.
"""
from __future__ import annotations

import base64
import gzip
import io
import re
import struct
import tarfile
import zlib
from typing import Any

MAX_BYTES = 20 * 1024 * 1024
_IP = re.compile(r"\b((?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3})\b")


# --------------------------------------------------------------------------------------------- Container
def _limited(data: bytes) -> bytes:
    if len(data) > MAX_BYTES:
        raise ValueError("Konfigurationsdatei zu groß")
    return data


def unpack(blob: bytes | str) -> dict[str, str]:
    """Rohdaten (Sicherungsdatei oder Antwort der Schnittstelle) → {dateiname: text}."""
    if isinstance(blob, str):
        s = blob.strip()
        if s.startswith("[General]") or "\n[General]" in s[:200]:
            return {"smart1.conf": s}
        try:
            blob = base64.b64decode(s, validate=True)
        except (ValueError, TypeError):
            return {"smart1.conf": s}
    data = _limited(bytes(blob))
    if data[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as g:
            data = g.read(MAX_BYTES + 1)
        _limited(data)
    elif len(data) > 6 and data[4] == 0x78:                    # qCompress: 4 Byte Länge + zlib
        try:
            data = _limited(zlib.decompressobj().decompress(data[4:], MAX_BYTES + 1))
        except zlib.error:
            pass
    elif data[:1] == b"\x78":
        try:
            data = _limited(zlib.decompressobj().decompress(data, MAX_BYTES + 1))
        except zlib.error:
            pass
    bio = io.BytesIO(data)
    if len(data) >= 512 and tarfile.is_tarfile(bio):
        bio.seek(0)
        out: dict[str, str] = {}
        with tarfile.open(fileobj=bio, mode="r:") as tar:
            for m in tar.getmembers():
                name = m.name.rsplit("/", 1)[-1]
                if not m.isfile() or not name.endswith(".conf") or m.size > MAX_BYTES:
                    continue
                f = tar.extractfile(m)
                if f is not None:
                    out[name] = f.read().decode("utf-8", errors="replace")
        if "smart1.conf" not in out:
            raise ValueError("Archiv enthält keine smart1.conf")
        return out
    text = data.decode("utf-8", errors="replace")
    if "[General]" not in text[:4096] and "ConfigVersion" not in text[:4096]:
        raise ValueError("Unbekanntes Dateiformat – keine smart1-Konfiguration")
    return {"smart1.conf": text}


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        v = v[1:-1]
        v = re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m[1], m[1]), v)
    return v


def parse_ini(text: str) -> dict[str, str]:
    """Qt-INI (QSettings) mit einer Sektion [General] → {schlüssel: wert}."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in ";#[" or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = _unquote(v)
    return out


def components(ini: dict[str, str]) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """→ ({"<typ>_<id>": {feld: wert, "_type": typ}}, globale schlüssel)."""
    comps: dict[str, dict[str, str]] = {}
    glob: dict[str, str] = {}
    for k, v in ini.items():
        m = re.fullmatch(r"([a-z]+)_(\d{3,})_(.+)", k)
        if m:
            c = comps.setdefault(f"{m[1]}_{m[2]}", {"_type": m[1]})
            c[m[3]] = v
        else:
            glob[k] = v
    return comps, glob


# --------------------------------------------------------------------------------------------- QDataStream
class _Reader:
    def __init__(self, data: bytes):
        self.d, self.p = data, 0

    def take(self, n: int) -> bytes:
        if self.p + n > len(self.d):
            raise ValueError("Daten zu kurz")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def u32(self) -> int:
        return struct.unpack(">I", self.take(4))[0]

    def string(self) -> str | None:
        n = self.u32()
        if n == 0xFFFFFFFF:
            return None
        if n > 1_000_000:
            raise ValueError("Zeichenkette zu lang")
        return self.take(n).decode("utf-16-be", errors="replace")

    def variant(self, depth: int = 0) -> Any:
        if depth > 20:
            raise ValueError("zu tief verschachtelt")
        typ = self.u32()
        self.take(1)                                    # is-null-Flag
        if typ == 1:
            return self.take(1) != b"\x00"
        if typ == 2:
            return struct.unpack(">i", self.take(4))[0]
        if typ == 3:
            return self.u32()
        if typ == 4:
            return struct.unpack(">q", self.take(8))[0]
        if typ == 5:
            return struct.unpack(">Q", self.take(8))[0]
        if typ == 6:
            return struct.unpack(">d", self.take(8))[0]
        if typ == 8:
            return self.map(depth + 1)
        if typ == 9:
            return [self.variant(depth + 1) for _ in range(self._count())]
        if typ == 10:
            return self.string()
        if typ == 11:
            return [self.string() for _ in range(self._count())]
        if typ == 12:                                   # QByteArray
            n = self.u32()
            return b"" if n == 0xFFFFFFFF else self.take(n).hex()
        raise ValueError(f"Datentyp {typ} nicht unterstützt")

    def _count(self) -> int:
        n = self.u32()
        if n > 100_000:
            raise ValueError("Liste zu lang")
        return n

    def map(self, depth: int = 0) -> dict:
        out = {}
        for _ in range(self._count()):
            k = self.string()
            out[k or ""] = self.variant(depth)
        return out


def decode_dynamic(hexdata: str) -> dict:
    """_DATA-Feld eines Dynamic-Modbus-Geräts (hex-kodierte QVariantMap) → dict."""
    data = bytes.fromhex(re.sub(r"\s+", "", hexdata or ""))
    return _Reader(data).map()


# --------------------------------------------------------------------------------------------- Zuordnung
def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _host(v: str | None) -> str | None:
    for m in _IP.finditer(str(v or "")):
        if not m[1].startswith(("127.", "0.", "255.")):
            return m[1]
    return None


def _slug(s: str, n: int = 32) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", str(s).lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")).strip("_")
    if not s or not s[0].isalpha():
        s = "p_" + s
    return s[:n].rstrip("_") or "p"


# Gerätetyp (Teilwort, groß) → (EMS-Treiber, Geräteart)
BATTERY_MAP = [("FRONIUS", "fronius_gen24", "hybrid"), ("MTEC", "solinteg_hybrid", "hybrid"),
               ("SOLINTEG", "solinteg_hybrid", "hybrid"), ("HUAWEI", "huawei_sun2000_hybrid", "hybrid"),
               ("SMA", "sma_hybrid", "hybrid"), ("GOODWE", "goodwe_et", "hybrid"), ("SOLAX", "solax_hybrid_g2", "hybrid"),
               ("DEYE", "deye_hybrid_3p", "hybrid"), ("SIGEN", "sigenergy", "hybrid"), ("KOSTAL", "kostal_plenticore", "hybrid"),
               ("VARTA", "varta", "hybrid"), ("SAX", "sax", "hybrid")]
METER_MAP = [("PAC2200", "siemens_pac2200"), ("JANITZA", "janitza_umg"), ("UMG", "janitza_umg"), ("SDM630", "eastron_sdm630"),
             ("SDM120", "eastron_sdm120"), ("EM300", "carlo_gavazzi_em300"), ("EM100", "carlo_gavazzi_em100"),
             ("DTSU666", "chint_dtsu666"), ("EM300", "bcontrol_em300")]
RIO_MAP = [("OHMPILOT", "fronius_ohmpilot", "heater"), ("ACTHOR", "mypv_acthor", "heater"), ("KEBA", "keba_p30", "wallbox"),
           ("GOE", "goe_http", "wallbox"), ("HEIDELBERG", "heidelberg", "wallbox"), ("SHELLY", "shelly_switch", "switch")]

# Regelungstyp des smart1 → entsprechender EMS-Logik-Baustein
REGULATION_MAP = {
    "ManualValue": "manual", "DigitalInput": "compare", "AnalogPIDRegulator": "pid", "Hysteresis": "threshold",
    "StartDelay": "delay_on", "StopDelay": "delay_off", "Link": "and", "WeekDayTimer": "timeplan", "TimePlan": "timeplan",
    "ProTimePlan": "timeplan", "Appliance": "appliance", "2StepHeating": "stages", "BinarySteps": "stages",
    "AverageBuilder": "average", "Calculation": "calc", "SetReset": "setreset", "Salmonellae": "legionella",
    "MinMax": "select", "ValueFiltering": "limit", "Convert_Analog": "scale", "FrequencyGenerator": "blink",
    "AutoManualSwitch": "automan", "RunTimeMonitoring": "runtime", "WHCounter": "counter", "DirectOut": "out_switch",
    "WriteValue": "out_value", "LoadControl": "surplus", "LoadManagement": "surplus", "S0Out": "out_switch",
}

_FC = {"0X01": "coil", "0X02": "discrete", "0X03": "holding", "0X04": "input"}
_UOM = {"c": "°C", "degc": "°C", "°c": "°C", "w": "W", "wh": "Wh", "kw": "kW", "kwh": "kWh", "v": "V", "a": "A", "%": "%", "hz": "Hz",
        "var": "var", "va": "VA"}


def _dtype(s: str) -> tuple[str, str | None]:
    """Datentyp des smart1 (z. B. IEEEFLOAT, SINT32, UINT16) → (EMS-Typ, Wortreihenfolge oder None)."""
    u = str(s or "").upper()
    wo = "little" if any(w in u for w in ("SWAP", "_LE", "LITTLE", "LSW")) else None
    if "BOOL" in u or u == "BIT":
        return "bool", None
    bits = 64 if "64" in u or "DOUBLE" in u else 32 if "32" in u or "FLOAT" in u else 16
    if "FLOAT" in u or "DOUBLE" in u or "REAL" in u:
        return ("f64" if bits == 64 else "f32"), wo
    signed = u.startswith("S") or (u.startswith("INT")) or "SIGNED" in u and "UNSIGNED" not in u
    return f"{'i' if signed else 'u'}{bits}", wo


def _uom(unit: str) -> str:
    u = re.sub(r"\s*\(.*\)", "", str(unit or "")).split("/")[0].strip()
    return _UOM.get(u.lower(), u)[:12]


def dynamic_profile(dev: dict, name: str) -> dict:
    """Dynamic-Modbus-Gerät → Eingaben für den Profil-Editor (eigenes Profil, nur lesen)."""
    st = dev.get("Settings") or {}
    unit = int(_num(st.get("DefaultUnitId")) or 1)
    points, keys = [], set()
    for k, it in (dev.get("ReadItems") or {}).items():
        if not isinstance(it, dict):
            continue
        fc = next((v for code, v in _FC.items() if code in str(it.get("function") or "").upper()), "holding")
        typ, wo = _dtype(it.get("data_type"))
        if fc in ("coil", "discrete"):
            typ = "bool"
        elif typ == "bool":
            typ = "u16"
        key = _slug(it.get("key") or k)
        while key in keys:
            key = key[:28] + f"_{len(keys)}"
        keys.add(key)
        addr = int(_num(it.get("reg")) or 0)
        pt = {"key": key, "addr": addr, "fc": fc, "type": typ, "label": str(it.get("description") or it.get("key") or k)[:60],
              "uom": _uom(it.get("unit"))}
        m = _num(it.get("multi"))
        if m not in (None, 1.0) and typ != "bool":
            pt["scale"] = m
        if wo:
            pt["word_order"] = wo
        uid = _num(it.get("optional_tcp_unit_id"))
        if uid is not None:
            pt["unit"] = int(uid)
        points.append(pt)
    # Werte für die Anlage erraten: Leistung/Ertrag eines Erzeugers
    values, kind = {}, "ems"
    for p in points:
        n = p["key"]
        if p["uom"] in ("W", "kW") and ("ac_power" in n or "pac" in n or n.endswith("_power")) and "pv_power" not in values:
            values["pv_power"] = n if p["uom"] == "W" else f"{n} * 1000"
        if p["uom"] in ("Wh", "kWh") and ("yield_total" in n or "energy_total" in n) and "energy_total_wh" not in values:
            values["energy_total_wh"] = n if p["uom"] == "Wh" else f"{n} * 1000"
    if "pv_power" in values:
        kind = "inverter"
        values["ac_power"] = values["pv_power"]
    return {"name": f"{name} (aus smart1)"[:80], "vendor": "smart1 Dynamic Modbus", "kind": kind, "unit_id": unit,
            "port": int(_num(st.get("Port")) or 502), "word_order": "big", "points": points, "values": values,
            "hint": "Aus der smart1-Konfiguration übernommen (frei definierte Modbus-Register). Nur lesen."}


def analyse(files: dict[str, str], existing: list[dict] | None = None) -> dict:
    """Konfiguration → Vorschläge. existing: vorhandene EMS-Geräte [{id, name, host, driver}]."""
    ini = parse_ini(files.get("smart1.conf", ""))
    comps, glob = components(ini)
    hw = parse_ini(files.get("hardware.conf", "")) if files.get("hardware.conf") else {}
    invdata = parse_ini(files.get("inverterdata.conf", "")) if files.get("inverterdata.conf") else {}
    existing = existing or []
    proposals: dict[str, dict] = {}        # Schlüssel: Host + Treiber
    unsupported: list[dict] = []
    counts: dict[str, int] = {}
    for c in comps.values():
        counts[c["_type"]] = counts.get(c["_type"], 0) + 1

    def on(c):
        return str(c.get("On", "on")).lower() != "off"

    def add(host, driver, kind, name, src, **extra):
        if not host:
            unsupported.append({"name": name, "type": src, "reason": "keine IP-Adresse in der Konfiguration (RS485, "
                                "intern oder per Seriennummer verbunden) – im Geräte-Assistenten suchen"})
            return None
        key = f"{host}|{driver}"
        p = proposals.get(key)
        if p is None:
            match = next((e for e in existing if e.get("host") == host and str(e.get("driver") or "").split("@")[0] == driver), None)
            p = proposals[key] = {"key": _slug(f"{driver}_{host}", 60), "name": name[:60], "source": src, "driver": driver,
                                  "kind": kind, "host": host, "config": {}, "notes": [], "exists": match and match.get("id"),
                                  "exists_name": match and match.get("name")}
        for k, v in extra.items():
            if k == "notes":
                p["notes"] += v
            elif k == "config":
                for ck, cv in v.items():
                    p["config"][ck] = {**p["config"].get(ck, {}), **cv} if isinstance(cv, dict) else cv
            else:
                p[k] = v
        return p

    # Speicher
    for cid, c in comps.items():
        if c["_type"] != "battery" or not c.get("Type"):
            continue
        typ = c["Type"].upper()
        hit = next((x for x in BATTERY_MAP if x[0] in typ), None)
        name = c.get("Name") or c["Type"]
        if not hit:
            unsupported.append({"name": name, "type": f"Speicher {c['Type']}", "reason": "kein passendes EMS-Profil – im Geräte-Assistenten suchen"})
            continue
        cap, pw = _num(c.get("Capacity")), _num(c.get("InverterPower"))
        bat = {k: v for k, v in {"capacity_wh": cap, "max_charge_w": pw, "max_discharge_w": pw,
                                  "min_soc": _num(c.get("BorderBottom")), "max_soc": _num(c.get("BorderTop"))}.items() if v is not None}
        notes = [f"Speicher {name}: {cap / 1000:.1f} kWh".replace(".", ",") if cap else f"Speicher {name}"]
        if pw:
            notes.append(f"Wechselrichter {pw / 1000:.1f} kW".replace(".", ","))
        if not on(c):
            notes.append("im smart1 ausgeschaltet")
        add(_host(c.get("InverterLocation")) or _host(c.get("BCULocation")), hit[1], hit[2], name, f"Speicher {c['Type']}",
            config={"battery": bat}, notes=notes)

    # PV-Wechselrichter und Modulfelder
    planes: dict[str, dict] = {}
    for i in range(1, int(_num(glob.get("ModulFields")) or 0) + 1):
        planes[str(i)] = {"field": i, "name": glob.get(f"Modulfield_{i}_desc") or f"Modulfeld {i}", "kwp": 0.0,
                          "tilt": _num(glob.get(f"Modulfield_{i}_Bias")) or 30.0,
                          "azimuth": _num(glob.get(f"Modulfield_{i}_Direction")) or 0.0, "inverters": []}
    inverters = []
    for k in glob:
        m = re.fullmatch(r"Inverter_B(\d+)_A(\d+)_Type", k)
        if not m:
            continue
        b, a = m[1], m[2]
        pre = f"Inverter_B{b}_A{a}_"
        strings = [(j, _num(glob.get(f"{pre}String_{j}_Capacity")) or 0.0, glob.get(f"{pre}String_{j}_Modulfield"))
                   for j in range(1, int(_num(glob.get(pre + "Strings")) or 0) + 1)]
        wp = _num(glob.get(pre + "Capacity")) or sum(s[1] for s in strings)
        ip = None
        for ik, iv in invdata.items():
            mm = re.fullmatch(r"(.+)_Address", ik)
            if mm and iv == a and invdata.get(f"{mm[1]}_Bus") == b:
                ip = _host(invdata.get(f"{mm[1]}_LastKnownIP"))
                break
        manu = str(glob.get(pre + "Manufactor") or "")
        model = glob.get(pre + "Type") or ""
        name = glob.get(pre + "desc") or model or f"Wechselrichter {b}/{a}"
        inv = {"name": name, "model": model, "bus": int(b), "address": int(a), "kwp": round(wp / 1000, 2),
               "rated_w": _num(glob.get(pre + "Inverter_Power")), "host": ip, "via": manu}
        inverters.append(inv)
        by_field: dict[str, float] = {}
        for _, cap, fld in strings:
            if fld:
                by_field[fld] = by_field.get(fld, 0.0) + cap
        if not by_field and glob.get(pre + "Modulfield"):
            by_field[glob[pre + "Modulfield"]] = wp
        for fld, cap in by_field.items():
            pl = planes.setdefault(fld, {"field": int(fld) if fld.isdigit() else 0, "name": f"Modulfeld {fld}", "kwp": 0.0,
                                         "tilt": 30.0, "azimuth": 0.0, "inverters": []})
            pl["kwp"] = round(pl["kwp"] + cap / 1000, 2)
            pl["inverters"].append(name)
        if "fronius" in manu.lower() or "fronius" in model.lower() or re.search(r"symo|primo|tauro|gen24", model, re.I):
            gen24 = bool(re.search(r"gen24|tauro", model, re.I))
            drv = "fronius_gen24" if gen24 else "fronius_symo"
            # Hybrid-WR, der schon als Speicher vorgeschlagen ist, nicht doppelt anlegen
            prev = next((p for p in proposals.values() if p["driver"] in ("fronius_gen24", "fronius_symo")
                         and (p["host"] == ip or (ip is None and gen24 and p["driver"] == "fronius_gen24"))), None)
            if prev is not None:
                ip = prev["host"]
            p = add(ip, prev["driver"] if prev else drv, prev["kind"] if prev else ("hybrid" if gen24 else "inverter"),
                    prev["name"] if prev else name, f"PV-Wechselrichter {model}",
                    notes=[f"PV {name}: {inv['kwp']:.2f} kWp".replace(".", ",")],
                    config={"rated_power_w": inv["rated_w"]} if inv["rated_w"] else {})
            inv["proposal"] = p and p["key"]
        elif ip:
            prev = next((p for p in proposals.values() if p["host"] == ip), None)
            if prev:
                prev["notes"].append(f"PV {name}: {inv['kwp']:.2f} kWp".replace(".", ","))
                inv["proposal"] = prev["key"]
    plane_list = [p for p in sorted(planes.values(), key=lambda x: x["field"]) if p["kwp"] > 0]

    # Zähler: Netzanschluss, wenn ein Einspeise-/Bezugszähler darauf verweist
    grid_refs = {m[1] for c in comps.values() if c["_type"] == "remotecounter"
                 for m in [re.match(r"rio:(riometer_\d+):(OVERPRODUCTION|USAGE)", str(c.get("Interface") or ""))] if m}
    for cid, c in comps.items():
        if c["_type"] not in ("riometer", "riommeter") or not (c.get("Type") or c.get("DeviceType")):
            continue
        typ = (c.get("DeviceType") or c.get("Type")).upper()
        name = c.get("Name") or typ
        hit = next((x for x in METER_MAP if x[0] in typ), None)
        if not hit:
            unsupported.append({"name": name, "type": f"Zähler {typ}", "reason": "kein passendes EMS-Profil"})
            continue
        uid = _num(str(c.get("AdditionalDeviceIDs") or "").split(",")[0])
        cfg: dict = {}
        if uid is not None and 0 < uid < 248:
            cfg["unit_id"] = int(uid)
        notes = []
        if cid in grid_refs:
            cfg["meter"] = {"role": "grid"}
            notes.append("misst im smart1 Einspeisung/Bezug → Netzanschlusspunkt")
        add(_host(c.get("Interface")), hit[1], "meter", name, f"Zähler {typ}", config=cfg, notes=notes)

    # Remote-IO: Heizstäbe, Wallboxen …, Dynamic Modbus → eigenes Profil
    for cid, c in comps.items():
        if c["_type"] != "remoteio" or not c.get("Type"):
            continue
        typ = c["Type"].upper()
        name = c.get("Name") or typ
        if typ == "DYNAMICMODBUS":
            try:
                dev = decode_dynamic(c.get("DATA") or "")
            except (ValueError, struct.error) as exc:
                unsupported.append({"name": name, "type": "Dynamic Modbus", "reason": f"Register nicht lesbar ({exc})"})
                continue
            st = dev.get("Settings") or {}
            host = _host(st.get("IP"))
            nm = dev.get("Name") or name
            if "opendtu" in nm.lower() or any("opendtu" in str(k).lower() for k in (dev.get("ReadItems") or {})):
                add(host, "opendtu_sunspec", "inverter", nm, "Dynamic Modbus (OpenDTU)",
                    config={"unit_id": int(_num(st.get("DefaultUnitId")) or 125)},
                    notes=["OpenDTU erkannt – fertiges EMS-Profil statt eigener Register"])
                continue
            prof = dynamic_profile(dev, nm)
            if not prof["points"]:
                unsupported.append({"name": nm, "type": "Dynamic Modbus", "reason": "keine Leseregister"})
                continue
            pid = "eigen_" + _slug(f"s1_{nm}", 40)
            p = add(host, pid, prof["kind"], nm, "Dynamic Modbus",
                    notes=[f"{len(prof['points'])} Register werden als eigenes Profil „{prof['name']}“ angelegt"],
                    config={"port": prof["port"], "unit_id": prof["unit_id"]})
            if p is not None:
                p["profile"] = {**prof, "id": pid}
                if dev.get("WriteItems"):
                    p["notes"].append(f"{len(dev['WriteItems'])} Schreibregister nicht übernommen (nur lesen)")
            continue
        hit = next((x for x in RIO_MAP if x[0] in typ), None)
        if not hit:
            unsupported.append({"name": name, "type": f"Remote-IO {c['Type']}", "reason": "kein passendes EMS-Profil"})
            continue
        cfg = {}
        acp = _num(c.get("ACPower"))
        if hit[2] == "heater" and acp:
            cfg["heater"] = {"max_power_w": acp}
        add(_host(c.get("Interface")), hit[1], hit[2], name, f"Remote-IO {c['Type']}", config=cfg)

    # Regelungen → Logik-Bausteine (Handwerte direkt, andere als Hinweis)
    regs = []
    for cid, c in comps.items():
        if c["_type"] != "regulation" or not c.get("Type"):
            continue
        t = c["Type"]
        r = {"id": cid, "name": c.get("Name") or t, "type": t, "block": REGULATION_MAP.get(t), "on": on(c)}
        if t == "ManualValue":
            v = _num(hw.get(f"{cid}_ManualValue"))
            r["value"] = v if v is not None else _num(c.get("Min")) or 0.0
            r["auto"] = True
        regs.append(r)

    mb_map = [x for x in str(glob.get("ModBusServer_LinearRegisterMap") or "").split(",") if "|" in x]
    for p in proposals.values():
        p["config"] = {"driver": p["driver"], "host": p["host"], "kind": p["kind"], "name": p["name"],
                       "control": {"active": False}, **p["config"]}
    return {"version": glob.get("ConfigVersion"), "counts": counts, "proposals": list(proposals.values()),
            "unsupported": unsupported, "planes": plane_list, "inverters": inverters, "regulations": regs,
            "modbus_server_registers": len(mb_map), "files": sorted(files)}
