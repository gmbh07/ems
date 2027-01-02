"""Vorlage „Netzspitze 2027“: Auswertung und Prüfung. Dazu die Übersicht der gemessenen Netzspitzen je Jahr, Monat und Tag.

Rechnet aus den gespeicherten Viertelstunden des Netzbezugs aus, was eine Bezugsgrenze beim Leistungspreis bringt und ob
die Speicherreserve gereicht hätte. Angenommen wird der ungünstige Fall, dass der Speicher bei jeder Spitze nur die
Reserve hat (er also nicht aus PV voll ist).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .gridfees import Q15_HOME, Q15_IMPORT

LIMITS_KW = (2.0, 3.0, 4.0, 5.0, 6.0, 8.0)


def quarters(db, tz_name: str, today: date, months: int = 12) -> list[tuple[int, float]]:
    """Viertelstunden (Beginn, kW) der letzten Monate einschließlich des laufenden."""
    first = today.replace(day=1)
    for _ in range(months - 1):
        first = (first - timedelta(days=1)).replace(day=1)
    start = datetime(first.year, first.month, 1, tzinfo=ZoneInfo(tz_name)).timestamp()
    return [(r["ts"], max(0.0, float(r["avg"]))) for r in
            db.query("SELECT ts, avg FROM series WHERE key=? AND ts>=? AND avg IS NOT NULL ORDER BY ts",
                     (Q15_IMPORT, int(start)))]


def simulate(rows: list[tuple[int, float]], tz_name: str, limit_kw: float, cfg, capacity_kwh: float | None,
             max_kw: float | None) -> dict[str, dict]:
    """Je Monat: Spitze ohne und mit Grenze sowie Viertelstunden, in denen die Reserve nicht gereicht hätte."""
    tz = ZoneInfo(tz_name)
    cap = capacity_kwh or 0.0
    full, trigger = cap * (cfg.reserve_soc - cfg.floor_soc) / 100, cap * (cfg.recharge_soc - cfg.floor_soc) / 100
    energy, charging = full, False
    out: dict[str, dict] = {}
    for ts, kw in rows:
        m = out.setdefault(datetime.fromtimestamp(ts, tz).strftime("%Y-%m"),
                           {"peak_kw": 0.0, "with_kw": 0.0, "over": 0, "short": 0})
        after = kw
        if kw > limit_kw:
            m["over"] += 1
            give = min((kw - limit_kw) / 4, energy, (max_kw or 0.0) / 4)
            energy -= give
            after = kw - give * 4
            if after > limit_kw + 0.05:
                m["short"] += 1
        else:
            charging = energy < full and (charging or energy <= trigger)
            if charging:
                add = min((limit_kw - kw) / 4, full - energy)
                energy += add
                after = kw + add * 4
        m["peak_kw"], m["with_kw"] = max(m["peak_kw"], kw), max(m["with_kw"], after)
    return out


def compare(rows, tz_name: str, cfg, capacity_kwh, max_kw, tariff: dict | None, power_cost) -> list[dict]:
    """Ersparnis je Monat (€ brutto, Mittel) für verschiedene Grenzen; power_cost(tarif, kW) → (ct netto, kW)."""
    out = []
    for kw in sorted({*LIMITS_KW, round(cfg.limit_w / 1000, 2)}):
        months = simulate(rows, tz_name, kw, cfg, capacity_kwh, max_kw)
        save = None
        if tariff and months:
            net = sum(power_cost(tariff, m["peak_kw"])[0] - power_cost(tariff, m["with_kw"])[0] for m in months.values())
            save = round(net / len(months) / 100 * (1 + tariff["vat_pct"] / 100), 2)
        out.append({"limit_kw": kw, "saving_eur_month": save, "over": sum(m["over"] for m in months.values()),
                    "short": sum(m["short"] for m in months.values()),
                    "with_kw": round(max((m["with_kw"] for m in months.values()), default=0.0), 2)})
    return out


def future_fees(cfg):
    """Netzentgelt-Einstellungen mit der neuen Systematik, auch wenn sie dort noch nicht eingeschaltet ist."""
    return cfg.grid_fees.model_copy(update={"new_system": True})


def checks(ems) -> list[dict]:
    """Voraussetzungen der Vorlage: err = wirkt so nicht, warn = eingeschränkt, info = Hinweis."""
    from .drivers.sunspec import SunSpecDriver
    cfg, ctl = ems.cfg, ems.ctrl
    p, out = cfg.peak, []

    def add(state, text, href=None):
        out.append({"state": state, "text": text, "href": href})
    batt = [d for d in ctl.flow_devices if d.cfg.control.active and d.cfg.control.battery
            and (d.can("battery_power") or d.battery_mode_only)]
    if not batt:
        add("err", "Kein Speicher, den das EMS steuern darf – ohne ihn gibt es weder Reserve noch Nachladen. Beim Gerät "
                   "Regelung und Speichersteuerung freigeben (der Wechselrichter muss das unterstützen).", "devices")
    elif cfg.battery_control.mode != "self_consumption":
        add("err", "Die Speicher-Regelung steht nicht auf „Eigenverbrauch optimieren“ – nur dort wirken Reserve und "
                   "Nachladen.", "control-battery")
    if ctl.site.get("grid_power") is None:
        add("err", "Netzleistung unbekannt – es fehlt ein Zähler am Netzanschluss.", "assign")
    for d in batt:
        name = d.cfg.name or d.id
        if d.battery_mode_only:
            add("warn", f"{name} kennt nur Betriebsarten statt Leistungen: Die Reserve wird gehalten, Nachladen mit "
                        "begrenzter Leistung geht nicht.")
        elif isinstance(d.driver, SunSpecDriver) and not d.driver.options.get("allow_grid_charge"):
            add("warn", f"{name}: „Speicher darf aus dem Netz laden“ ist beim Gerät nicht eingeschaltet – das Nachladen "
                        "kann daran scheitern. Auch im Wechselrichter muss das Laden aus dem Netz erlaubt sein.", "devices")
        if d.cfg.battery.min_soc > p.floor_soc:
            add("warn", f"{name}: Der Mindest-SOC des Geräts ({d.cfg.battery.min_soc:g} %) liegt über der Entladegrenze "
                        f"({p.floor_soc:g} %) – es gilt der höhere Wert.", "devices")
    if batt:
        add("info", f"Im Wechselrichter selbst muss die Entladegrenze bei höchstens {p.floor_soc:g} % stehen, sonst "
                    "sperrt er die Reserve.")
    loads = [d for d in ctl.flow_devices if d.kind in ("wallbox", "heater", "switch") and d.cfg.control.active]
    if not loads:
        add("info", "Kein Verbraucher ist für die Regelung freigegeben – ist die Reserve leer, kann das EMS nichts "
                    "drosseln.", "devices")
    g = ems.gridfees
    if not cfg.grid_fees.enabled or not cfg.grid_fees.area:
        add("info", "Netzentgelte sind nicht eingerichtet – ohne Netzbereich lässt sich die Ersparnis nicht rechnen.",
            "economy-gridfees")
    else:
        nf = g.new_from(future_fees(cfg))
        if nf and datetime.now(ZoneInfo(cfg.site.timezone)).date() < nf and not cfg.grid_fees.measured:
            add("info", f"Der Leistungspreis gilt für dich voraussichtlich erst ab {nf:%d.%m.%Y}. Bis dahin zahlst du eine "
                        "Pauschale (ohne Leistungsmessung) – eine niedrigere Spitze spart noch nichts.", "economy-gridfees")
        if str(g.table.get("status") or "") != "endgültig":
            add("info", f"Tarifwerte: {g.table.get('status') or 'unbekannt'} – die Ersparnis kann sich noch ändern.")
    return out


def future_tariff(ems, today: date) -> dict | None:
    """Tarifwerte mit Leistungspreis auf die höchste Viertelstunde (None: kein Netzbereich gewählt)."""
    fees = future_fees(ems.cfg)
    nf = ems.gridfees.new_from(fees) if fees.area else None
    tf = ems.gridfees.tariff(max(nf, today), fees) if nf else None
    return tf if tf and tf["system"] == "new" else None


def _max(db, a: datetime, b: datetime):
    """Höchste Viertelstunde in [a, b): (Anzahl Werte, kW, Beginn)."""
    r = db.one("SELECT ts, MAX(avg) AS kw, COUNT(avg) AS n FROM series WHERE key=? AND ts>=? AND ts<?",
               (Q15_IMPORT, int(a.timestamp()), int(b.timestamp())))
    return (r["n"], max(0.0, r["kw"]), r["ts"]) if r and r["n"] else (0, None, None)


def month_peaks(ems, db, now: float | None = None) -> dict:
    """Je Monat die höchste Viertelstunde des Netzbezugs und was sie mit den neuen Netzentgelten kosten würde.

    Nur aus Viertelstundenwerten: Stunden- oder Tageswerte alter Importe sagen nichts über eine Spitze aus.
    share: Anteil der vorhandenen Viertelstunden (laufender Monat: bis jetzt)."""
    tz = ZoneInfo(ems.cfg.site.timezone)
    end = datetime.fromtimestamp(now, tz) if now else datetime.now(tz)
    tf = future_tariff(ems, end.date())
    first = db.one("SELECT MIN(ts) AS ts FROM series WHERE key=?", (Q15_IMPORT,))
    out = []
    if first and first["ts"] is not None:
        a = datetime.fromtimestamp(first["ts"], tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while a <= end:
            b = a.replace(year=a.year + a.month // 12, month=a.month % 12 + 1)
            n, kw, ts = _max(db, a, b)
            if n:
                want = max(1, int((min(b, end).timestamp() - a.timestamp()) // 900))
                cost = round(ems.gridfees.power_cost(tf, kw)[0] / 100 * (1 + tf["vat_pct"] / 100), 2) if tf else None
                out.append({"month": a.strftime("%Y-%m"), "kw": round(kw, 3), "ts": ts, "share": round(min(1.0, n / want), 3),
                            "cost_eur": cost})
            a = b
    return {"months": out, "now": end.strftime("%Y-%m"),
            "tariff": {k: tf[k] for k in ("area_name", "min_kw")} if tf else None}


def day_peaks(ems, db, month: str, top: int = 10) -> dict:
    """Höchste Viertelstunde je Tag und die höchsten des Monats mit Verbrauch und Speicherleistung (+ = Laden) dazu."""
    tz = ZoneInfo(ems.cfg.site.timezone)
    a = datetime(int(month[:4]), int(month[5:7]), 1, tzinfo=tz)
    end = a.replace(year=a.year + a.month // 12, month=a.month % 12 + 1)
    days, d = [], a
    while d < end:
        nd = d + timedelta(days=1)                             # Ortszeit: auch bei Zeitumstellung 0 bis 24 Uhr
        n, kw, ts = _max(db, d, nd)
        days.append({"day": d.strftime("%Y-%m-%d"), "kw": None if kw is None else round(kw, 3), "ts": ts})
        d = nd

    def mean_kw(key: str, ts: int) -> float | None:
        v = db.one("SELECT AVG(avg) AS w FROM series WHERE key=? AND ts>=? AND ts<?", (key, ts, ts + 900))["w"]
        return None if v is None else round(v / 1000, 3)
    rows = []
    for r in db.query("SELECT ts, avg FROM series WHERE key=? AND ts>=? AND ts<? AND avg>0 ORDER BY avg DESC, ts LIMIT ?",
                      (Q15_IMPORT, int(a.timestamp()), int(end.timestamp()), top)):
        h = db.one("SELECT avg FROM series WHERE key=? AND ts=?", (Q15_HOME, r["ts"]))
        rows.append({"ts": r["ts"], "kw": round(r["avg"], 3),
                     "home_kw": round(h["avg"], 3) if h and h["avg"] is not None else mean_kw("site:home", r["ts"]),
                     "battery_kw": mean_kw("site:battery", r["ts"])})
    return {"month": month, "days": days, "top": rows}


def report(ems, db) -> dict:
    cfg, ctl = ems.cfg, ems.ctrl
    tz = cfg.site.timezone
    today = datetime.now(ZoneInfo(tz)).date()
    batt = [d for d in ctl.flow_devices if d.can_control_battery]
    cap = sum(d.cfg.battery.capacity_wh or 0 for d in batt) / 1000 or None
    max_kw = sum(d.max_discharge for d in batt) / 1000 or None
    rows = quarters(db, tz, today)
    tf = future_tariff(ems, today)
    sim = simulate(rows, tz, cfg.peak.limit_w / 1000, cfg.peak, cap, max_kw)
    return {"compare": compare(rows, tz, cfg.peak, cap, max_kw, tf, ems.gridfees.power_cost) if rows else [],
            "months": [{"month": k, **v} for k, v in sorted(sim.items(), reverse=True)],
            "capacity_kwh": cap, "max_kw": max_kw,
            "reserve_kwh": round(cap * (cfg.peak.reserve_soc - cfg.peak.floor_soc) / 100, 2) if cap else None,
            "tariff": {k: tf[k] for k in ("area_name", "lp_low", "lp_high", "threshold_kw", "min_kw")} if tf else None,
            "defaults": type(cfg.peak)(enabled=True).model_dump()}
