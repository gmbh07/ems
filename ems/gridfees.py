"""Netzentgelte für den Strombezug (Österreich, Netzebene 7) nach der neuen Systematik ab 2027.

Grundlage: Systemnutzungsentgelte-Grundsatzverordnung (SNE-G-V, BGBl. II Nr. 299/2026) und die jährliche
Tarifverordnung (SNE-T-V 2027). Je Netzbereich gelten:

* Neue Systematik („Leistungspreis für alle“): Monatsleistungspreis auf den höchsten Viertelstunden-Mittelwert des
  Bezugs im Kalendermonat, zweistufig (bis 10 kW / darüber), mindestens 2 kW; Arbeitspreis je kWh mit
  Nieder-Arbeitspreis im Sommer 10–16 Uhr (SNAP, April–September) und im Winter 23–5 Uhr (WiNAP, Oktober–März);
  dazu das Netzverlustentgelt je kWh.
* Übergangszeitraum (je Netzbereich unterschiedlich lang, spätestens bis 30.06.2028): nicht leistungsgemessene
  Kunden zahlen statt des Leistungspreises eine Pauschale je Zählpunkt, leistungsgemessene einen einheitlichen
  Monatsleistungspreis je kW.

Die Tariftabelle liegt in ems/data/netzentgelte.json und wird (abschaltbar) täglich aus dem Projekt aktualisiert,
damit neue Werte (z. B. die endgültige Tarifverordnung) ohne Update ankommen. Eigene Werte überschreiben sie.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .localday import LocalDays
from .websec import CappedClient

log = logging.getLogger(__name__)

BUILTIN = Path(__file__).parent / "data" / "netzentgelte.json"
DATA_URL = "https://raw.githubusercontent.com/gmbh07/ems/main/ems/data/netzentgelte.json"
META = "gridfees_table"
Q15_IMPORT = "site:import_q15"     # Viertelstunden-Mittelwert Netzbezug (kW)
Q15_HOME = "site:home_q15"         # Viertelstunden-Mittelwert Verbrauch (kW) – „ohne PV und Speicher“

# Netzbereiche mit eigenen Stadtnetzen (Postleitzahlen der Städte)
CITY_AREAS = {
    "graz": {"8010", "8020", "8036", "8041", "8042", "8043", "8044", "8045", "8046", "8047", "8051", "8052", "8053",
             "8054", "8055"},
    "linz": {"4020", "4030", "4040"},
    "innsbruck": {"6020", "6080"},
    "klagenfurt": {"9020", "9061", "9073"},
    "kleinwalsertal": {"6991", "6992", "6993"},
}


def area_from_postcode(plz: str | None) -> tuple[str | None, str]:
    """Netzbereich aus der Postleitzahl (Näherung nach Bundesland; Grenzgebiete bitte prüfen) → (Schlüssel, Hinweis)."""
    plz = re.sub(r"\D", "", str(plz or ""))[:4]
    if len(plz) != 4:
        return None, "keine gültige österreichische Postleitzahl"
    for area, codes in CITY_AREAS.items():
        if plz in codes:
            return area, "Stadtnetz"
    n = int(plz)
    hint = "nach Postleitzahl ermittelt – bitte prüfen, der Netzbetreiber steht auf der Netzrechnung"
    if 1000 <= n <= 1999:
        return "wien", hint
    if 2421 <= n <= 2491 or 7000 <= n <= 7999:
        return "burgenland", hint
    if 2000 <= n <= 3999 or 4300 <= n <= 4392:
        return "niederoesterreich", hint
    if 4000 <= n <= 4999 or 5120 <= n <= 5283:
        return "oberoesterreich", hint
    if 5000 <= n <= 5999:
        return "salzburg", hint
    if 6700 <= n <= 6999:
        return "vorarlberg", hint
    if 6000 <= n <= 6699 or 9900 <= n <= 9999:
        return "tirol", hint
    if 8000 <= n <= 8999:
        return "steiermark", hint
    if 9000 <= n <= 9899:
        return "kaernten", hint
    return None, "Postleitzahl keinem Netzbereich zuordenbar"


def postcode_from_address(text: str | None) -> str | None:
    m = re.search(r"(?<!\d)(?:A-|AT-)?(\d{4})(?!\d)", str(text or ""))
    return m.group(1) if m else None


def valid_table(data) -> bool:
    try:
        return (isinstance(data, dict) and isinstance(data["areas"], dict) and data["areas"]
                and all({"final", "transition", "loss", "name"} <= set(a) for a in data["areas"].values()))
    except (KeyError, TypeError):
        return False


def low_tariff(dt: datetime, table: dict) -> bool:
    """SNAP (Sommer 10–16 Uhr) oder WiNAP (Winter 23–5 Uhr)?"""
    for k in ("snap", "winap"):
        w = table.get(k) or {}
        if dt.month not in w.get("months", []):
            continue
        a, b = int(w.get("from", 0)), int(w.get("to", 0))
        if (a <= dt.hour < b) if a < b else (dt.hour >= a or dt.hour < b):
            return True
    return False


class GridFeeService:
    def __init__(self, db, cfg_fn, tz_fn):
        self.db = db
        self.cfg_fn = cfg_fn
        self.tz_fn = tz_fn
        self.builtin = json.loads(BUILTIN.read_text(encoding="utf-8"))
        self.checked: float | None = None
        self.error: str | None = None
        self._day_cache: dict[date, dict | None] = {}       # Werte je Tag, gültig für _day_for
        self._day_for: tuple = (None, None, None)
        self._local = LocalDays("UTC")
        self._table: dict | None = None            # zwischengespeicherte Tariftabelle (Lesen + JSON kostet je Aufruf)
        self._table_at = 0.0
        self.auto_included = lambda: False      # Bezugspreis bekommt die Netzentgelte je kWh automatisch
        self.communities_fn = lambda: []        # Energiegemeinschaften (Wirtschaftlichkeit) für die EEG-Reduktion

    # ------------------------------------------------------------------ Tariftabelle
    @property
    def table(self) -> dict:
        if self._table is not None and time.monotonic() - self._table_at < 300:
            return self._table
        try:
            remote = json.loads(self.db.get_meta(META) or "null")
        except ValueError:
            remote = None
        t = remote if valid_table(remote) and str(remote.get("version", "")) >= str(self.builtin.get("version", "")) \
            else self.builtin
        self._table, self._table_at = t, time.monotonic()
        return t

    async def refresh(self, client_factory=None) -> dict:
        """Tariftabelle aus dem Projekt holen (z. B. endgültige SNE-T-V); eigene Werte bleiben unberührt."""
        factory = client_factory or (lambda: CappedClient(timeout=20, follow_redirects=True))
        self.checked = time.time()
        try:
            async with factory() as c:
                r = await c.get(DATA_URL)
            r.raise_for_status()
            data = r.json()
            if not valid_table(data):
                raise ValueError("Tabelle unvollständig")
        except Exception as exc:                        # noqa: BLE001
            self.error = f"Aktualisierung nicht möglich ({type(exc).__name__})"
            return {"ok": False, "error": self.error}
        self.error = None
        changed = data.get("version") != self.table.get("version")
        if str(data.get("version", "")) >= str(self.builtin.get("version", "")):
            self.db.set_meta(META, json.dumps(data))
            self._table = None
        return {"ok": True, "version": self.table.get("version"), "changed": changed}

    def areas(self) -> list[dict]:
        t = self.table
        return [{"id": k, "name": a["name"], "transition_end": a.get("transition_end")} for k, a in t["areas"].items()]

    # ------------------------------------------------------------------ gültige Werte
    def new_from(self, cfg=None) -> date | None:
        """Ab wann die neue Systematik (zweistufiger Leistungspreis) gilt; None = noch nicht."""
        cfg = cfg or self.cfg_fn()
        if not cfg.new_system:
            return None
        if cfg.new_system_from:
            return date.fromisoformat(cfg.new_system_from)
        a = self.table["areas"].get(cfg.area or "")
        end = a.get("transition_end") if a else None
        return date.fromisoformat(end) + timedelta(days=1) if end else date.fromisoformat(self.table["valid_from"])

    def _period(self, day: date) -> dict | None:
        """Frühere Netzentgelte (SNE-V 2018, vor der SNE-G-V) für einen Tag; vor dem ältesten Zeitraum dieser."""
        ps = sorted(self.table.get("previous") or [], key=lambda p: p["valid_from"])
        best = None
        for p in ps:
            if p["valid_from"] <= day.isoformat():
                best = p
        return best or (ps[0] if ps else None)

    def tariff(self, day: date, cfg=None) -> dict | None:
        """Netzentgelt-Werte für einen Tag (ct netto) oder None (nicht eingerichtet / keine Werte)."""
        cfg = cfg or self.cfg_fn()
        t = self.table
        a = t["areas"].get(cfg.area or "")
        if not cfg.enabled or a is None:
            return None

        def pick(own, val):
            return float(own) if own is not None else float(val)
        base = {"area": cfg.area, "area_name": a["name"], "threshold_kw": float(t.get("threshold_kw", 10)),
                "min_kw": float(t.get("min_kw", 2)), "snap": cfg.snap, "measured": cfg.measured,
                "meter_fee_ct": cfg.meter_fee_eur_month * 100, "vat_pct": cfg.vat_pct}
        if day < date.fromisoformat(t["valid_from"]):
            p = self._period(day)
            pa = (p or {}).get("areas", {}).get(cfg.area or "")
            if pa is None:
                return None
            flat = cfg.old_flat_eur_year * 100 if cfg.old_flat_eur_year is not None else float(pa.get("flat_year", 0))
            ap = pick(cfg.old_ap_ct, pa["ap"])
            # SNAP gab es 2026 nur auf Antrag (Smart Meter mit Viertelstundenwerten), nicht für EEG-Mengen
            snap = cfg.snap_old and bool(p.get("snap"))
            low = pick(None, pa.get("ap_low", ap)) if snap else ap
            out = {**base, "system": "old", "snap": snap, "loss": pick(cfg.loss_ct, pa.get("loss", a["loss"])), "lp": None,
                   "flat_month": flat / 12, "ap": ap, "ap_low": low,
                   "levies": pick(cfg.levies_ct, p.get("levies", 0.0)),
                   "windows": {k: p[k] for k in ("snap", "winap") if p.get(k)}, "source": p.get("source"),
                   "community_reduction": p.get("community_reduction") or {}}
            return out
        nf = self.new_from(cfg)
        new = nf is not None and day >= nf
        out = {**base, "system": "new" if new else "transition", "loss": pick(cfg.loss_ct, a["loss"]),
               "levies": pick(cfg.levies_ct, t.get("levies", 0.0)),
               "windows": {k: t[k] for k in ("snap", "winap") if t.get(k)}, "source": t.get("source"),
               "community_reduction": t.get("community_reduction") or {}}
        if new:
            f = a["final"]
            out.update(lp_low=pick(cfg.lp_low_ct, f["lp_low"]), lp_high=pick(cfg.lp_high_ct, f["lp_high"]),
                       ap=pick(cfg.ap_ct, f["ap"]), ap_low=pick(cfg.ap_low_ct, f["ap_low"]), flat_month=None)
        else:
            tr = a["transition"]
            if cfg.measured:
                out.update(lp=pick(cfg.transition_lp_ct, tr["lp"]), ap=pick(cfg.transition_ap_ct, tr["ap"]),
                           ap_low=pick(cfg.transition_ap_low_ct, tr["ap_low"]), flat_month=None)
            else:
                flat = cfg.flat_eur_year * 100 if cfg.flat_eur_year is not None else float(tr["flat_year"])
                out.update(lp=None, flat_month=flat / 12, ap=pick(cfg.transition_ap_ct, tr["ap_unmeasured"]),
                           ap_low=pick(cfg.transition_ap_low_ct, tr["ap_low_unmeasured"]))
        if not cfg.snap:
            out["ap_low"] = out["ap"]
        return out

    @staticmethod
    def community_scope(kind: str, scope: str = "auto") -> str:
        if scope and scope != "auto":
            return scope
        return {"eeg_local": "local", "eeg_regional": "regional"}.get(kind, "none")

    def community_saving_ct(self, day: date, kind: str, scope: str = "auto", cfg=None) -> float | None:
        """Ersparnis je kWh aus einer Energiegemeinschaft (brutto): reduzierter Netznutzungs-Arbeitspreis (EEG lokal
        57 % / regional 28 % bis 2026, ab 2027 lokal 49 % / regional 22 % für alle Formen) und bei EEG die
        entfallenden Abgaben (Elektrizitätsabgabe, Erneuerbaren-Förderbeiträge). Netzverlust wird nicht reduziert."""
        tf = self.tariff(day, cfg)
        if tf is None:
            return None
        pct = float(tf["community_reduction"].get(self.community_scope(kind, scope), 0))
        levy = tf["levies"] if kind in ("eeg_local", "eeg_regional") else 0.0
        return (tf["ap"] * pct / 100 + levy) * (1 + tf["vat_pct"] / 100)

    def kwh_ct(self, ts: float) -> float | None:
        """Netzentgelte + Abgaben je kWh brutto zum Zeitpunkt ts (Arbeitspreis bzw. Nieder-Arbeitspreis in
        SNAP/WiNAP, Netzverlust, Abgaben, USt.) – für den Bezugspreis. None = nicht eingerichtet."""
        cfg, tz = self.cfg_fn(), self.tz_fn()
        state = (cfg.__dict__, self.table, tz)
        if state != self._day_for or len(self._day_cache) > 20000:
            # Einstellungen oder Tariftabelle geändert (Vergleich mit einer Kopie, auch Änderungen am selben Objekt)
            self._day_cache, self._local = {}, LocalDays(tz)
            self._day_for = (dict(cfg.__dict__), self.table, tz)
        cache, day = self._day_cache, self._local(ts)
        tf = cache.get(day, cache)
        if tf is cache:                                     # noch nicht ermittelt (None = keine Werte)
            tf = cache[day] = self.tariff(day, cfg)
        if tf is None:
            return None
        low = tf["snap"] and low_tariff(datetime.fromtimestamp(ts, self._local.tz), tf["windows"])
        return ((tf["ap_low"] if low else tf["ap"]) + tf["loss"] + tf["levies"]) * (1 + tf["vat_pct"] / 100)

    def kwh_parts(self, ts: float) -> dict | None:
        """Wie kwh_ct, aufgeschlüsselt (je kWh brutto): Netznutzung, Netzverlust, Abgaben."""
        cfg = self.cfg_fn()
        dt = datetime.fromtimestamp(ts, ZoneInfo(self.tz_fn()))
        tf = self.tariff(dt.date(), cfg)
        if tf is None:
            return None
        vat = 1 + tf["vat_pct"] / 100
        low = bool(tf["snap"] and low_tariff(dt, tf["windows"]))
        return {"use": round((tf["ap_low"] if low else tf["ap"]) * vat, 4), "loss": round(tf["loss"] * vat, 4),
                "levies": round(tf["levies"] * vat, 4), "vat_pct": tf["vat_pct"], "low": low}

    @staticmethod
    def power_cost(tf: dict, peak_kw: float | None) -> tuple[float, float | None]:
        """Leistungsanteil eines Monats in ct → (Kosten, verrechnete kW)."""
        if tf["system"] == "new":
            kw = max(peak_kw or 0.0, tf["min_kw"])
            lo = min(kw, tf["threshold_kw"])
            return lo * tf["lp_low"] + max(0.0, kw - tf["threshold_kw"]) * tf["lp_high"], kw
        if tf.get("flat_month") is not None:
            return tf["flat_month"], None
        kw = peak_kw or 0.0
        return kw * tf["lp"], kw

    # ------------------------------------------------------------------ Auswertung
    def _hourly(self, key: str, start: float, end: float) -> list[tuple[int, float]]:
        return self.db.rows("SELECT bucket, wh FROM energy WHERE key=? AND bucket>=? AND bucket<? ORDER BY bucket",
                            (key, int(start), int(end)))

    def _hourly_fn(self, key: str):
        return lambda start, end: self._hourly(key, start, end)

    def _home_hourly(self, start: float, end: float) -> list[tuple[int, float]]:
        """Verbrauch je Stunde; fehlt er (z. B. nur Netzwerte aus einer Rechnung importiert), Bezug + selbst genutzter
        PV-Strom – wie in der Kostenrechnung."""
        home = self._hourly("site:home", start, end)
        have = {t for t, _ in home}
        missing = [(t, wh) for t, wh in self._hourly("site:grid_import", start, end) if t not in have]
        if not missing:
            return home
        pv, exp, chg, dis = (dict(self._hourly(f"site:{k}", start, end))
                             for k in ("pv", "grid_export", "battery_charge", "battery_discharge"))
        return sorted(home + [(t, wh + max(0.0, pv.get(t, 0.0) - exp.get(t, 0.0) - chg.get(t, 0.0)) + dis.get(t, 0.0))
                              for t, wh in missing])

    def _peak(self, key: str, start: float, end: float) -> tuple[float | None, int | None]:
        r = self.db.one("SELECT ts, avg FROM series WHERE key=? AND ts>=? AND ts<? ORDER BY avg DESC LIMIT 1",
                        (key, int(start), int(end)))
        return (r["avg"], r["ts"]) if r else (None, None)

    def month(self, ms: date, live_peak: tuple[float, int | None] | None = None) -> dict | None:
        """Netzentgelte eines Monats mit Anlage und (Vergleich) ohne PV und Speicher, in € brutto."""
        cfg = self.cfg_fn()
        tz = ZoneInfo(self.tz_fn())
        me = (ms.replace(day=28) + timedelta(days=4)).replace(day=1)
        tf = self.tariff(ms, cfg)
        if tf is None:
            return None
        a, b = datetime(ms.year, ms.month, 1, tzinfo=tz).timestamp(), datetime(me.year, me.month, 1, tzinfo=tz).timestamp()
        table = self.table
        res = {"month": ms.strftime("%Y-%m"), "system": tf["system"], "area": tf["area_name"]}
        per_day: dict[date, dict] = {}                         # Werte gelten je Tag – nicht je Stunde neu ermitteln
        for label, ekey, pkey in (("with", "site:grid_import", Q15_IMPORT), ("without", "site:home", Q15_HOME)):
            kwh = kwh_low = 0.0
            for ts, wh in (self._home_hourly(a, b) if label == "without" else self._hourly(ekey, a, b)):
                day = datetime.fromtimestamp(ts, tz)
                d = day.date()
                tfd = per_day.get(d)
                if tfd is None:
                    tfd = per_day[d] = self.tariff(d, cfg) or tf
                low = tfd["snap"] and low_tariff(day, tfd["windows"])
                kwh += wh / 1000
                if low:
                    kwh_low += wh / 1000
                res.setdefault(label + "_ap_ct", 0.0)
                res[label + "_ap_ct"] += wh / 1000 * (tfd["ap_low"] if low else tfd["ap"])
            peak, pts = self._peak(pkey, a, b)
            if label == "with" and live_peak and live_peak[0] and (peak is None or live_peak[0] > peak):
                peak, pts = live_peak
            lp, kw_bill = self.power_cost(tf, peak)
            ap = res.pop(label + "_ap_ct", 0.0)
            loss = kwh * (tf["loss"] + tf["levies"])               # Netzverlust + Abgaben je kWh
            net = ap + lp + loss + tf["meter_fee_ct"]
            vat = 1 + tf["vat_pct"] / 100
            res[label] = {"kwh": round(kwh, 2), "kwh_low": round(kwh_low, 2), "peak_kw": None if peak is None
                          else round(peak, 3), "peak_ts": pts, "billed_kw": None if kw_bill is None else round(kw_bill, 3),
                          "energy_eur": round(ap * vat / 100, 2), "power_eur": round(lp * vat / 100, 2),
                          "loss_eur": round(loss * vat / 100, 2), "meter_eur": round(tf["meter_fee_ct"] * vat / 100, 2),
                          "total_eur": round(net * vat / 100, 2)}
        # Bezug aus Energiegemeinschaften: reduzierter Arbeitspreis bzw. entfallende Abgaben (rückwirkend, sobald die
        # Monatswerte der Gemeinschaft vorliegen)
        eg_kwh = eg_eur = 0.0
        pending = []
        for c in self.communities_fn() or []:
            if c.from_date > (me - timedelta(days=1)).isoformat() or (c.to_date and c.to_date < ms.isoformat()):
                continue
            m = next((x for x in c.months if x.month == res["month"]), None)
            if m is None:
                pending.append(c.name)
                continue
            own = c.grid_saving_ct or None
            ct = own if own is not None else self.community_saving_ct(ms, c.kind, c.grid_scope, cfg)
            eg_kwh += m.import_kwh
            eg_eur += m.import_kwh * (ct or 0.0) / 100
        w = res["with"]
        w["community_kwh"] = round(eg_kwh, 2)
        w["community_eur"] = round(eg_eur, 2)
        w["total_eur"] = round(w["total_eur"] - eg_eur, 2)
        res["community_pending"] = pending
        res["saving_eur"] = round(res["without"]["total_eur"] - res["with"]["total_eur"], 2)
        # Bezugspreis enthält die arbeitsabhängigen Netzentgelte schon: nur der Leistungsanteil zählt zusätzlich
        res["saving_power_eur"] = round(res["without"]["power_eur"] - res["with"]["power_eur"], 2)
        res["included"] = bool(cfg.included_in_import or self.auto_included())
        if res["included"]:
            res["saving_extra_eur"] = res["saving_power_eur"]
        else:   # die EEG-Reduktion zählt die Wirtschaftlichkeit bei der Gemeinschaft
            res["saving_extra_eur"] = round(res["saving_eur"] - eg_eur, 2)
        return res

    def months(self, first: date, last: date, live_peak=None) -> list[dict]:
        out = []
        m = first.replace(day=1)
        cur = date.today().replace(day=1)
        while m <= last:
            r = self.month(m, live_peak if m == cur else None)
            if r:
                out.append(r)
            m = (m.replace(day=28) + timedelta(days=4)).replace(day=1)
        return out

    def estimate(self, peak_kw: float, kwh_year: float, low_share: float = 0.25, day: date | None = None) -> dict | None:
        """Grobe Jahreskosten für eine angenommene Monatsspitze (Vergleich für die Oberfläche)."""
        cfg = self.cfg_fn()
        d = day or max(date.today(), date.fromisoformat(self.table["valid_from"]))
        tf = self.tariff(d, cfg)
        if tf is None:
            return None
        lp, kw = self.power_cost(tf, peak_kw)
        ap = kwh_year * ((1 - low_share) * tf["ap"] + low_share * tf["ap_low"])
        net = 12 * (lp + tf["meter_fee_ct"]) + ap + kwh_year * (tf["loss"] + tf["levies"])
        return {"total_eur": round(net * (1 + tf["vat_pct"] / 100) / 100, 2),
                "power_eur": round(12 * lp * (1 + tf["vat_pct"] / 100) / 100, 2), "billed_kw": kw}
