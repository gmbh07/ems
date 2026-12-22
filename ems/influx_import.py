"""Historische Werte aus einer InfluxDB 2.x übernehmen (z. B. vom ioBroker-Adapter „influxdb“).

ioBroker schreibt je Datenpunkt eine Measurement mit der Objekt-ID (z. B. „fronius.0.powerflow.P_Grid“) und dem
Feld „value“. Zugeordnet werden Leistungen (W/kW – Netz, PV, Speicher, Verbrauch, Ladestand) und/oder Zählerstände
(Wh/kWh). Daraus entstehen:

- Verlauf: 5-Minuten-Mittelwerte (site:grid, site:pv, site:battery, site:home, site:soc) und Viertelstunden-Leistung
  für die Netzentgelte,
- Energie: Wh je Stunde (site:grid_import, …), aus Zählerständen oder – wo keiner zugeordnet ist – aus der Leistung.

ioBroker speichert meist nur Änderungen: ein Wert gilt bis zum nächsten, höchstens aber MAX_HOLD_S (danach Lücke,
z. B. wenn der Adapter nicht lief). Geschrieben wird über history_import.write_import – eigene Messungen des EMS
bleiben, der Import lässt sich rückgängig machen.
"""
from __future__ import annotations

import csv
import io
import json
import math
from collections import defaultdict
from datetime import datetime, timezone

import httpx

META_KEY = "influx_import"
SLOT = 300
MAX_HOLD_S = 3600            # so lange gilt der letzte Wert ohne neuen Eintrag
MAX_SPREAD_H = 48            # Zählerdifferenz über eine Lücke bis zu so vielen Stunden verteilen

# Zuordnung: Rolle → (Bezeichnung, Art, Einheiten)
ROLES = {
    "grid": ("Netzleistung (+ Bezug / − Einspeisung)", "power", ["W", "kW"]),
    "pv": ("PV-Leistung", "power", ["W", "kW"]),
    "battery": ("Speicherleistung (+ laden / − entladen)", "power", ["W", "kW"]),
    "home": ("Verbrauch (Leistung)", "power", ["W", "kW"]),
    "soc": ("Ladestand Speicher", "soc", ["%"]),
    "grid_import": ("Zähler Netzbezug", "counter", ["kWh", "Wh"]),
    "grid_export": ("Zähler Einspeisung", "counter", ["kWh", "Wh"]),
    "pv_total": ("Zähler PV-Erzeugung", "counter", ["kWh", "Wh"]),
    "home_total": ("Zähler Verbrauch", "counter", ["kWh", "Wh"]),
    "battery_charge": ("Zähler Speicher geladen", "counter", ["kWh", "Wh"]),
    "battery_discharge": ("Zähler Speicher entladen", "counter", ["kWh", "Wh"]),
}
COUNTER_KEY = {"grid_import": "grid_import", "grid_export": "grid_export", "pv_total": "pv", "home_total": "home",
               "battery_charge": "battery_charge", "battery_discharge": "battery_discharge"}
FACTOR = {"W": 1.0, "kW": 1000.0, "Wh": 1.0, "kWh": 1000.0, "%": 1.0}


# ---------------------------------------------------------------------------------------------- Einstellungen
# {"connections": [{"id", "name", "url", "org", "token"}],
#  "mapping": [{"conn", "bucket", "measurement", "role", "unit", "invert"}]}
def load_cfg(db) -> dict:
    raw = db.get_meta(META_KEY)
    try:
        cfg = json.loads(raw) if raw else {}
    except ValueError:
        cfg = {}
    if "connections" not in cfg:                       # alte Form: eine Verbindung mit einem Bucket
        conns, mapping = [], []
        if cfg.get("url"):
            conns.append({"id": "1", "name": "InfluxDB", "url": cfg["url"], "org": cfg.get("org", ""),
                          "token": cfg.get("token", "")})
            mapping = [{**m, "conn": "1", "bucket": cfg.get("bucket", "")} for m in cfg.get("mapping") or []]
        cfg = {"connections": conns, "mapping": mapping}
    cfg.setdefault("mapping", [])
    return cfg


def public_cfg(cfg: dict) -> dict:
    return {"connections": [{**{k: v for k, v in c.items() if k != "token"}, "token_set": bool(c.get("token"))}
                            for c in cfg["connections"]], "mapping": cfg["mapping"]}


def conn_of(cfg: dict, cid: str) -> dict:
    for c in cfg["connections"]:
        if c["id"] == str(cid):
            return c
    raise ValueError("Verbindung nicht gefunden")


def upsert_conn(cfg: dict, body: dict) -> dict:
    """Verbindung anlegen oder ändern; leerer Token = gespeicherten behalten."""
    cid = str(body.get("id") or "")
    cur = next((c for c in cfg["connections"] if c["id"] == cid), None) if cid else None
    if cur is None:
        ids = [int(c["id"]) for c in cfg["connections"] if str(c["id"]).isdigit()]
        cur = {"id": str(max(ids, default=0) + 1), "token": ""}
        cfg["connections"].append(cur)
    for k in ("name", "url", "org"):
        if k in body:
            cur[k] = str(body.get(k) or "").strip()[:300]
    if body.get("token"):
        cur["token"] = str(body["token"]).strip()[:500]
    cur["name"] = cur.get("name") or f"InfluxDB {cur['id']}"
    return cur


def clean_mapping(rows, conns=None) -> list[dict]:
    ids = {c["id"] for c in conns} if conns is not None else None
    out = []
    for r in rows or []:
        m, role = str(r.get("measurement") or "").strip(), str(r.get("role") or "")
        conn, bucket = str(r.get("conn") or ""), str(r.get("bucket") or "").strip()
        if not m or role not in ROLES or not conn or not bucket or (ids is not None and conn not in ids):
            continue
        units = ROLES[role][2]
        unit = r.get("unit") if r.get("unit") in units else units[0]
        out.append({"conn": conn, "bucket": bucket[:300], "measurement": m[:300], "role": role, "unit": unit,
                    "invert": bool(r.get("invert"))})
    return out


# ---------------------------------------------------------------------------------------------- Abfrage
def flux_str(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def flux_time(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_csv(text: str) -> list[dict]:
    """Annotiertes CSV der Flux-API → Zeilen als dict (mehrere Tabellen, Kopfzeile je Tabelle)."""
    out, head = [], None
    for row in csv.reader(io.StringIO(text)):
        if not row or not any(c.strip() for c in row):
            head = None
            continue
        if row[0].startswith("#"):
            head = None
            continue
        if head is None:
            head = row
            continue
        out.append(dict(zip(head, row)))
    return out


def _ts(v: str) -> float | None:
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


class InfluxClient:
    def __init__(self, cfg: dict, client: httpx.AsyncClient | None = None):
        url = str(cfg.get("url") or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError("Adresse der InfluxDB mit http:// oder https:// angeben, z. B. http://192.0.2.10:8086")
        if not cfg.get("org") or not cfg.get("token"):
            raise ValueError("Organisation und Token angeben")
        self.url, self.org, self.token = url, cfg["org"], cfg["token"]
        self._client = client

    async def query(self, flux: str) -> list[dict]:
        own = self._client is None
        c = self._client or httpx.AsyncClient(timeout=120)
        try:
            r = await c.post(f"{self.url}/api/v2/query", params={"org": self.org}, content=flux.encode(),
                             headers={"Authorization": f"Token {self.token}", "Accept": "application/csv",
                                      "Content-Type": "application/vnd.flux"})
        except httpx.HTTPError as exc:
            raise ValueError(f"InfluxDB nicht erreichbar: {exc}") from None
        finally:
            if own:
                await c.aclose()
        if r.status_code == 401:
            raise ValueError("InfluxDB: Token ungültig oder ohne Leserecht auf den Bucket")
        if r.status_code >= 400:
            try:
                msg = r.json().get("message") or r.text
            except ValueError:
                msg = r.text
            raise ValueError(f"InfluxDB: {str(msg)[:300]}")
        return parse_csv(r.text)

    async def buckets(self) -> list[str]:
        rows = await self.query("buckets()")
        return sorted({r["name"] for r in rows if r.get("name") and not r["name"].startswith("_")})

    async def measurements(self, bucket: str) -> list[str]:
        rows = await self.query('import "influxdata/influxdb/schema"\n'
                                f'schema.measurements(bucket: {flux_str(bucket)}, start: -30y)')
        return sorted({r["_value"] for r in rows if r.get("_value")})

    async def info(self, bucket: str, measurement: str) -> dict:
        """Erster und letzter Eintrag eines Datenpunkts (für die Vorschau)."""
        base = (f'from(bucket: {flux_str(bucket)}) |> range(start: -30y) '
                f'|> filter(fn: (r) => r._measurement == {flux_str(measurement)} and r._field == "value")')
        first = await self.query(base + ' |> first() |> keep(columns: ["_time", "_value"])')
        last = await self.query(base + ' |> last() |> keep(columns: ["_time", "_value"])')
        f, lst = (first[0] if first else {}), (last[0] if last else {})
        return {"measurement": measurement, "first": _ts(f.get("_time", "")), "last": _ts(lst.get("_time", "")),
                "last_value": lst.get("_value")}

    async def series(self, bucket: str, measurement: str, start: float, stop: float, every: str,
                     fn: str) -> list[tuple[float, float]]:
        flux = (f'from(bucket: {flux_str(bucket)})\n'
                f'  |> range(start: {flux_time(start)}, stop: {flux_time(stop)})\n'
                f'  |> filter(fn: (r) => r._measurement == {flux_str(measurement)} and r._field == "value")\n'
                f'  |> toFloat()\n'
                f'  |> aggregateWindow(every: {every}, fn: {fn}, createEmpty: false, timeSrc: "_start")\n'
                f'  |> keep(columns: ["_time", "_value"])')
        out = []
        for r in await self.query(flux):
            t, v = _ts(r.get("_time", "")), r.get("_value")
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if t is not None and math.isfinite(fv):
                out.append((t, fv))
        out.sort()
        return out


def month_chunks(start: float, stop: float) -> list[tuple[float, float]]:
    out, a = [], start
    while a < stop:
        d = datetime.fromtimestamp(a, timezone.utc)
        nxt = datetime(d.year + (d.month == 12), d.month % 12 + 1, 1, tzinfo=timezone.utc).timestamp()
        out.append((a, min(nxt, stop)))
        a = nxt
    return out


# ---------------------------------------------------------------------------------------------- Umrechnung
def hold_slots(points: list[tuple[float, float]], start: float, stop: float) -> dict[int, float]:
    """5-Minuten-Mittel → lückenlose Slots: ein Wert gilt bis zum nächsten, höchstens MAX_HOLD_S."""
    out: dict[int, float] = {}
    pts = [(int(t) // SLOT * SLOT, v) for t, v in points]
    for i, (t, v) in enumerate(pts):
        end = pts[i + 1][0] if i + 1 < len(pts) else int(stop)
        end = min(end, t + MAX_HOLD_S, int(stop))
        for s in range(t, max(end, t + SLOT), SLOT):
            if start <= s < stop:
                out[s] = v
    return out


def counter_hours(points: list[tuple[float, float]]) -> dict[int, float]:
    """Zählerstand (letzter Wert je Stunde) → Wh je Stunde; Rücksprünge (Zählertausch) werden ausgelassen."""
    out: dict[int, float] = defaultdict(float)
    pts = [(int(t) // 3600 * 3600, v) for t, v in points]
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        diff, hours = v1 - v0, (t1 - t0) // 3600
        if diff < 0 or hours < 1 or hours > MAX_SPREAD_H:
            continue
        for k in range(hours):                  # Zuwachs von t0..t1 gehört zu den Stunden t0+1h … t1
            out[t0 + 3600 * (k + 1)] += diff / hours
    return dict(out)


def combine(power: dict[str, dict[int, float]], soc: dict[int, float], counters: dict[str, dict[int, float]]):
    """→ (Stundenenergie je Schlüssel, Verlaufswerte je Schlüssel)."""
    from .gridfees import Q15_HOME, Q15_IMPORT
    grid, pv, bat, home = (power.get(k) for k in ("grid", "pv", "battery", "home"))
    if home is None and grid is not None and pv is not None:          # Verbrauch aus der Bilanz
        home = {s: max(0.0, grid[s] + pv.get(s, 0.0) - (bat or {}).get(s, 0.0)) for s in grid}
    fine: dict[str, dict[int, float]] = {}
    for key, vals in (("site:grid", grid), ("site:pv", pv), ("site:battery", bat), ("site:home", home), ("site:soc", soc)):
        if vals:
            fine[key] = {s: round(v, 1) for s, v in vals.items()}
    # Viertelstunden-Leistung für Netzentgelte (nur voll abgedeckte Viertelstunden)
    for key, vals, f in ((Q15_IMPORT, grid, lambda v: max(0.0, v)), (Q15_HOME, home, lambda v: v)):
        if not vals:
            continue
        q: dict[int, list[float]] = defaultdict(list)
        for s, v in vals.items():
            q[s // 900 * 900].append(f(v))
        fine[key] = {t: round(sum(x) / len(x) / 1000, 4) for t, x in q.items() if len(x) == 3}
    hours: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    wh = SLOT / 3600

    def add(k, vals, fn):
        for s, v in vals.items():
            hours[k][s // 3600 * 3600] += fn(v) * wh
    if grid:
        add("grid_import", grid, lambda v: max(0.0, v))
        add("grid_export", grid, lambda v: max(0.0, -v))
    if pv:
        add("pv", pv, lambda v: max(0.0, v))
    if bat:
        add("battery_charge", bat, lambda v: max(0.0, v))
        add("battery_discharge", bat, lambda v: max(0.0, -v))
    if home:
        add("home", home, lambda v: max(0.0, v))
    for k, vals in counters.items():                 # Zählerstände sind genauer als integrierte Leistung
        hours[k] = defaultdict(float, vals)
    if "home" not in counters and "pv" in counters and ("grid_import" in counters or "grid_export" in counters):
        c = counters
        hours["home"] = defaultdict(float, {t: max(0.0, c["pv"].get(t, 0) + c.get("grid_import", {}).get(t, 0)
                                                   - c.get("grid_export", {}).get(t, 0)
                                                   + c.get("battery_discharge", {}).get(t, 0)
                                                   - c.get("battery_charge", {}).get(t, 0)) for t in c["pv"]})
    return {k: dict(v) for k, v in hours.items() if v}, fine


async def collect(clients: dict[str, InfluxClient], mapping: list[dict], start: float, stop: float, progress=None):
    """Alle zugeordneten Datenpunkte (je Verbindung und Bucket) monatsweise abfragen und umrechnen."""
    power: dict[str, dict[int, float]] = {}
    soc: dict[int, float] = {}
    counters: dict[str, dict[int, float]] = {}
    chunks = month_chunks(start, stop)
    total, done = len(mapping) * len(chunks), 0
    for m in mapping:
        kind, f = ROLES[m["role"]][1], FACTOR[m["unit"]] * (-1 if m.get("invert") else 1)
        pts: list[tuple[float, float]] = []
        for a, b in chunks:
            every, fn = ("1h", "last") if kind == "counter" else ("5m", "mean")
            pts += await clients[m["conn"]].series(m["bucket"], m["measurement"], a, b, every, fn)
            done += 1
            if progress:
                progress(done, total, m["measurement"])
        pts = [(t, v * f) for t, v in pts]
        if kind == "counter":
            k = COUNTER_KEY[m["role"]]
            cur = counters.setdefault(k, {})
            for t, v in counter_hours(pts).items():
                cur[t] = cur.get(t, 0.0) + v
        elif kind == "soc":
            soc.update(hold_slots(pts, start, stop))
        else:
            cur = power.setdefault(m["role"], {})
            for s, v in hold_slots(pts, start, stop).items():  # mehrere Datenpunkte einer Rolle werden addiert
                cur[s] = cur.get(s, 0.0) + v
    return combine(power, soc, counters)
