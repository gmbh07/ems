"""Modbus-Scanner: Register eines Geräts absuchen und daraus ein eigenes Geräteprofil erstellen.

Der Scanner liest nur (FC 1–4). Er fragt Adressbereiche blockweise ab; meldet das Gerät für einen Block
„ungültige Adresse“, wird der Block geteilt, um die vorhandenen Register einzugrenzen. Antwortet eine
Unit-ID mehrfach gar nicht, wird sie übersprungen.

Eigene Profile liegen als YAML im Verzeichnis „profiles“ neben der Datenbank (bleibt bei Updates erhalten)
und tragen das Präfix „eigen_“, damit sie mitgelieferte Profile nie überdecken.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

import yaml

from . import expr
from .drivers.base import CANONICAL
from .drivers.profile_driver import PROFILE_DIR, _cache, find_profile, load_profile
from .modbus import REG_COUNT, ModbusConnection

log = logging.getLogger(__name__)

FCS = ("holding", "input", "coil", "discrete")
BIT_FCS = ("coil", "discrete")
MAX_ADDRESSES = 300_000          # Adressen × Unit-IDs je Suchlauf
MAX_RESULTS = 20_000
MAX_UNITS = 32
CUSTOM_PREFIX = "eigen_"
KINDS = ("inverter", "hybrid", "ems", "meter", "wallbox", "heater", "switch", "heatpump")
POINT_TYPES = (*REG_COUNT.keys(), "str", "bool")
_RESERVED = {"value", "true", "false", "none", "and", "or", "not", "if", "else", "in", "is"}


def parse_units(text: str) -> list[int]:
    """„1, 3-5, 247“ → [1, 3, 4, 5, 247]."""
    out: list[int] = []
    for part in re.split(r"[,\s;]+", str(text or "").strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,3})(?:-(\d{1,3}))?", part)
        if not m:
            raise ValueError(f"Unit-ID „{part}“ ungültig (Beispiel: 1, 3-5, 247)")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if not (0 <= a <= 255 and 0 <= b <= 255 and a <= b):
            raise ValueError("Unit-IDs müssen zwischen 0 und 255 liegen")
        out.extend(u for u in range(a, b + 1) if u not in out)
    if not out:
        raise ValueError("Mindestens eine Unit-ID angeben")
    if len(out) > MAX_UNITS:
        raise ValueError(f"Höchstens {MAX_UNITS} Unit-IDs je Suchlauf")
    return out


def _illegal(exc: Exception) -> bool:
    """Antwortet das Gerät mit einer Modbus-Ausnahme (ungültige Adresse/Funktion)? Gateway-Fehler zählen nicht."""
    s = str(exc)
    if "Exception Response" not in s and "ExceptionResponse" not in s:
        return False
    m = re.search(r"exception_code=(\d+)", s) or re.search(r"Exception Response\(\d+,\s*\d+,\s*(\w+)\)", s)
    code = m.group(1) if m else ""
    # 10/11 = Gateway: Ziel nicht erreichbar / keine Antwort → Unit fehlt, kein Adressfehler
    return code not in ("10", "11") and "Gateway" not in code


class ModbusScanner:
    def __init__(self, shared_conn=None):
        # shared_conn(host, port) -> ModbusConnection | None: Verbindung eines laufenden Geräts mitbenutzen
        # (viele Geräte erlauben nur eine Modbus-Verbindung)
        self.shared_conn = shared_conn or (lambda host, port: None)
        self.profile_dirs: list[str] = []
        self.running = False
        self.phase = ""
        self.progress = 0.0
        self.error: str | None = None
        self.params: dict = {}
        self.started = 0.0
        self.finished = 0.0
        self.requests = 0
        self.log: list[str] = []
        self.identified: list[dict] = []
        self.values: dict[tuple[int, str, int], int] = {}
        self.first: dict[tuple[int, str, int], int] = {}
        self.changes: dict[tuple[int, str, int], int] = {}
        self.refreshes = 0
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------ Status
    def status(self) -> dict:
        return {"running": self.running, "phase": self.phase, "progress": round(self.progress, 3),
                "error": self.error, "params": self.params, "started": self.started, "finished": self.finished,
                "requests": self.requests, "found": len(self.values), "log": self.log[-30:],
                "identified": self.identified, "refreshes": self.refreshes}

    def results(self) -> list[dict]:
        out = []
        for (unit, fc, addr), v in sorted(self.values.items(), key=lambda kv: (kv[0][0], FCS.index(kv[0][1]), kv[0][2])):
            out.append({"unit": unit, "fc": fc, "addr": addr, "value": v, "first": self.first.get((unit, fc, addr), v),
                        "changes": self.changes.get((unit, fc, addr), 0)})
        return out

    def _note(self, msg: str) -> None:
        self.log.append(time.strftime("%H:%M:%S ") + msg)
        del self.log[:-200]

    def cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    # ------------------------------------------------------------------ Start
    def start(self, req: dict, profile_dirs: list[str] | None = None) -> None:
        if self.running:
            raise RuntimeError("Ein Suchlauf läuft bereits")
        host = str(req.get("host") or "").strip()
        if not host or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", host):
            raise ValueError("IP-Adresse oder Hostname angeben")
        port = int(req.get("port") or 502)
        if not 1 <= port <= 65535:
            raise ValueError("Port ungültig")
        units = parse_units(req.get("units", "1"))
        ranges = []
        for r in req.get("ranges") or []:
            fc = str(r.get("fc") or "holding")
            if fc not in FCS:
                raise ValueError(f"Registerart „{fc}“ unbekannt")
            a, b = int(r.get("start", 0)), int(r.get("end", 0))
            if not (0 <= a <= b <= 65535):
                raise ValueError("Adressbereich muss zwischen 0 und 65535 liegen (von ≤ bis)")
            ranges.append({"fc": fc, "start": a, "end": b})
        if not ranges:
            raise ValueError("Mindestens einen Adressbereich angeben")
        total = sum(r["end"] - r["start"] + 1 for r in ranges) * len(units)
        if total > MAX_ADDRESSES:
            raise ValueError(f"Zu viele Adressen ({total:,}); höchstens {MAX_ADDRESSES:,} je Suchlauf "
                             "(Bereiche oder Unit-IDs verkleinern)".replace(",", "."))
        block = max(1, min(125, int(req.get("block") or 32)))
        params = {"host": host, "port": port, "units": units, "ranges": ranges, "block": block,
                  "thorough": bool(req.get("thorough", True)), "identify": bool(req.get("identify", True)),
                  "delay_ms": max(0, min(5000, int(req.get("delay_ms") or 0))),
                  "timeout_s": max(0.3, min(10.0, float(req.get("timeout_s") or 1.5)))}
        loop = asyncio.get_running_loop()
        self.profile_dirs = list(profile_dirs or [])
        self.running, self.progress, self.error, self.params = True, 0.0, None, params
        self.values, self.first, self.changes, self.identified, self.log = {}, {}, {}, [], []
        self.requests, self.refreshes, self.started, self.finished = 0, 0, time.time(), 0.0
        self._task = loop.create_task(self._job(self._scan, params))

    def refresh(self) -> None:
        """Gefundene Register erneut lesen – zeigt, welche Werte sich ändern (Messwerte)."""
        if self.running:
            raise RuntimeError("Ein Suchlauf läuft bereits")
        if not self.values:
            raise ValueError("Noch keine Register gefunden")
        loop = asyncio.get_running_loop()
        self.running, self.progress, self.error = True, 0.0, None
        self._task = loop.create_task(self._job(self._refresh, self.params))

    async def _job(self, fn, params: dict) -> None:
        shared = self.shared_conn(params["host"], params["port"])
        conn = shared or ModbusConnection(params["host"], params["port"], params["timeout_s"],
                                          params["delay_ms"] / 1000)
        try:
            await fn(conn, params)
        except asyncio.CancelledError:
            self._note("Abgebrochen")
        except Exception as exc:
            log.exception("Modbus-Scan fehlgeschlagen")
            self.error = str(exc)
            self._note(f"Fehler: {exc}")
        finally:
            if shared is None:
                await conn.close()
            self.running, self.progress, self.phase, self.finished = False, 1.0, "", time.time()

    async def _read(self, conn, fc: str, addr: int, n: int, unit: int, delay: float) -> list[int]:
        self.requests += 1
        try:
            if fc in BIT_FCS:
                return [int(b) for b in await conn.read_bits(addr, n, unit, fc)]
            return await conn.read(addr, n, unit, fc)
        finally:
            if delay and conn is not None and not getattr(conn, "request_delay", 0):
                await asyncio.sleep(delay)

    # ------------------------------------------------------------------ Suchlauf
    async def _scan(self, conn, p: dict) -> None:
        if p["identify"]:
            self.phase = "Bekannte Geräte erkennen"
            await self._identify(conn, p)
        total = sum(r["end"] - r["start"] + 1 for r in p["ranges"]) * len(p["units"])
        done = 0
        delay = p["delay_ms"] / 1000
        for unit in p["units"]:
            fails = 0
            dead = False
            for r in p["ranges"]:
                size = r["end"] - r["start"] + 1
                if dead:
                    done += size
                    continue
                self.phase = f"Unit {unit} · {r['fc']} {r['start']}–{r['end']}"
                bsize = p["block"] * (16 if r["fc"] in BIT_FCS else 1)
                bsize = min(bsize, 2000 if r["fc"] in BIT_FCS else 125)
                addr = r["start"]
                while addr <= r["end"]:
                    n = min(bsize, r["end"] - addr + 1)
                    try:
                        await self._probe(conn, r["fc"], addr, n, unit, p["thorough"], delay)
                        fails = 0
                    except _NoAnswer as exc:
                        fails += 1
                        if fails >= 3:
                            self._note(f"Unit {unit}: keine Antwort ({exc}) – übersprungen")
                            dead = True
                            done += r["end"] - addr + 1
                            break
                    done += n
                    addr += n
                    self.progress = done / total
                    if len(self.values) >= MAX_RESULTS:
                        self._note(f"Höchstzahl von {MAX_RESULTS} Registern erreicht – Suche beendet")
                        return
                if dead:
                    continue
            if not dead:
                found = sum(1 for k in self.values if k[0] == unit)
                self._note(f"Unit {unit}: {found} Register gefunden")
        self._note(f"Fertig: {len(self.values)} Register, {self.requests} Anfragen")

    async def _probe(self, conn, fc: str, addr: int, n: int, unit: int, thorough: bool, delay: float) -> None:
        try:
            regs = await self._read(conn, fc, addr, n, unit, delay)
        except Exception as exc:
            if not _illegal(exc):
                raise _NoAnswer(str(exc).split(": ", 1)[-1][:120]) from None
            limit = 1 if thorough else 8
            if n <= limit:
                return
            half = n // 2
            await self._probe(conn, fc, addr, half, unit, thorough, delay)
            await self._probe(conn, fc, addr + half, n - half, unit, thorough, delay)
            return
        for i, v in enumerate(regs[:n]):
            key = (unit, fc, addr + i)
            self.values[key] = int(v)
            self.first.setdefault(key, int(v))

    async def _identify(self, conn, p: dict) -> None:
        from .discovery import Discovery
        d = Discovery(self.profile_dirs)
        try:
            await d._modbus(p["host"], p["port"], conn=conn)
        except Exception as exc:
            self._note(f"Erkennung: {exc}")
        self.identified = [r for r in d.results if r.get("driver")]
        for r in self.identified:
            self._note(f"Erkannt: {r['name']} (Unit {r['unit_id']})")
        if not self.identified:
            self._note("Kein bekanntes Gerät erkannt")

    async def _refresh(self, conn, p: dict) -> None:
        self.phase = "Werte neu lesen"
        delay = p["delay_ms"] / 1000
        runs: list[tuple[int, str, int, int]] = []
        for (unit, fc, addr) in sorted(self.values, key=lambda k: (k[0], FCS.index(k[1]), k[2])):
            limit = 125 if fc not in BIT_FCS else 2000
            if runs and runs[-1][0] == unit and runs[-1][1] == fc and runs[-1][2] + runs[-1][3] == addr \
                    and runs[-1][3] < min(limit, p["block"] * (16 if fc in BIT_FCS else 1)):
                u, f, a, n = runs[-1]
                runs[-1] = (u, f, a, n + 1)
            else:
                runs.append((unit, fc, addr, 1))
        changed = 0
        for i, (unit, fc, addr, n) in enumerate(runs):
            try:
                regs = await self._read(conn, fc, addr, n, unit, delay)
            except Exception:
                regs = []
                for k in range(n):        # Block geht nicht mehr am Stück: einzeln versuchen
                    try:
                        regs += await self._read(conn, fc, addr + k, 1, unit, delay)
                    except Exception:
                        regs.append(None)
            for k, v in enumerate(regs[:n]):
                key = (unit, fc, addr + k)
                if v is None:
                    continue
                if int(v) != self.values.get(key):
                    self.changes[key] = self.changes.get(key, 0) + 1
                    changed += 1
                self.values[key] = int(v)
            self.progress = (i + 1) / len(runs)
        self.refreshes += 1
        self._note(f"Neu gelesen: {changed} Register geändert")


class _NoAnswer(Exception):
    pass


# ---------------------------------------------------------------------- eigene Profile
def custom_dir(database: str) -> Path:
    if database == ":memory:":
        import tempfile
        return Path(tempfile.gettempdir()) / "ems-eigene-profile"
    return Path(database).expanduser().resolve().parent / "profiles"


def _slug(text: str) -> str:
    t = str(text or "").lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")[:40]


def list_custom(directory: Path) -> list[dict]:
    out = []
    for p in sorted(directory.glob(f"{CUSTOM_PREFIX}*.yaml")):
        try:
            prof = load_profile(p)
        except Exception as exc:
            out.append({"id": p.stem, "name": p.stem, "error": str(exc)})
            continue
        out.append({"id": p.stem, "name": prof.get("name", p.stem), "vendor": prof.get("vendor", ""),
                    "kind": prof.get("kind"), "points": len(prof.get("points") or {}),
                    "values": sorted((prof.get("values") or {}).keys()), "modified": p.stat().st_mtime})
    return out


def get_profile(pid: str, extra_dirs: list[str]) -> dict:
    if not re.fullmatch(r"[a-z0-9_]{1,64}", pid or ""):
        raise FileNotFoundError(pid)
    path = find_profile(pid, extra_dirs)
    prof = load_profile(path)
    return {"id": pid, "custom": pid.startswith(CUSTOM_PREFIX) and path.parent != PROFILE_DIR, **prof}


def build_profile(body: dict) -> tuple[str, dict]:
    """Eingaben aus dem Profil-Editor prüfen und in ein Profil (YAML-Struktur) umwandeln."""
    name = str(body.get("name") or "").strip()
    if not name:
        raise ValueError("Profilname angeben")
    pid = str(body.get("id") or "").strip() or CUSTOM_PREFIX + _slug(name)
    if not pid.startswith(CUSTOM_PREFIX):
        pid = CUSTOM_PREFIX + _slug(pid)
    if not re.fullmatch(r"eigen_[a-z0-9_]{1,40}", pid):
        raise ValueError("Profilname muss Buchstaben oder Ziffern enthalten")
    kind = str(body.get("kind") or "")
    if kind not in KINDS:
        raise ValueError("Geräteart wählen")
    wo = "little" if body.get("word_order") == "little" else "big"
    defaults = {"unit_id": int(body.get("unit_id") if body.get("unit_id") not in (None, "") else 1),
                "port": int(body.get("port") or 502), "word_order": wo}
    if not 0 <= defaults["unit_id"] <= 255 or not 1 <= defaults["port"] <= 65535:
        raise ValueError("Unit-ID oder Port ungültig")
    if body.get("request_delay_ms"):
        defaults["request_delay_ms"] = max(0, min(5000, int(body["request_delay_ms"])))
    points: dict[str, dict] = {}
    for pt in body.get("points") or []:
        key = str(pt.get("key") or "").strip()
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key) or key in _RESERVED or key in expr._FUNCS:
            raise ValueError(f"Kurzname „{key}“ ungültig: Kleinbuchstaben, Ziffern und _ (beginnt mit Buchstabe)")
        if key in points:
            raise ValueError(f"Kurzname „{key}“ doppelt")
        fc = str(pt.get("fc") or "holding")
        if fc not in FCS:
            raise ValueError(f"{key}: Registerart unbekannt")
        typ = "bool" if fc in BIT_FCS else str(pt.get("type") or "u16")
        if typ not in POINT_TYPES or (typ == "bool" and fc not in BIT_FCS):
            raise ValueError(f"{key}: Datentyp „{typ}“ unbekannt")
        addr = int(pt.get("addr"))
        cnt = max(1, min(64, int(pt.get("count") or 8))) if typ == "str" else 1
        if not 0 <= addr <= 65535 - (cnt if typ == "str" else REG_COUNT.get(typ, 1)) + 1:
            raise ValueError(f"{key}: Adresse ungültig")
        d: dict = {"addr": addr, "type": typ}
        if fc != "holding":
            d["fc"] = fc
        if typ == "str":
            d["count"] = cnt
        scale = pt.get("scale")
        if scale not in (None, "", 1, 1.0, "1"):
            d["scale"] = float(str(scale).replace(",", "."))
        if pt.get("word_order") in ("big", "little") and pt["word_order"] != wo and typ in REG_COUNT \
                and REG_COUNT[typ] > 1:
            d["word_order"] = pt["word_order"]
        if pt.get("unit") not in (None, "") and int(pt["unit"]) != defaults["unit_id"]:
            d["unit"] = int(pt["unit"])
        label = str(pt.get("label") or "").strip()[:60]
        if label:
            d["label"] = label
        uom = str(pt.get("uom") or "").strip()[:12]
        if uom:
            d["uom"] = uom
        d["optional"] = True                  # ein fehlendes Register legt nicht das ganze Gerät lahm
        points[key] = d
    if not points:
        raise ValueError("Mindestens einen Datenpunkt anlegen")
    values: dict[str, str] = {}
    for k, v in (body.get("values") or {}).items():
        v = str(v or "").strip()
        if not v:
            continue
        if k not in CANONICAL:
            raise ValueError(f"Wert „{k}“ unbekannt")
        try:
            expr.validate(v)
        except Exception as exc:
            raise ValueError(f"{k}: Ausdruck „{v}“ ungültig ({exc})") from None
        names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", v)) - set(expr._FUNCS) - _RESERVED
        unknown = sorted(n for n in names if n not in points)
        if unknown:
            raise ValueError(f"{k}: unbekannter Datenpunkt {', '.join(unknown)}")
        values[k] = v
    prof = {"name": name[:80], "vendor": (str(body.get("vendor") or "").strip() or "Eigenes Profil")[:40],
            "kind": kind, "verified": False, "custom": True,
            "hint": (str(body.get("hint") or "").strip() or "Eigenes Profil aus dem Modbus-Scanner (nur lesen).")[:400],
            "defaults": defaults, "points": points, "values": values}
    return pid, prof


def save_profile(directory: Path, pid: str, prof: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{pid}.yaml"
    tmp = path.with_suffix(".tmp")
    text = "# Eigenes Geräteprofil (Modbus-Scanner)\n" + yaml.safe_dump(prof, allow_unicode=True, sort_keys=False)
    tmp.write_text(text, encoding="utf-8")
    _cache.pop(str(tmp), None)
    try:
        from .drivers.profile_driver import ProfileDriver
        ProfileDriver(None, defaults_unit(prof), {}, load_profile(tmp))   # Profil muss ladbar sein
    except Exception:
        tmp.unlink(missing_ok=True)
        _cache.pop(str(tmp), None)
        raise
    _cache.pop(str(tmp), None)
    tmp.replace(path)
    _cache.pop(str(path), None)
    return path


def defaults_unit(prof: dict) -> int:
    return int((prof.get("defaults") or {}).get("unit_id", 1))


def delete_profile(directory: Path, pid: str) -> None:
    if not re.fullmatch(r"eigen_[a-z0-9_]{1,40}", pid or ""):
        raise FileNotFoundError(pid)
    path = directory / f"{pid}.yaml"
    if not path.exists():
        raise FileNotFoundError(pid)
    path.unlink()
    _cache.pop(str(path), None)
