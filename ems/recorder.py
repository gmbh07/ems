"""Langzeit-Aufzeichnung: Energie je Stunde und Messwert-Verläufe (5-Minuten-Mittel/Min/Max).

Schlüssel (key):
  site:grid_import  site:grid_export  site:pv  site:battery_charge  site:battery_discharge
  site:home  site:ev  site:heater  site:switch                      -> Energie (Wh je Stunde)
  dev:<series_id>:<pv|import|export|charge|discharge|in>             -> Energie je Gerät
  site:grid  site:pv  site:battery  site:home  site:soc               -> Verlauf
  dev:<series_id>:power  dev:<series_id>:m:<messwert>                 -> Verlauf je Gerät

Die series_id bleibt beim Ersetzen eines Geräts erhalten, gelöschte Geräte behalten ihre Daten.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from zoneinfo import ZoneInfo

from .db import Database
from .localday import LocalDays

log = logging.getLogger(__name__)

SLOT = 300                       # Verlaufsauflösung in s
FINE_SLOT = 30                   # feine Auflösung im Arbeitsspeicher (für kurze Zeiträume)
FINE_KEEP = 86400 // FINE_SLOT   # 24 h
DEFAULT_METRICS = ("temperature", "battery_soc")
# Zähler: Phasenströme/-leistungen und der höchste Phasenstrom (Lastmanagement, Tages-Min/Max)
METER_METRICS = ("current_l1", "current_l2", "current_l3", "power_l1", "power_l2", "power_l3")
STORAGE_METRICS = ("battery_power", "grid_power")     # Hybrid/Fremd-EMS: Speicher- und Netzleistung je Gerät
CLOCK_MIN = 1767225600           # 1.1.2026: eine frühere Uhrzeit ist sicher falsch
CLOCK_WAIT_S = 3600.0
FAILED_MAX = 20000               # so viele Verlaufswerte bei vollem Datenträger im Arbeitsspeicher behalten
MAX_GAP_S = 30.0                 # längere Lücken nicht integrieren (z. B. nach Neustart)

SITE_ENERGY = ("grid_import", "grid_export", "pv", "battery_charge", "battery_discharge",
               "home", "ev", "heater", "switch")
COST_KEYS = {k: f"site:cost_{k}" for k in ("import_cost", "export_revenue", "pv_savings", "without_pv")}


def _pos(v):
    return max(0.0, float(v)) if v is not None else 0.0


def _neg(v):
    return max(0.0, -float(v)) if v is not None else 0.0


class Recorder:
    def __init__(self, db: Database, history_days: int = 730):
        self.db = db
        self.history_days = history_days
        self._energy: dict[tuple[str, int], float] = defaultdict(float)
        # laufendes 5-Minuten-Intervall: key -> [summe, anzahl, min, max]; erst am Intervallende gespeichert
        self._acc: dict[str, list[float]] = {}
        self._slot_from = 0.0                      # erster Messwert im laufenden Intervall
        self._slot: int | None = None
        self._fine: dict[str, deque] = {}          # key -> (ts, avg, min, max) der letzten 24 h
        self._fine_acc: dict[str, list[float]] = {}
        self._fine_slot: int | None = None
        self._last_flush = time.monotonic()
        self._last_cleanup = 0.0
        self._failed: tuple[dict, list] = ({}, [])  # nicht gespeicherte Werte (Datenträger voll): nächster Versuch
        self._failed_lock = threading.Lock()
        # Uhr: vor dem letzten gespeicherten Messwert kann „jetzt“ nicht liegen (Start ohne Uhrenbaustein, noch kein NTP)
        self._floor = max([CLOCK_MIN, *(r[0] for k in ("site:pv", "site:grid", "site:battery") for r in
                                        db.rows("SELECT MAX(ts) FROM series WHERE key=?", (k,)) if r[0])])
        self._clock_since: float | None = None      # seit wann (monotonic) die Uhr nicht stimmen kann
        # Fortlaufende Zählerstände (Wh) je Schlüssel, z. B. für Home Assistant (total_increasing)
        self._totals: dict[str, float] = {
            r["key"]: r["wh"] for r in db.query("SELECT key, SUM(wh) AS wh FROM energy GROUP BY key")}

    # ------------------------------------------------------------------ Erfassung (jeder Regelzyklus)
    def hook(self, ctrl, dt: float) -> None:
        now = time.time()
        site = ctrl.site
        if not self._clock_ok(now):
            return
        # Erst aufzeichnen, wenn ein Gerät Werte liefert (frische Installation, alle offline: keine Nullreihen)
        if site.get("devices_online"):
            if 0 < dt <= MAX_GAP_S:
                self._integrate(ctrl, site, dt, now)
            self._sample(ctrl, site, now)
        if time.monotonic() - self._last_flush >= 60:
            self.flush_async()

    def _clock_ok(self, now: float) -> bool:
        """Falsche Uhrzeit nach dem Einschalten: nichts aufzeichnen, sonst landen die Werte in einem alten Zeitraum.
        Bleibt die Uhr so stehen, war eher der letzte Messwert falsch datiert – dann geht es nach einer Stunde weiter."""
        if now >= self._floor:
            if self._clock_since is not None:
                log.info("Uhrzeit stimmt wieder – Aufzeichnung läuft")
                self._clock_since = None
            return True
        if self._clock_since is None:
            self._clock_since = time.monotonic()
            log.warning("Uhrzeit liegt vor dem letzten Messwert – Aufzeichnung wartet auf die richtige Zeit (NTP)")
        if now >= CLOCK_MIN and time.monotonic() - self._clock_since > CLOCK_WAIT_S:
            log.warning("Uhrzeit bleibt so – Aufzeichnung läuft weiter")
            self._floor, self._clock_since = CLOCK_MIN, None
            return True
        return False

    def _add(self, key: str, watts: float, dt: float, hour: int) -> None:
        if watts > 0:
            wh = watts * dt / 3600.0
            self._energy[(key, hour)] += wh
            self._totals[key] = self._totals.get(key, 0.0) + wh

    def reset(self) -> None:
        """Ungespeicherte Werte verwerfen und Zählerstände neu aus der Datenbank laden (nach Löschungen)."""
        self._energy = defaultdict(float)
        self._failed = ({}, [])
        self._acc = {}
        self._totals = {r["key"]: r["wh"] for r in self.db.query("SELECT key, SUM(wh) AS wh FROM energy GROUP BY key")}

    def totals(self) -> dict[str, float]:
        """Zählerstände in Wh seit Beginn der Aufzeichnung (inkl. noch nicht gespeicherter Werte)."""
        return dict(self._totals)

    def _integrate(self, ctrl, site: dict, dt: float, now: float) -> None:
        hour = int(now // 3600) * 3600
        grid = site.get("grid_power")
        add = self._add
        if grid is not None:
            add("site:grid_import", _pos(grid), dt, hour)
            add("site:grid_export", _neg(grid), dt, hour)
            add("site:home", _pos(site.get("load_power")), dt, hour)
        add("site:pv", _pos(site.get("pv_power")), dt, hour)
        add("site:battery_charge", _pos(site.get("battery_power")), dt, hour)
        add("site:battery_discharge", _neg(site.get("battery_power")), dt, hour)
        add("site:ev", _pos(site.get("ev_power")), dt, hour)
        add("site:heater", _pos(site.get("heater_power")), dt, hour)
        add("site:switch", _pos(site.get("switch_power")), dt, hour)
        for d in ctrl.devices:
            if not d.state.online:
                continue
            p = f"dev:{d.series_id}:"
            k = d.kind
            if k in ("inverter", "hybrid", "ems"):
                pv = d.v("pv_power") if d.v("pv_power") is not None else d.v("ac_power")
                add(p + "pv", _pos(pv), dt, hour)
                if d.v("battery_power") is not None:
                    add(p + "charge", _pos(d.v("battery_power")), dt, hour)
                    add(p + "discharge", _neg(d.v("battery_power")), dt, hour)
            elif k == "meter":
                add(p + "import", _pos(d.meter_power), dt, hour)
                add(p + "export", _neg(d.meter_power), dt, hour)
            else:
                add(p + "in", d.load_power, dt, hour)

    def _sample(self, ctrl, site: dict, now: float) -> None:
        slot = int(now // SLOT) * SLOT
        if slot != self._slot:
            if self._slot is not None:
                self.flush_async(series=True)
            self._slot, self._slot_from = slot, now
        vals: dict[str, float] = {}
        for k, src in (("site:grid", "grid_power"), ("site:pv", "pv_power"), ("site:battery", "battery_power"),
                       ("site:home", "load_power"), ("site:soc", "battery_soc"), ("site:ev", "ev_power"),
                       ("site:heater", "heater_power")):
            if site.get(src) is not None:
                vals[k] = site[src]
        for d in ctrl.devices:
            if not d.state.online:
                continue
            p = f"dev:{d.series_id}:"
            main = {"meter": d.meter_power, "inverter": d.v("ac_power"), "hybrid": d.v("ac_power"),
                    "ems": d.v("ac_power")}.get(
                d.kind, d.load_power)
            if main is not None:
                vals[p + "power"] = main
            metrics = set(DEFAULT_METRICS) | {m for m, s in d.cfg.sensors.items() if s.record}
            if d.kind == "meter" or d.cfg.grid_meter:
                metrics |= set(METER_METRICS)
                cur = [d.v(f"current_l{i}") for i in (1, 2, 3)]
                cur = [c for c in cur if isinstance(c, (int, float))]
                if cur:
                    vals[p + "m:current_max"] = max(cur)
            if d.kind in ("hybrid", "ems"):
                metrics |= set(STORAGE_METRICS)
            metrics -= {m for m, s in d.cfg.sensors.items() if not s.record}
            for m in metrics:
                v = d.v(m)
                if v is None:
                    v = d.driver.last.get(m)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    vals[p + "m:" + m] = v
        fslot = int(now // FINE_SLOT) * FINE_SLOT
        if self._fine_slot is not None and fslot != self._fine_slot:
            for k, a in self._fine_acc.items():
                if a[1]:
                    self._fine.setdefault(k, deque(maxlen=FINE_KEEP)).append(
                        (self._fine_slot, a[0] / a[1], a[2], a[3]))
            self._fine_acc = {}
        self._fine_slot = fslot
        for k, v in vals.items():
            f = self._fine_acc.get(k)
            if f is None:
                self._fine_acc[k] = [float(v), 1, float(v), float(v)]
            else:
                f[0] += v; f[1] += 1; f[2] = min(f[2], v); f[3] = max(f[3], v)
        for k, v in vals.items():
            a = self._acc.get(k)
            v = float(v)
            if a is None:
                self._acc[k] = [v, 1, v, v]
            else:
                a[0] += v
                a[1] += 1
                a[2] = min(a[2], v)
                a[3] = max(a[3], v)

    # ------------------------------------------------------------------ Speichern
    def _take(self, with_series: bool):
        with self._failed_lock:
            (again, series), self._failed = self._failed, ({}, [])
        for k, wh in again.items():
            self._energy[k] += wh
        energy = [(k, b, wh) for (k, b), wh in self._energy.items()]
        self._energy = defaultdict(float)
        if with_series and self._slot is not None:
            # Anteil am Intervall, falls es davon schon Werte gibt (Neustart mitten im Intervall)
            end = min(time.time(), self._slot + SLOT)
            share = min(1.0, max(0.0, (end - self._slot_from) / max(1.0, end - self._slot)))
            series = series + [(k, self._slot, a[0] / a[1], a[2], a[3], share) for k, a in self._acc.items() if a[1]]
            self._acc = {}
        self._last_flush = time.monotonic()
        return energy, series

    def _write(self, energy, series) -> None:
        if energy:
            self.db.executemany(
                "INSERT INTO energy(key,bucket,wh) VALUES(?,?,?) "
                "ON CONFLICT(key,bucket) DO UPDATE SET wh = wh + excluded.wh", energy)
        if series:
            self.db.executemany(
                "INSERT INTO series(key,ts,avg,min,max) VALUES(?1,?2,?3,?4,?5) "
                "ON CONFLICT(key,ts) DO UPDATE SET avg=avg+(excluded.avg-avg)*?6, "
                "min=MIN(min,excluded.min), max=MAX(max,excluded.max)", series)

    def _cleanup(self) -> None:
        if abs(time.time() - self._last_cleanup) > 86400:
            self._last_cleanup = time.time()
            limit = time.time() - self.history_days * 86400
            # Viertelstunden-Bezug (Netzentgelt-Abrechnung) bleibt erhalten – klein und für Monatsvergleiche nötig
            for k in self.db.keys("series"):               # je Schlüssel über den Index statt die ganze Tabelle
                if not k.endswith("_q15"):
                    # höchstens eine Woche je Tag: Geht die Uhr falsch (weit in der Zukunft), bleibt der Verlauf erhalten
                    oldest = self.db.rows("SELECT MIN(ts) FROM series WHERE key=?", (k,))[0][0]
                    cutoff = min(limit, (oldest or 0) + 7 * 86400)
                    self.db.execute("DELETE FROM series WHERE key=? AND ts<?", (k, cutoff))

    def flush_async(self, series: bool = False) -> None:
        """Energie speichern (jede Minute); Verläufe nur, wenn das 5-Minuten-Intervall abgeschlossen ist."""
        energy, series = self._take(series)
        if not energy and not series:
            return
        try:
            self.db._pool.submit(self._safe_write, energy, series)
        except RuntimeError:
            self._safe_write(energy, series)

    async def save(self) -> None:
        """Bisherige Energie speichern und darauf warten (vor einer Auswertung), ohne die Regelung aufzuhalten."""
        await self.db.run(self._safe_write, *self._take(False))      # reiht sich hinter noch laufende Schreibvorgänge

    def _safe_write(self, energy, series) -> None:
        ok = True
        for e, s in ((energy, []), ([], series)):
            try:
                self._write(e, s)
            except Exception as exc:
                with self._failed_lock:              # beim nächsten Speichern erneut versuchen
                    old_e, old_s = self._failed
                    for k, b, wh in e:
                        old_e[(k, b)] = old_e.get((k, b), 0.0) + wh
                    self._failed = (old_e, (old_s + s)[-FAILED_MAX:])
                log.error("Aufzeichnung fehlgeschlagen: %s – wird nachgeholt", exc)
                ok = False
        try:
            if ok:
                self._cleanup()
        except Exception as exc:
            log.error("Alte Verläufe löschen fehlgeschlagen: %s", exc)

    def current(self, keys: list[str]) -> dict[str, tuple[int, float, float, float]]:
        """Noch nicht gespeicherter Mittelwert des laufenden Intervalls (für Live-Diagramme)."""
        if self._slot is None:
            return {}
        return {k: (self._slot, a[0] / a[1], a[2], a[3]) for k in keys if (a := self._acc.get(k)) and a[1]}

    def day_extremes(self, key: str, since: float) -> dict | None:
        """Minimum und Maximum eines Verlaufs seit `since` (z. B. Tagesbeginn), mit Zeitpunkt (5-Minuten-Intervall)."""
        rows = self.db.query("SELECT ts, min, max FROM series WHERE key=? AND ts>=?", (key, int(since)))
        if self._slot is not None and self._slot >= since and (a := self._acc.get(key)) and a[1]:
            rows.append({"ts": self._slot, "min": a[2], "max": a[3]})
        rows = [r for r in rows if r["min"] is not None and r["max"] is not None]
        if not rows:
            return None
        lo = min(rows, key=lambda r: r["min"])
        hi = max(rows, key=lambda r: r["max"])
        return {"min": lo["min"], "min_ts": lo["ts"], "max": hi["max"], "max_ts": hi["ts"]}

    def flush(self, series: bool = False) -> None:
        """Sofort speichern. Verläufe des laufenden Intervalls nur beim Beenden (series=True): Auswertungen ergänzen
        sie über current(), ein Zwischenspeichern würde den Mittelwert verfälschen."""
        energy, series = self._take(series)
        self._safe_write(energy, series)


# ====================================================================== Auswertung

    def fine(self, keys: list[str], start: float, end: float) -> dict | None:
        """Verläufe in 30-s-Auflösung aus dem Arbeitsspeicher (nur letzte 24 h); None, wenn nicht abgedeckt."""
        if self._fine_slot is None or start < time.time() - 86400:
            return None
        out = {}
        for k in keys:
            rows = [r for r in self._fine.get(k, ()) if start <= r[0] < end]
            a = self._fine_acc.get(k)
            if a and a[1] and start <= self._fine_slot < end:
                rows.append((self._fine_slot, a[0] / a[1], a[2], a[3]))
            out[k] = rows
        return out


def _local_labels(hours, group: str, tz: ZoneInfo) -> dict[int, str]:
    """Beschriftung des Abschnitts (Ortszeit) je Stunde: JJJJ, JJJJ-MM, JJJJ-MM-TT bzw. JJJJ-MM-TTThh:00."""
    if group == "hour":
        return {t: datetime.fromtimestamp(t, tz).strftime("%Y-%m-%dT%H:00") for t in hours}
    n = {"day": 10, "month": 7}.get(group, 4)
    day = LocalDays(tz)
    out: dict[int, str] = {}
    last, label = None, ""
    for t in sorted(hours):
        d = day(t)
        if d is not last:
            last, label = d, d.isoformat()[:n]
        out[t] = label
    return out


def energy_report(db: Database, start: float, end: float, group: str, tz_name: str, price=None,
                  devices: bool = True) -> dict:
    """Energiebilanz im Zeitraum, gruppiert nach Stunde/Tag/Monat/Jahr in lokaler Zeit.

    price(key, ts) -> ct/kWh: mit Preisfunktion zusätzlich Kosten, Einspeiseerlös und Ersparnis.
    devices=False: nur Anlagenwerte, ohne die einzelnen Geräte."""
    tz = ZoneInfo(tz_name)
    # je Schlüssel lesen: der Index (key, bucket) grenzt den Zeitraum so direkt ein
    first = int(start // 3600) * 3600
    data = {k: db.rows("SELECT bucket, wh FROM energy WHERE key=? AND bucket>=? AND bucket<?", (k, first, end))
            for k in db.keys("energy", "" if devices else "site:")}
    buckets: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    totals: dict[str, float] = defaultdict(float)
    hourly: dict[int, dict[str, float]] = defaultdict(dict)
    labels = _local_labels({t for rows in data.values() for t, _ in rows}, group, tz)
    for key, rows in data.items():
        if not rows:
            continue
        acc: dict[str, float] = defaultdict(float)
        for t, wh in rows:
            acc[labels[t]] += wh
        for b, wh in acc.items():
            buckets[b][key] = wh
        totals[key] = sum(acc.values())
        if price is not None and key.startswith("site:"):
            name = key[5:]
            for t, wh in rows:
                hourly[t][name] = wh
    money = None
    if price is not None:
        from .prices import costs
        per_hour, money = costs(hourly, price)
        for h, c in per_hour.items():
            bk = buckets[labels[h]]
            for k, v in c.items():
                bk[COST_KEYS[k]] += v

    names = db.series_names()
    site = {k: round(totals.get(f"site:{k}", 0.0), 1) for k in SITE_ENERGY}
    prod = site["pv"]
    cons = site["home"]
    self_used = max(0.0, prod - site["grid_export"] - site["battery_charge"]) + site["battery_discharge"]
    kpi = {
        # auf 0–100 % begrenzt: Bezug kann größer sein als der Verbrauch, wenn der Speicher bzw. Wechselrichter
        # selbst aus dem Netz zieht (Netzladung, Standby) – das zählt nicht zum Hausverbrauch
        "self_sufficiency": round(100 * min(1.0, max(0.0, 1 - site["grid_import"] / cons)), 1) if cons > 0 else None,
        "self_consumption": round(100 * min(1.0, max(0.0, 1 - site["grid_export"] / prod)), 1) if prod > 0 else None,
        "self_used_wh": round(self_used, 1),
    }
    devs: dict[str, dict] = {}
    for k, wh in totals.items():
        if not k.startswith("dev:"):
            continue
        _, sid, kind = k.split(":", 2)
        info = names.get(sid, {"name": sid, "kind": None, "deleted": True})
        e = devs.setdefault(sid, {"series_id": sid, "name": info["name"], "kind": info["kind"],
                                  "deleted": info["deleted"], "energy": {}})
        e["energy"][kind] = round(wh, 1)
    return {
        "group": group,
        "buckets": [{"t": b, **{k.split(":", 1)[1] if k.startswith("site:") else k: round(v, 4 if k.startswith("site:cost_") else 1)
                                for k, v in vals.items()}} for b, vals in sorted(buckets.items())],
        "site": site,
        "kpi": kpi,
        "costs": money,
        "devices": sorted(devs.values(), key=lambda d: (d["deleted"], d["name"] or "")),
    }


def history(db: Database, keys: list[str], start: float, end: float, max_points: int = 1500) -> dict:
    """Verläufe; bei langen Zeiträumen auf Stunden- bzw. Tageswerte verdichtet."""
    span = max(1.0, end - start)
    step = SLOT
    for s in (SLOT, 900, 3600, 3 * 3600, 86400):
        step = s
        if span / s <= max_points:
            break
    out = {}
    for k in keys:
        if step == SLOT:
            rows = db.rows("SELECT ts, avg, min, max FROM series WHERE key=? AND ts>=? AND ts<? ORDER BY ts",
                           (k, start, end))
        else:
            rows = db.rows(
                "SELECT (ts/?)*?, AVG(avg), MIN(min), MAX(max) FROM series "
                "WHERE key=? AND ts>=? AND ts<? GROUP BY ts/? ORDER BY 1", (step, step, k, start, end, step))
        t, avg, mn, mx = map(list, zip(*rows)) if rows else ([], [], [], [])
        out[k] = {"t": t, "avg": avg, "min": mn, "max": mx}
    return {"step": step, "series": out}
