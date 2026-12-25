"""Fahrzeuge, Ladekarten und Ladevorgänge.

* Kennungen (Ladekarten/RFID, Autocharge-Kennung des Fahrzeugs, eMAID aus ISO 15118 Plug & Charge, PIN …)
  werden einem Fahrzeug zugeordnet und können gesperrt oder befristet werden.
* Autorisierung über OCPP: „offen“ (jede Karte lädt, unbekannte werden zum Übernehmen gemerkt) oder
  „nur bekannte Karten“.
* Fahrzeugprofile überschreiben die Einstellungen der Wallbox, solange das Fahrzeug dort lädt: Priorität,
  Lademodus, Mindest-/Höchststrom, Phasen, Ziel-SOC (dann Stopp) und Mindest-SOC (bis dahin sofort laden).
  Erkannt wird das Fahrzeug über die Kennung, mit der an der Wallbox gestartet wurde, oder von Hand zugewiesen.
* Jeder Ladevorgang an jeder Wallbox wird protokolliert: Dauer, Energie, davon PV, Kosten, SOC, Kennung.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .app import EmsApp

log = logging.getLogger("ems.vehicles")
META = "vehicles"
SEEN_META = "vehicles_seen"
TOKEN_TYPES = {"rfid": "Ladekarte (RFID)", "autocharge": "Fahrzeugkennung (Autocharge)", "emaid": "Vertrags-ID (ISO 15118, eMAID)",
               "pin": "PIN / Code", "other": "Sonstige"}
MODES = (None, "off", "pv", "minpv", "now")

SCHEMA = """
CREATE TABLE IF NOT EXISTS charge_sessions(
  id INTEGER PRIMARY KEY, device_id TEXT, device_name TEXT, token TEXT, vehicle_id TEXT, vehicle_name TEXT,
  start_ts REAL, stop_ts REAL, energy_wh REAL DEFAULT 0, pv_wh REAL DEFAULT 0, cost REAL DEFAULT 0,
  max_power REAL DEFAULT 0, soc_start REAL, soc_end REAL, stop_reason TEXT, meter_start REAL, meter_last REAL);
CREATE INDEX IF NOT EXISTS charge_sessions_start ON charge_sessions(start_ts);
CREATE TABLE IF NOT EXISTS charge_hours(
  session_id INTEGER, bucket INTEGER, wh REAL, pv_wh REAL, PRIMARY KEY(session_id, bucket)) WITHOUT ROWID;
"""


def norm_token(t: Any) -> str:
    return re.sub(r"\s+", "", str(t or "")).upper()[:64]


def token_type(token: str, hint: str | None = None) -> str:
    """Art einer Kennung aus dem OCPP-Typ oder ihrer Form erraten."""
    h = str(hint or "").lower()
    if h in ("emaid",) or re.fullmatch(r"[A-Z]{2}-?[A-Z0-9]{3}-?[A-Z0-9]{9}-?[A-Z0-9]?", token or ""):
        return "emaid"
    if h in ("macaddress",) or (token or "").startswith("VID:"):
        return "autocharge"
    if h in ("keycode",):
        return "pin"
    if h in ("iso14443", "iso15693") or re.fullmatch(r"[0-9A-F]{8}|[0-9A-F]{14}|[0-9A-F]{20}", token or ""):
        return "rfid"
    return "other"


def session_cost(row: dict, hours: list[tuple[int, float, float]], price) -> float:
    """Kosten eines Ladevorgangs (€): Netzbezug zum Bezugspreis, PV-Strom zum entgangenen Einspeisetarif – je Stunde.
    Energie ohne Stundenwerte (Aufzeichnung vor deren Einführung) wird gleichmäßig auf die Zeit davor verteilt."""
    parts = list(hours)
    wh, pv = (max(0.0, (row[k] or 0.0) - sum(h[i] for h in hours)) for k, i in (("energy_wh", 1), ("pv_wh", 2)))
    if wh > 0.5:
        first = int(row["start_ts"]) // 3600 * 3600
        end = hours[0][0] if hours else row["stop_ts"] or row["start_ts"]
        slots = range(first, max(first + 1, int(end)), 3600)
        parts += [(t, wh / len(slots), min(pv, wh) / len(slots)) for t in slots]
    return sum((w - p) * (price("grid_import", t) or 0.0) + p * (price("grid_export", t) or 0.0)
               for t, w, p in parts) / 100000


class VehicleManager:
    def __init__(self, app: EmsApp):
        self.app = app
        self.db = app.db
        with self.db._lock:
            self.db._conn.executescript(SCHEMA)
        self.manual: dict[str, str] = {}           # Geräte-ID → Fahrzeug-ID (von Hand zugewiesen, bis abgesteckt)
        self.tokens: dict[str, str] = {}           # Geräte-ID → Kennung des laufenden Ladevorgangs (OCPP)
        self.open: dict[str, int] = {}             # Geräte-ID → laufender Ladevorgang
        self._last_meter: dict[str, float] = {}
        self._reason0: dict[str, str | None] = {}
        self.load()
        # nach einem Neustart offene Ladevorgänge abschließen
        self.db.execute("UPDATE charge_sessions SET stop_ts=COALESCE(stop_ts, ?), stop_reason=COALESCE(stop_reason, "
                        "'EMS neu gestartet') WHERE stop_ts IS NULL", (time.time(),))

    # ------------------------------------------------------------------ Konfiguration
    def load(self) -> None:
        try:
            data = json.loads(self.db.get_meta(META) or "{}")
        except ValueError:
            data = {}
        self.settings = {"auth_mode": "open", "learn": True, **(data.get("settings") or {})}
        self.vehicles: list[dict] = data.get("vehicles") or []
        self.cards: list[dict] = data.get("cards") or []
        try:
            self.seen: list[dict] = json.loads(self.db.get_meta(SEEN_META) or "[]")
        except ValueError:
            self.seen = []

    def config(self) -> dict:
        return {"settings": self.settings, "vehicles": self.vehicles, "cards": self.cards, "seen": self.seen,
                "token_types": TOKEN_TYPES}

    def validate(self, data: dict) -> dict:
        st = data.get("settings") or {}
        settings = {"auth_mode": "list" if st.get("auth_mode") == "list" else "open", "learn": bool(st.get("learn", True))}
        vehicles, vids = [], set()

        def num(v, lo, hi, name, integer=False):
            if v in (None, ""):
                return None
            try:
                x = float(str(v).replace(",", "."))
            except ValueError:
                raise ValueError(f"{name}: Zahl erwartet") from None
            if not lo <= x <= hi:
                raise ValueError(f"{name}: erlaubt {lo}–{hi}")
            return int(x) if integer else x

        for v in data.get("vehicles") or []:
            vid = str(v.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", vid) or vid in vids:
                raise ValueError("Fahrzeug: ungültige oder doppelte Kennung")
            vids.add(vid)
            name = str(v.get("name") or "").strip()[:40]
            if not name:
                raise ValueError("Fahrzeug: Namen angeben")
            mode = v.get("mode") or None
            if mode not in MODES:
                raise ValueError(f"{name}: Lademodus unbekannt")
            item = {"id": vid, "name": name, "plate": str(v.get("plate") or "").strip()[:16],
                    "color": str(v.get("color") or "")[:16], "mode": mode,
                    "priority": num(v.get("priority"), 0, 99, f"{name}: Priorität", True),
                    "min_current": num(v.get("min_current"), 5, 32, f"{name}: Mindeststrom"),
                    "max_current": num(v.get("max_current"), 6, 63, f"{name}: Höchststrom"),
                    "phases": num(v.get("phases"), 1, 3, f"{name}: Phasen", True),
                    "capacity_kwh": num(v.get("capacity_kwh"), 1, 300, f"{name}: Akkukapazität"),
                    "target_soc": num(v.get("target_soc"), 10, 100, f"{name}: Ziel-SOC"),
                    "min_soc": num(v.get("min_soc"), 0, 100, f"{name}: Mindest-SOC")}
            if item["phases"] not in (None, 1, 3):
                raise ValueError(f"{name}: Phasen 1 oder 3")
            if item["min_current"] and item["max_current"] and item["min_current"] > item["max_current"]:
                raise ValueError(f"{name}: Mindeststrom größer als Höchststrom")
            vehicles.append(item)
        cards, toks = [], set()
        for c in data.get("cards") or []:
            tok = norm_token(c.get("token"))
            if not tok:
                raise ValueError("Ladekarte: Kennung angeben")
            if tok in toks:
                raise ValueError(f"Kennung {tok} ist doppelt eingetragen")
            toks.add(tok)
            vt = c.get("vehicle_id") or None
            if vt and vt not in vids:
                vt = None
            valid_to = str(c.get("valid_to") or "").strip() or None
            if valid_to:
                try:
                    date.fromisoformat(valid_to)
                except ValueError:
                    raise ValueError(f"{tok}: Datum „gültig bis“ als JJJJ-MM-TT") from None
            typ = c.get("type") if c.get("type") in TOKEN_TYPES else token_type(tok)
            cards.append({"token": tok, "type": typ, "label": str(c.get("label") or "").strip()[:40], "vehicle_id": vt,
                          "allowed": bool(c.get("allowed", True)), "valid_to": valid_to})
        return {"settings": settings, "vehicles": vehicles, "cards": cards}

    def save(self, data: dict) -> dict:
        cfg = self.validate(data)
        self.db.set_meta(META, json.dumps(cfg))
        known = {c["token"] for c in cfg["cards"]}
        self.seen = [s for s in self.seen if s["token"] not in known]
        self.db.set_meta(SEEN_META, json.dumps(self.seen))
        self.load()
        return self.config()

    # ------------------------------------------------------------------ Kennungen
    def card(self, token: str) -> dict | None:
        t = norm_token(token)
        return next((c for c in self.cards if c["token"] == t), None)

    def vehicle(self, vid: str | None) -> dict | None:
        return next((v for v in self.vehicles if v["id"] == vid), None) if vid else None

    def authorize(self, token: str, hint: str | None = None, where: str = "") -> str:
        """OCPP-Autorisierung → Accepted / Blocked / Expired / Invalid."""
        t = norm_token(token)
        if t in ("", "EMS") or str(hint or "").lower() in ("central", "noauthorization"):
            return "Accepted"                           # eigene Fernstarts des EMS, Laden ohne Freigabe
        c = self.card(t)
        if c is not None:
            if not c["allowed"]:
                status = "Blocked"
            elif c.get("valid_to") and c["valid_to"] < date.today().isoformat():
                status = "Expired"
            else:
                status = "Accepted"
        else:
            status = "Accepted" if self.settings["auth_mode"] == "open" else "Invalid"
            if self.settings.get("learn", True):
                self._remember(t, token_type(t, hint), where, status)
        if status != "Accepted":
            self.app.alerts.event("warn", "Ladekarte abgewiesen", f"{t} an {where or 'Wallbox'}: "
                                  f"{ {'Blocked': 'gesperrt', 'Expired': 'abgelaufen', 'Invalid': 'unbekannt'}[status]}",
                                  None, notify=False)
        return status

    def _remember(self, token: str, typ: str, where: str, status: str) -> None:
        now = time.time()
        for s in self.seen:
            if s["token"] == token:
                s.update(last=now, count=s.get("count", 0) + 1, where=where, status=status)
                break
        else:
            self.seen.insert(0, {"token": token, "type": typ, "first": now, "last": now, "count": 1, "where": where,
                                 "status": status})
            self.seen = self.seen[:50]
        self.db.set_meta(SEEN_META, json.dumps(self.seen))

    def set_token(self, device_id: str, token: str | None) -> None:
        """Kennung, mit der an einer Wallbox gestartet wurde (OCPP-Transaktion)."""
        if token and norm_token(token) not in ("EMS", ""):
            self.tokens[device_id] = norm_token(token)
        elif token is None:
            self.tokens.pop(device_id, None)

    # ------------------------------------------------------------------ Zuordnung und Profil
    def assigned(self, device_id: str) -> tuple[dict | None, str | None]:
        """→ (Fahrzeug, Quelle "card"|"manual")."""
        if device_id in self.manual:
            return self.vehicle(self.manual[device_id]), "manual"
        tok = self.tokens.get(device_id)
        c = self.card(tok) if tok else None
        if c and c.get("vehicle_id"):
            return self.vehicle(c["vehicle_id"]), "card"
        return None, None

    def set_manual(self, device_id: str, vehicle_id: str | None) -> None:
        if vehicle_id:
            if not self.vehicle(vehicle_id):
                raise KeyError(vehicle_id)
            self.manual[device_id] = vehicle_id
        else:
            self.manual.pop(device_id, None)

    def overrides(self, device) -> tuple[dict, str | None]:
        """Einstellungen des erkannten Fahrzeugs für die Wallbox-Regelung → (Änderungen, Hinweis)."""
        v, _ = self.assigned(device.id)
        if not v:
            return {}, None
        upd: dict = {}
        for k in ("priority", "min_current", "max_current", "phases"):
            if v.get(k) is not None:
                upd[k] = v[k]
        if v.get("mode"):
            upd["mode"] = v["mode"]
        note = v["name"]
        soc = device.v("vehicle_soc")
        if soc is not None:
            if v.get("target_soc") is not None and soc >= v["target_soc"]:
                upd["mode"], note = "off", f"{v['name']}: Ziel-SOC {v['target_soc']:.0f} % erreicht"
            elif v.get("min_soc") is not None and soc < v["min_soc"]:
                upd["mode"], note = "now", f"{v['name']}: unter Mindest-SOC {v['min_soc']:.0f} % – lädt sofort"
        return upd, note

    # ------------------------------------------------------------------ Ladevorgänge
    def hook(self, ctrl, dt: float) -> None:
        """Nach jedem Regelzyklus: Ladevorgänge aller Wallboxen erfassen."""
        site = ctrl.site or {}
        now = time.time()
        for d in ctrl.devices:
            if d.kind != "wallbox":
                continue
            st = d.v("status") if d.state.online else None
            tok = getattr(d.driver, "id_token", None)
            if tok:
                self.tokens[d.id] = norm_token(tok)
            reason = getattr(d.driver, "stop_reason", None)
            if reason and d.id in self.open and reason != self._reason0.get(d.id):
                self.stop_reason(d.id, reason)
            plugged = st in (1, 2)
            sid = self.open.get(d.id)
            if not plugged:
                off_long = not d.state.online and now - (d.state.offline_since or now) > 600
                if sid is not None and (st in (0, 3, 4) or off_long):
                    self._close(d.id, "Wallbox offline" if off_long else "abgesteckt" if st == 0 else "beendet")
                if st == 0:
                    self.manual.pop(d.id, None)
                    self.tokens.pop(d.id, None)
                continue
            power = d.load_power or 0.0
            meter = d.v("energy_total_wh")
            soc = d.v("vehicle_soc")
            if sid is None:
                v, _ = self.assigned(d.id)
                cur = self.db.execute(
                    "INSERT INTO charge_sessions(device_id, device_name, token, vehicle_id, vehicle_name, start_ts, "
                    "soc_start, meter_start, meter_last) VALUES(?,?,?,?,?,?,?,?,?)",
                    (d.id, d.name, self.tokens.get(d.id), v and v["id"], v and v["name"], now, soc, meter, meter))
                self.open[d.id] = sid = cur.lastrowid
                self._reason0[d.id] = reason            # Stoppgrund des vorigen Ladevorgangs nicht übernehmen
                self._last_meter[d.id] = meter
                continue
            # Energie: Zählerstand der Wallbox, sonst Leistung × Zeit
            last = self._last_meter.get(d.id)
            if meter is not None and last is not None and 0 <= meter - last < 50000:
                delta = meter - last
            else:
                delta = power * dt / 3600.0
            if meter is not None:
                self._last_meter[d.id] = meter
            if delta <= 0 and power <= 0:
                self._refresh_vehicle(d.id, sid, soc)
                continue
            grid = site.get("grid_power")
            pv_share = 1.0 if grid is None or power <= 0 else max(0.0, min(1.0, 1.0 - max(0.0, grid) / power))
            pv_wh = delta * pv_share
            # Kosten entstehen erst bei der Abfrage (sessions): Tarife und Gutschriften kommen oft später
            self.db.execute("INSERT INTO charge_hours(session_id, bucket, wh, pv_wh) VALUES(?,?,?,?) ON CONFLICT(session_id, "
                            "bucket) DO UPDATE SET wh=wh+excluded.wh, pv_wh=pv_wh+excluded.pv_wh",
                            (sid, int(now) // 3600 * 3600, delta, pv_wh))
            self.db.execute("UPDATE charge_sessions SET energy_wh=energy_wh+?, pv_wh=pv_wh+?, "
                            "max_power=MAX(max_power, ?), soc_end=COALESCE(?, soc_end), meter_last=COALESCE(?, meter_last) "
                            "WHERE id=?", (delta, pv_wh, power, soc, meter, sid))
            self._refresh_vehicle(d.id, sid, soc)

    def _refresh_vehicle(self, device_id: str, sid: int, soc) -> None:
        """Wird das Fahrzeug erst während des Ladens erkannt (Karte, Zuweisung), im Protokoll nachtragen."""
        v, _ = self.assigned(device_id)
        tok = self.tokens.get(device_id)
        self.db.execute("UPDATE charge_sessions SET vehicle_id=COALESCE(?, vehicle_id), vehicle_name=COALESCE(?, vehicle_name), "
                        "token=COALESCE(token, ?), soc_start=COALESCE(soc_start, ?) WHERE id=?",
                        (v and v["id"], v and v["name"], tok, soc, sid))

    def _close(self, device_id: str, reason: str) -> None:
        sid = self.open.pop(device_id, None)
        self._last_meter.pop(device_id, None)
        if sid is None:
            return
        self.db.execute("UPDATE charge_sessions SET stop_ts=?, stop_reason=COALESCE(stop_reason, ?) WHERE id=?",
                        (time.time(), reason, sid))
        row = self.db.one("SELECT * FROM charge_sessions WHERE id=?", (sid,))
        if row and row["energy_wh"] < 1:               # nur angesteckt, nichts geladen: nicht aufheben
            self.db.execute("DELETE FROM charge_sessions WHERE id=?", (sid,))
            self.db.execute("DELETE FROM charge_hours WHERE session_id=?", (sid,))

    def stop_reason(self, device_id: str, reason: str | None) -> None:
        sid = self.open.get(device_id)
        if sid is not None and reason:
            self.db.execute("UPDATE charge_sessions SET stop_reason=? WHERE id=?", (str(reason)[:40], sid))

    def sessions(self, start: float | None = None, end: float | None = None, vehicle: str | None = None,
                 token: str | None = None, limit: int = 500) -> list[dict]:
        sql, args = "SELECT * FROM charge_sessions WHERE 1=1", []
        if start is not None:
            sql += " AND start_ts >= ?"
            args.append(start)
        if end is not None:
            sql += " AND start_ts < ?"
            args.append(end)
        if vehicle:
            sql += " AND vehicle_id = ?"
            args.append(vehicle)
        if token:
            sql += " AND token = ?"
            args.append(norm_token(token))
        sql += " ORDER BY start_ts DESC LIMIT ?"
        args.append(max(1, min(5000, limit)))
        rows = self.db.query(sql, args)
        hours: dict[int, list] = {}
        if rows:
            ids = [r["id"] for r in rows]
            for sid, *part in self.db.rows("SELECT session_id, bucket, wh, pv_wh FROM charge_hours WHERE session_id "
                                           "BETWEEN ? AND ? ORDER BY session_id, bucket", (min(ids), max(ids))):
                hours.setdefault(sid, []).append(tuple(part))
            price = self.app.charging_price(min(r["start_ts"] for r in rows),
                                            max(r["stop_ts"] or time.time() for r in rows))
        for r in rows:
            r["cost"] = session_cost(r, hours.get(r["id"], []), price)
            r["open"] = r["id"] in self.open.values()
            c = self.card(r["token"]) if r.get("token") else None
            r["card_label"] = c["label"] if c else None
        return rows

    def sessions_csv(self, rows: list[dict]) -> str:
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(["Beginn", "Ende", "Wallbox", "Fahrzeug", "Kennung", "Karte", "Energie kWh", "davon PV kWh",
                    "Kosten €", "max. Leistung kW", "SOC Beginn %", "SOC Ende %", "Grund"])

        def f(x, n=2):
            return "" if x is None else f"{x:.{n}f}".replace(".", ",")

        def ts(x):
            return datetime.fromtimestamp(x).strftime("%d.%m.%Y %H:%M") if x else ""
        for r in rows:
            w.writerow([ts(r["start_ts"]), ts(r["stop_ts"]), r["device_name"] or "", r["vehicle_name"] or "",
                        r["token"] or "", r.get("card_label") or "", f(r["energy_wh"] / 1000, 3), f(r["pv_wh"] / 1000, 3),
                        f(r["cost"]), f((r["max_power"] or 0) / 1000), f(r["soc_start"], 0), f(r["soc_end"], 0),
                        r["stop_reason"] or ""])
        return out.getvalue()

    def summary(self, rows: list[dict]) -> dict:
        by: dict[str, dict] = {}
        for r in rows:
            k = r["vehicle_name"] or (f"Karte {r['token']}" if r["token"] else "ohne Zuordnung")
            s = by.setdefault(k, {"name": k, "sessions": 0, "energy_wh": 0.0, "pv_wh": 0.0, "cost": 0.0})
            s["sessions"] += 1
            s["energy_wh"] += r["energy_wh"] or 0
            s["pv_wh"] += r["pv_wh"] or 0
            s["cost"] += r["cost"] or 0
        return {"by_vehicle": sorted(by.values(), key=lambda x: -x["energy_wh"])}
