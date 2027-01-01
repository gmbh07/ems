"""smart1-Portal (portal.smart1.eu): Anlagen, Zähler und 5-Minuten-Werte über die CSV-Export-API.

Zugang über einen API-Schlüssel, den der Benutzer im Portal unter „Konfiguration → Mein Profil“ erzeugt. Die
Schnittstelle liefert CSV mit „;“ als Trennzeichen und einer Kopfzeile. Das EMS liest nur:

  /plants                                   Anlagen des Schlüssels (DeviceId, Name …)
  /counters/{id}, /sensors/{id}, /inverters/{id}
  /data/csv/{id}/linear/month/detailed/{JJJJMM01}/{ids}   5-Minuten-Werte der Zähler (Leistung in W)

Zugeordnete Zähler (PV-Erzeugung, Bezug, Einspeisung …) werden zu Stundenenergie integriert und für Tage, an
denen das EMS selbst noch nicht gemessen hat, in die Energiestatistik übernommen. So zählen Jahre vor dem EMS
für Energie- und Wirtschaftlichkeitsauswertung mit. Eigene Messwerte des EMS werden nie überschrieben.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

BASE = "https://portal.smart1.eu/export"
META = "smart1."
ROLES = {
    "pv": "PV-Erzeugung",
    "grid_import": "Netzbezug",
    "grid_export": "Einspeisung / Überschuss",
    "home": "Hausverbrauch",
    "battery_charge": "Speicher laden",
    "battery_discharge": "Speicher entladen",
}
MAX_GAP_S = 900          # längere Lücken zählen höchstens 15 min (Datenlücken nicht hochrechnen)
FIRST_GAP_S = 300
NIGHT_H = (22, 23, 0, 1, 2, 3, 4)
PV_MISSING = 0.97        # smart1 meldet weniger als diesen Anteil der importierten Tagessumme → ihm fehlt ein Wechselrichter


class Smart1Error(RuntimeError):
    pass


def parse_csv(text: str) -> list[dict]:
    """CSV des Portals (Trennzeichen „;“, Kopfzeile, Leerzeilen möglich) in eine Liste von Zeilen."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return []
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=";", quotechar='"'))
    head = [h.strip() for h in rows[0]]
    if len(head) < 2:
        raise Smart1Error("Antwort des smart1-Portals ist keine CSV-Tabelle")
    return [{h: (r[i].strip() if i < len(r) else "") for i, h in enumerate(head)} for r in rows[1:]]


def _num(x) -> float | None:
    try:
        return float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return None


def guess_role(c: dict) -> str | None:
    """Rolle eines Zählers aus Name/Hardware raten (nur Vorschlag, der Benutzer kann ändern)."""
    if (c.get("Type") or "").lower() not in ("energy", ""):
        return None
    name = f"{c.get('Name', '')} {c.get('Hardware', '')}".lower()
    rules = (("pv_global", "pv"), ("pv-erzeug", "pv"), ("pv erzeug", "pv"), ("erzeugung", "pv"),
             ("überschuss", "grid_export"), ("ueberschuss", "grid_export"), ("einspeis", "grid_export"),
             ("bezug", "grid_import"), ("netzbezug", "grid_import"),
             ("entlad", "battery_discharge"), ("batterie lad", "battery_charge"), ("speicher lad", "battery_charge"),
             ("gesamtverbrauch", "home"), ("hausverbrauch", "home"))
    for key, role in rules:
        if key in name:
            return role
    return None


def counters_of(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        cid = r.get("Counter Id") or r.get("CounterId") or ""
        if not cid:
            continue
        out.append({"id": cid, "name": r.get("Name") or cid, "type": r.get("Type") or "",
                    "hardware": r.get("Hardware") or "", "on": (r.get("On") or "on") == "on",
                    "guess": guess_role(r)})
    return out


def hourly_wh(rows: list[dict], tz: ZoneInfo) -> dict[str, dict[int, float]]:
    """5-Minuten-Leistungswerte (W) je LinearId zu Wh je Stunde (Unix-Sekunden der vollen Stunde)."""
    per: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r in rows:
        lid, ts, v = r.get("LinearId"), r.get("Timestamp"), _num(r.get("Value1"))
        if not lid or not ts or v is None:
            continue
        try:
            t = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp()
        except ValueError:
            continue
        per[lid].append((t, v))
    out: dict[str, dict[int, float]] = {}
    for lid, pts in per.items():
        pts.sort()
        acc: dict[int, float] = defaultdict(float)
        prev = None
        for t, w in pts:
            dt = FIRST_GAP_S if prev is None else min(max(t - prev, 0.0), MAX_GAP_S)
            prev = t
            if w > 0 and dt > 0:
                acc[int(t // 3600) * 3600] += w * dt / 3600
        out[lid] = dict(acc)
    return out


def day_hours(d: date, tz: ZoneInfo) -> list[int]:
    a, b = (int(datetime(x.year, x.month, x.day, tzinfo=tz).timestamp()) for x in (d, d + timedelta(days=1)))
    return list(range(a, b, 3600))


def balance_ok(raw: dict[int, float], tz: ZoneInfo) -> bool:
    """Ist der aus PV, Bezug, Einspeisung (und Speicher) gerechnete Verbrauch eines Tages glaubhaft? Nachts kein Verbrauch:
    dem smart1 fehlt der Speicher. Deutlich negativ: ihm fehlt Erzeugung."""
    if sum(-w for w in raw.values() if w < 0) > max(2000.0, 0.1 * sum(w for w in raw.values() if w > 0)):
        return False
    if len(raw) < 12:                                       # nur ein Teil des Tages: nicht beurteilbar
        return True
    night = {h: 0.0 for h in NIGHT_H}
    for h, w in raw.items():
        hour = datetime.fromtimestamp(h, tz).hour
        if hour in night:
            night[hour] += w
    return sum(w < 1 for w in night.values()) < 2


class PortalClient:
    def __init__(self, http: httpx.AsyncClient, api_key: str, pause: float = 0.3):
        self.http, self.key, self.pause = http, api_key, pause

    async def _get(self, path: str) -> list[dict]:
        try:
            r = await self.http.get(f"{BASE}{path}", params={"apikey": self.key}, timeout=60)
        except httpx.HTTPError as e:
            raise Smart1Error(f"smart1-Portal nicht erreichbar ({type(e).__name__})") from None
        if r.status_code in (401, 403):
            raise Smart1Error("API-Schlüssel vom smart1-Portal abgelehnt – im Portal unter Konfiguration → "
                              "Mein Profil prüfen bzw. neu erzeugen und speichern.")
        if r.status_code >= 400:
            raise Smart1Error(f"smart1-Portal antwortet mit HTTP {r.status_code}")
        if "html" in r.headers.get("content-type", "").lower() or r.text.lstrip().startswith("<"):
            raise Smart1Error("API-Schlüssel ungültig oder Schnittstelle nicht verfügbar (HTML statt CSV)")
        if self.pause:
            await asyncio.sleep(self.pause)
        return parse_csv(r.text)

    async def plants(self) -> list[dict]:
        return [{"id": p.get("DeviceId"), "uid": p.get("DeviceUid"), "name": p.get("DeviceName") or p.get("DeviceUid")}
                for p in await self._get("/plants") if (p.get("DeviceId") or "").isdigit()]

    async def counters(self, plant: str) -> list[dict]:
        return counters_of(await self._get(f"/counters/{plant}"))

    async def inverters(self, plant: str) -> list[dict]:
        return await self._get(f"/inverters/{plant}")

    async def linear_month(self, plant: str, month: date, ids: list[str]) -> list[dict]:
        return await self._get(f"/data/csv/{plant}/linear/month/detailed/{month:%Y%m}01/{','.join(ids)}")


class Smart1Service:
    def __init__(self, db, tz_getter):
        self.db = db
        self._tz = tz_getter
        self.status = {"ok": None, "checked": None, "error": None, "imported_days": 0, "last_import": None}
        self.http_factory = lambda: httpx.AsyncClient()
        self.pause = 0.3
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ Speicher (meta)
    def _get(self, k, default=None):
        return self.db.get_meta(META + k, default)

    def _set(self, k, v):
        self.db.set_meta(META + k, "" if v is None else v)

    def _json(self, k, default):
        try:
            return json.loads(self._get(k) or "null") or default
        except ValueError:
            return default

    def info(self) -> dict:
        days = self._json("days", [])
        return {**self.status, "connected": bool(self._get("apikey")), "plants": self._json("plants", []),
                "plant": self._get("plant") or None, "counters": self._json("counters", []),
                "mapping": self._json("mapping", {}), "auto": self._get("auto", "1") == "1",
                "import_from": self._get("from") or None, "imported_days": len(days),
                "imported_range": [min(days), max(days)] if days else None, "roles": ROLES}

    # ------------------------------------------------------------------ Verbindung und Einstellungen
    async def connect(self, api_key: str) -> dict:
        key = (api_key or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key):
            raise Smart1Error("Bitte den API-Schlüssel aus dem smart1-Portal einfügen (Konfiguration → Mein Profil).")
        async with self.http_factory() as http:
            cl = PortalClient(http, key, self.pause)
            plants = await cl.plants()
            if not plants:
                raise Smart1Error("Zu diesem API-Schlüssel sind keine Anlagen freigegeben.")
            plant = self._get("plant")
            if plant not in {p["id"] for p in plants}:
                plant = plants[0]["id"]
            counters = await cl.counters(plant)
        self._set("apikey", key)
        self._set("plants", json.dumps(plants))
        self._apply_plant(plant, counters)
        self.status.update(ok=True, error=None, checked=time.time())
        return self.info()

    def _apply_plant(self, plant: str, counters: list[dict]) -> None:
        old = self._json("mapping", {}) if self._get("plant") == plant else {}
        ids = {c["id"] for c in counters}
        mapping = {k: v for k, v in old.items() if k in ids and v in ROLES}
        if not mapping:
            taken = set()
            for c in counters:
                if c["guess"] and c["guess"] not in taken:
                    mapping[c["id"]] = c["guess"]
                    taken.add(c["guess"])
        self._set("plant", plant)
        self._set("counters", json.dumps(counters))
        self._set("mapping", json.dumps(mapping))

    async def select_plant(self, plant: str) -> dict:
        key = self._get("apikey")
        if not key:
            raise Smart1Error("Nicht mit dem smart1-Portal verbunden")
        if plant not in {p["id"] for p in self._json("plants", [])}:
            raise Smart1Error("Unbekannte Anlage")
        async with self.http_factory() as http:
            counters = await PortalClient(http, key, self.pause).counters(plant)
        self._apply_plant(plant, counters)
        return self.info()

    def configure(self, mapping: dict | None = None, auto: bool | None = None, import_from: str | None = None) -> dict:
        if mapping is not None:
            ids = {c["id"] for c in self._json("counters", [])}
            # mehrere Zähler je Rolle werden addiert (z. B. zwei PV-Anlagen)
            clean = {str(k): str(v) for k, v in mapping.items() if str(k) in ids and v in ROLES}
            if clean != self._json("mapping", {}):
                self._set("refetch", "1")       # geänderte Zuordnung: alle übernommenen Tage neu holen
            self._set("mapping", json.dumps(clean))
        if auto is not None:
            self._set("auto", "1" if auto else "0")
        if import_from is not None:
            if import_from:
                try:
                    d = date.fromisoformat(import_from)
                except ValueError:
                    raise Smart1Error("Datum im Format JJJJ-MM-TT angeben") from None
                if d < date(2010, 1, 1) or d > date.today():
                    raise Smart1Error("Startdatum liegt außerhalb des möglichen Bereichs")
            self._set("from", import_from or None)
        return self.info()

    def disconnect(self) -> None:
        for k in ("apikey", "plants", "plant", "counters", "mapping"):
            self._set(k, None)
        self.status.update(ok=None, error=None)

    def remove_imported(self) -> int:
        """Übernommene smart1-Tage wieder aus der Energiestatistik löschen (eigene EMS-Messungen bleiben)."""
        days = self._json("days", [])
        tz = ZoneInfo(self._tz())
        _, fine, coarse = self._sources(tz, set(days))
        keep = fine | coarse                                # Werte aus Datei-Importen bleiben
        n = 0
        for d in days:
            a = datetime.fromisoformat(d).replace(tzinfo=tz).timestamp()
            b = (datetime.fromisoformat(d) + timedelta(days=1)).replace(tzinfo=tz).timestamp()
            rows = self.db.query("SELECT key, bucket FROM energy WHERE key LIKE 'site:%' AND bucket >= ? AND bucket < ?",
                                 (a, b))
            self.db.executemany("DELETE FROM energy WHERE key=? AND bucket=?",
                                [(r["key"], r["bucket"]) for r in rows if (r["key"], r["bucket"]) not in keep])
            n += 1
        self._set("days", None)
        return n

    # ------------------------------------------------------------------ Import
    def _sources(self, tz: ZoneInfo, imported: set[str]) -> tuple[set[str], set[tuple[str, int]], set[tuple[str, int]]]:
        """Herkunft der vorhandenen Stundenwerte:
        own    – Tage mit eigener Messung des EMS (weder aus einem Datei-Import noch aus smart1) → nie anfassen
        fine   – (Schlüssel, Stunde) aus Importen mit Viertelstunden-/Stundenwerten (z. B. Netzbetreiber) → behalten
        coarse – (Schlüssel, Stunde) aus Importen mit Tages-/Monatswerten (z. B. Solar.web) → smart1 ist genauer."""
        from .history_import import ensure_schema
        ensure_schema(self.db)
        interval = {}
        try:
            for r in self.db.query("SELECT id, info FROM imports"):
                interval[r["id"]] = (json.loads(r["info"] or "{}") or {}).get("interval_s") or 3600
            rows = self.db.query("SELECT import_id, key, ts FROM import_rows WHERE tbl='energy' AND key LIKE 'site:%'")
        except Exception:                                  # noqa: BLE001 – Import-Tabellen gibt es noch nicht
            rows = []
        fine, coarse = set(), set()
        for r in rows:
            (coarse if interval.get(r["import_id"], 3600) >= 86400 else fine).add((r["key"], r["ts"]))
        own = set()
        for r in self.db.query("SELECT key, bucket FROM energy WHERE key LIKE 'site:%'"):
            k = (r["key"], r["bucket"])
            if k not in fine and k not in coarse:
                own.add(datetime.fromtimestamp(r["bucket"], tz).date().isoformat())
        return own - imported, fine, coarse

    async def sync(self) -> dict:
        async with self._lock:
            st = self.status
            st["checked"] = time.time()
            key, plant = self._get("apikey"), self._get("plant")
            mapping = self._json("mapping", {})
            if not key or not plant:
                st.update(ok=False, error="Nicht mit dem smart1-Portal verbunden")
                return self.info()
            if not mapping:
                st.update(ok=False, error="Noch kein Zähler zugeordnet (PV-Erzeugung, Bezug, Einspeisung …)")
                return self.info()
            tz = ZoneInfo(self._tz())
            today = datetime.now(tz).date()
            imported = set(self._json("days", []))
            refetch = self._get("refetch") == "1"
            own, fine, coarse = self._sources(tz, imported)
            start = date.fromisoformat(self._get("from") or (today - timedelta(days=365)).isoformat())
            # nur Monate mit Tagen, die weder eigene Messung noch bereits vollständig übernommen sind
            months, m = [], start.replace(day=1)
            while m <= today:
                nxt = (m + timedelta(days=32)).replace(day=1)
                days = [m + timedelta(days=i) for i in range((nxt - m).days)]
                want = [d for d in days if start <= d < today and d.isoformat() not in own]
                recent = nxt > today - timedelta(days=3)            # jüngste Tage immer auffrischen
                if want and (recent or refetch or any(d.isoformat() not in imported for d in want)):
                    months.append(m)
                m = nxt
            written = 0
            st["kept"] = 0
            try:
                async with self.http_factory() as http:
                    cl = PortalClient(http, key, self.pause)
                    for m in months:
                        rows = await cl.linear_month(plant, m, sorted(mapping))
                        written += self._store(hourly_wh(rows, tz), mapping, tz, m, start, today, own, imported,
                                               fine, coarse)
            except Smart1Error as e:
                st.update(ok=False, error=str(e))
                log.warning("smart1: %s", e)
                return self.info()
            finally:
                self._set("days", json.dumps(sorted(imported)))
            self._set("refetch", None)
            st.update(ok=True, error=None, last_import=time.time(), written=written)
            log.info("smart1: %d Monate abgefragt, %d Stundenwerte übernommen", len(months), written)
            return self.info()

    def _store(self, hourly: dict[str, dict[int, float]], mapping: dict, tz: ZoneInfo, month: date,
               start: date, today: date, own: set[str], imported: set[str],
               fine: set | None = None, coarse: set | None = None) -> int:
        """Stundenwerte übernehmen: nicht an Tagen mit eigener Messung und nicht über Viertelstundenwerte eines
        Imports (fine); Werte aus Tages-Importen (coarse) werden ersetzt – deren Rückgängig-Protokoll für diese
        Stunden wird entfernt, damit ein späteres Rückgängig die smart1-Werte nicht löscht."""
        fine, coarse = fine or set(), coarse or set()
        by_role: dict[str, dict[int, float]] = {}
        for lid, role in mapping.items():                   # gleiche Rolle: Zähler addieren
            acc = by_role.setdefault(role, {})
            for h, wh in hourly.get(lid, {}).items():
                acc[h] = acc.get(h, 0.0) + wh

        def wanted(d: date) -> bool:
            return d.replace(day=1) == month and start <= d < today and d.isoformat() not in own
        rows, days = [], self._check_days(by_role, tz, coarse, wanted)
        for role, vals in by_role.items():
            for h, wh in vals.items():
                d = datetime.fromtimestamp(h, tz).date()
                if not wanted(d):
                    continue
                if (f"site:{role}", h) in fine:
                    continue
                rows.append((f"site:{role}", h, round(wh, 3)))
                days.add(d.isoformat())
        took = [(k, h) for k, h, _ in rows if (k, h) in coarse]
        if took:
            self.db.executemany("DELETE FROM import_rows WHERE tbl='energy' AND key=? AND ts=?", took)
            coarse.difference_update(took)
        if rows:
            self.db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?) "
                                "ON CONFLICT(key,bucket) DO UPDATE SET wh = excluded.wh", rows)
        imported |= days
        return len(rows)

    def _check_days(self, by_role: dict[str, dict[int, float]], tz: ZoneInfo, coarse: set, wanted) -> set[str]:
        """Verbrauch aus der Bilanz ergänzen und dabei Tage erkennen, für die der smart1 nicht alles kennt (Speicher oder
        Wechselrichter erst später angelegt). Dort bleiben die Tageswerte eines Datei-Imports; gibt es keine, wird der
        Verbrauch des ganzen Tages gleichmäßig verteilt, statt ihn den falschen Stunden zuzurechnen.
        Liefert die Tage, an denen Tageswerte bleiben (gelten trotzdem als übernommen)."""
        days = defaultdict(set)
        for vals in by_role.values():
            for h in vals:
                if wanted(d := datetime.fromtimestamp(h, tz).date()):
                    days[d].add(h)
        derived = "home" not in by_role and {"pv", "grid_import", "grid_export"} <= by_role.keys()
        home: dict[int, float] = {}
        kept: set[str] = set()
        for d, hours in days.items():
            span = day_hours(d, tz)
            have = {k: {r["bucket"]: r["wh"] for r in self.db.query(
                "SELECT bucket, wh FROM energy WHERE key=? AND bucket>=? AND bucket<=?", (k, span[0], span[-1]))
                if (k, r["bucket"]) in coarse} for k in ("site:pv", "site:home")} if coarse else {}
            full = {k.split(":")[1]: v for k, v in have.items() if len(v) >= len(span) - 1}     # ganzer Tag importiert
            pv = {h: by_role["pv"][h] for h in hours if h in by_role.get("pv", {})}
            low = "pv" in full and sum(pv.values()) < PV_MISSING * sum(full["pv"].values())
            if low:
                for h in pv:
                    del by_role["pv"][h]
                pv = full["pv"]
                kept.add(d.isoformat())
            if not derived:
                continue

            def g(r, h):
                return by_role[r].get(h, 0.0) if r in by_role else 0.0
            raw = {h: (pv.get(h, 0.0) if not low else 0.0) + g("grid_import", h) - g("grid_export", h)
                   + g("battery_discharge", h) - g("battery_charge", h) for h in hours}
            if not low and balance_ok(raw, tz):
                home.update({h: max(0.0, w) for h, w in raw.items()})
            elif "home" in full:
                kept.add(d.isoformat())
            elif (total := sum(raw.values()) + (sum(pv.values()) if low else 0.0)) > 0:
                home.update(dict.fromkeys(span, total / len(span)))
        if derived:
            by_role["home"] = home
        if kept:
            self.status["kept"] = self.status.get("kept", 0) + len(kept)
            log.info("smart1: %d Tage im Monat unvollständig, Tageswerte aus dem Datei-Import bleiben", len(kept))
        return kept

    async def run(self):
        await asyncio.sleep(120)
        while True:
            if self._get("apikey") and self._get("auto", "1") == "1":
                try:
                    await self.sync()
                except Exception:                       # pragma: no cover
                    log.exception("smart1: Abgleich fehlgeschlagen")
            await asyncio.sleep(6 * 3600)
