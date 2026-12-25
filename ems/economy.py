"""Wirtschaftlichkeit: Amortisation und Rendite der Anlage.

Grundlage sind die erfassten Investitionen (Erstanlage und spätere Erweiterungen, jeweils mit Datum) und der
gemessene Vorteil aus der Kostenrechnung: was der Verbrauch ohne Anlage gekostet hätte, abzüglich der tatsächlichen
Netto-Stromkosten (Bezug − Einspeiseerlös). Für die Zukunft wird der Vorteil der letzten 365 Tage (oder ein
eingetragener Erwartungswert) fortgeschrieben, optional mit jährlicher Strompreisänderung.

Verbrauch von Geräten in Kostenstellen (z. B. Heizstab) zählt nicht als Ersparnis zum Strompreis (siehe costcenters).

Gerechnet wird in Monatsschritten über den Betrachtungszeitraum ab der ersten Investition:
  Saldo = Σ Vorteil − Σ laufende Kosten − Σ Investitionen
Amortisiert ist die Anlage ab dem Monat, ab dem der Saldo dauerhaft ≥ 0 bleibt. Eine Erweiterung erhöht die
Investition zu ihrem Datum und verschiebt so die Amortisation; ihr zusätzlicher Vorteil fließt über die Messwerte ein.
"""
from __future__ import annotations

import bisect
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import costcenters
from .config import EconomyConfig
from .localday import LocalDays
from .recorder import energy_report

YEAR_S = 365.25 * 86400


def _benefit(costs: dict | None) -> float:
    return float((costs or {}).get("benefit") or 0.0)


def _month_add(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def irr(flows: list[float]) -> float | None:
    """Interner Zinsfuß je Periode (Bisektion). None, wenn kein Vorzeichenwechsel."""
    if not flows or min(flows) >= 0 or max(flows) <= 0:
        return None

    def npv(r):
        return sum(f / (1 + r) ** i for i, f in enumerate(flows))
    lo, hi = -0.9, 1.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-9:
            break
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


MARKET_KEY = "export_market"         # Marktpreise je Quartal in der Tabelle prices (ts = Quartalsbeginn)


MIN_MARKET_SHARE = 0.6          # Mindestvergütung der OeMAG: 60 % vom Quartals-Marktpreis


def quarter_start(d: date) -> date:
    return date(d.year, (d.month - 1) // 3 * 3 + 1, 1)


def market_rows(db) -> list[tuple[int, float]]:
    return db.rows("SELECT ts, ct FROM prices WHERE key=? ORDER BY ts", (MARKET_KEY,))


def spot_key(market: str) -> str:
    return f"spot:{market}"


def url_key(plan) -> str:
    import hashlib
    return "plan:" + hashlib.sha1(f"{plan.url}|{plan.anchor or ''}".encode()).hexdigest()[:12]


def _rows(db, key) -> tuple[list[int], list[float]]:
    rows = db.rows("SELECT ts, ct FROM prices WHERE key=? ORDER BY ts", (key,))
    return [r[0] for r in rows], [r[1] for r in rows]


def load_data(db, cfg: EconomyConfig) -> dict:
    """Gespeicherte Daten der Online-Quellen, die die Tarife brauchen."""
    from . import oemag
    plans = [*cfg.import_tariffs, *cfg.export_tariffs]
    return {"market": market_rows(db), "oemag": oemag.months(db),
            "spot": {m: _rows(db, spot_key(m)) for m in {p.market for p in plans if p.kind == "spot"}},
            "url": {url_key(p): _rows(db, url_key(p)) for p in plans if p.kind == "url"}}


def active_plan(plans, d: date):
    """Tarif am Tag d: der zuletzt begonnene, dessen Zeitraum d enthält."""
    iso = d.isoformat()
    best = None
    for p in plans:
        if p.from_date <= iso and (p.to_date is None or iso <= p.to_date):
            if best is None or p.from_date >= best.from_date:
                best = p
    return best


def oemag_estimator(data: dict, tz: ZoneInfo):
    """Vergütung für Monate ohne Tarif und noch ohne Gutschrift (ab der ersten Gutschrift): immer die
    Mindestvergütung, also 60 % vom Marktpreis des Quartals (sonst des letzten veröffentlichten). Höher wird erst
    gerechnet, wenn eine Gutschrift oder ein Wert von Hand vorliegt. Liefert f(monatsbeginn) → (ct, anteil, quartal) | None."""
    oem = data.get("oemag") or {}
    mk = {datetime.fromtimestamp(t, tz).date(): c for t, c in data.get("market") or []}
    if not oem or not mk:
        return lambda mon: None
    first = date.fromisoformat(min(oem))
    qs = sorted(mk)

    def est(mon: date):
        i = bisect.bisect_right(qs, quarter_start(mon)) - 1
        if mon < first or i < 0:
            return None
        return round(mk[qs[i]] * MIN_MARKET_SHARE, 4), MIN_MARKET_SHARE, qs[i]
    return est


def tariff_price(cfg: EconomyConfig, price, tz_name: str, data: dict | None = None, grid=None, price_grid=None):
    """Preisfunktion für die Wirtschaftlichkeit (ct/kWh).
    Bezug: der Tarif, dessen Zeitraum passt; ohne Tarif die Preise aus „Strompreise“.
    Einspeisung – absichtlich unabhängig von „Strompreise“: der passende Tarif, ohne Tarif 0 ct. Ein per Hand
    eingetragener tatsächlich ausbezahlter Monatswert ersetzt den Rechenwert.
    fn.missing sammelt Lücken (Monat → Text) für Hinweise.
    grid(ts) liefert Netzentgelte + Abgaben je kWh brutto (Wirtschaftlichkeit → Netzentgelte) für Tarife mit „automatisch“;
    price_grid(ts) den Anteil, den die Preise unter „Strompreise“ schon automatisch enthalten."""
    tz = ZoneInfo(tz_name)
    data = data or {"market": [], "spot": {}, "url": {}}
    mk = ([t for t, _ in data["market"]], [c for _, c in data["market"]])
    actual = {p.date: p.ct for p in cfg.export_actual}
    oemag_m = data.get("oemag") or {}
    oemag_est = oemag_estimator(data, tz)
    day_cache: dict = {}
    local_day = LocalDays(tz)
    missing: dict[str, str] = {}

    def last(st, t, max_age=None):
        i = bisect.bisect_right(st[0], t) - 1
        if i < 0:
            return st[1][0] if st[1] and max_age is None else None
        if max_age is not None and t - st[0][i] > max_age:
            return None
        return st[1][i]

    def plan_value(p, key, t, d):
        if p.kind == "fixed":
            return p.ct
        if p.kind == "prices":
            return price(key, t)
        if p.kind == "market":
            if not mk[0]:
                missing[d.strftime("%Y-%m")] = "kein Marktpreis abgerufen"
                return 0.0
            q = quarter_start(d)
            return last(mk, datetime(q.year, q.month, 1, tzinfo=tz).timestamp()) * p.share_pct / 100
        if p.kind == "spot":
            v = last(data["spot"].get(p.market, ([], [])), t, max_age=7200)
            if v is None:
                missing[d.strftime("%Y-%m")] = "Börsenpreise fehlen"
                return 0.0
            return v * p.factor + p.add_ct
        if p.kind == "url":
            v = last(data["url"].get(url_key(p), ([], [])), t)
            if v is None:
                missing[d.strftime("%Y-%m")] = "Tarifseite noch nicht abgerufen"
                return 0.0
            return v * p.factor + p.add_ct
        return 0.0

    def fn(key, t):
        d = local_day(t)
        if key == "grid_export":
            mon = d.replace(day=1).isoformat()
            if mon in actual:                       # tatsächlich ausbezahlt in diesem Monat (von Hand)
                return actual[mon]
            oem = oemag_m.get(mon)
            if oem and oem.get("ct") is not None:   # laut OeMAG-Gutschrift
                return oem["ct"]
        ck = (key, d)
        p = day_cache.get(ck, day_cache)
        if p is day_cache:                          # noch nicht ermittelt (None = kein Tarif an diesem Tag)
            p = day_cache[ck] = active_plan(cfg.export_tariffs if key == "grid_export" else cfg.import_tariffs, d)
        if p is None:
            if key == "grid_export":
                est = oemag_est(d.replace(day=1))
                if est is not None:                 # OeMAG-Vertrag, Gutschrift steht noch aus
                    return est[0]
                missing.setdefault(d.strftime("%Y-%m"), "kein Einspeisetarif für diesen Zeitraum")
                return 0.0
            return price(key, t)
        v = plan_value(p, key, t, d)
        if key == "grid_import" and p.grid_auto and p.kind != "prices":
            g = grid(t) if grid else None
            if g is None:
                missing.setdefault(d.strftime("%Y-%m"), "Netzentgelte automatisch: Netzbereich unter Wirtschaftlichkeit → "
                                                        "Netzentgelte einrichten")
            v += g or 0.0
        return v

    def grid_part(t):
        """Anteil Netzentgelte + Abgaben (ct/kWh), der automatisch im Bezugspreis steckt."""
        d = datetime.fromtimestamp(t, tz).date()
        p = active_plan(cfg.import_tariffs, d)
        if p is not None and p.kind != "prices":
            return (grid(t) or 0.0) if ((p.grid_auto or p.grid_included) and grid) else 0.0
        return (price_grid(t) or 0.0) if price_grid else 0.0
    fn.missing = missing
    fn.grid_part = grid_part
    fn.plan_value = plan_value
    return fn


def import_parts(cfg: EconomyConfig, price, gridfees, now: float, today: date) -> dict | None:
    """Aktueller Bezugspreis aufgeteilt in Energiepreis (Arbeitspreis des Lieferanten) und Netzentgelte + Abgaben.
    Bei „automatisch“ kommen die Netzentgelte dazu; sonst gilt der Tarif als Gesamtpreis und der Energiepreis ist
    der Rest nach den Netzentgelten laut Wirtschaftlichkeit → Netzentgelte."""
    parts = None
    if gridfees is not None:
        try:
            parts = gridfees.kwh_parts(now)
        except Exception:                                   # noqa: BLE001 – nur Anzeige
            parts = None
    if not parts:
        return None
    total = price("grid_import", now)
    grid = parts["use"] + parts["loss"] + parts["levies"]
    p = active_plan(cfg.import_tariffs, today)
    if p is not None and p.grid_included:
        mode = "included"
    elif (p is not None and p.grid_auto and p.kind != "prices") or \
            ((p is None or p.kind == "prices") and getattr(price, "grid_part", None) and price.grid_part(now) > 0):
        mode = "auto"                                       # Netzentgelte werden zum Preis addiert
    else:
        mode = "assumed"
    return {"energy": round(total - grid, 4), "grid": round(grid, 4), "use": parts["use"], "loss": parts["loss"],
            "levies": parts["levies"], "vat_pct": parts["vat_pct"], "low": parts["low"], "mode": mode}


def plan_name(p) -> str:
    if p is None:
        return ""
    names = {"fixed": "Manueller Preis", "market": "Marktpreis E-Control", "spot": "Börse",
             "url": "Tarifseite", "prices": "wie unter Strompreise"}
    return p.label or names.get(p.kind, p.kind)


def export_source(cfg: EconomyConfig, data: dict, tz_name: str, today: date) -> str:
    """Woher der aktuelle Einspeisetarif kommt – dieselbe Reihenfolge wie in tariff_price."""
    mon = today.replace(day=1)
    if any(p.date == mon.isoformat() for p in cfg.export_actual):
        return "von Hand eingetragen"
    if ((data.get("oemag") or {}).get(mon.isoformat()) or {}).get("ct") is not None:
        return "OeMAG-Gutschrift"
    p = active_plan(cfg.export_tariffs, today)
    if p is not None:
        return plan_name(p)
    est = oemag_estimator(data, ZoneInfo(tz_name))(mon)
    if est is None:
        return "kein Tarif"
    q = est[2]
    return f"{est[1] * 100:.0f} % vom Marktpreis Q{(q.month - 1) // 3 + 1}/{q.year}, vorläufig bis zur OeMAG-Gutschrift"


def price_info(cfg: EconomyConfig, rep: dict, price, tz_name: str, start: float, end: float, data: dict) -> dict:
    """Welche Preise in einer Energieauswertung stecken: Durchschnitt in ct/kWh, Herkunft der Einspeisevergütung und
    Monate ohne Preis."""
    tz, site, money = ZoneInfo(tz_name), rep["site"], rep["costs"]

    def avg(eur, wh):
        return round(eur / wh * 100000, 2) if wh >= 100 else None
    first = datetime.fromtimestamp(start, tz).date()
    last = datetime.fromtimestamp(min(end, time.time()) - 1, tz).date()
    sources, d = [], first
    while d <= last and site["grid_export"] >= 100:
        s = export_source(cfg, data, tz_name, d)
        if s not in sources:
            sources.append(s)
        d = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
    provisional = any("vorläufig" in s for s in sources)
    text = sources[0] if len(sources) == 1 else \
        f"{len(sources)} Tarife{', teils vorläufig bis zur OeMAG-Gutschrift' if provisional else ''}" if sources else ""
    return {"import_ct": avg(money["import_cost"], site["grid_import"]),
            "export_ct": avg(money["export_revenue"], site["grid_export"]),
            "export_source": text,
            "communities": any(c.from_date <= last.isoformat() and (c.to_date is None or c.to_date >= first.isoformat())
                               for c in cfg.communities),
            "missing": [{"month": m, "text": t} for m, t in sorted(price.missing.items())]
            if site["grid_export"] >= 100 or site["grid_import"] >= 100 else []}


def community_active(c, month: str) -> bool:
    return c.from_date[:7] <= month and (c.to_date is None or c.to_date[:7] >= month)


def community_state(communities, months: list[str], this: str, export: bool = True) -> dict:
    """Vorläufige Monate (JJJJ-MM): „pending“ = Werte der Gemeinschaft fehlen, „calculated“ = nur kWh, noch kein Betrag.
    export=False: nur der Bezug aus der Gemeinschaft zählt."""
    return {"pending": [{"month": k, "names": n} for k in months if k <= this
                        and (n := [c.name for c in communities if community_active(c, k) and k not in {m.month for m in c.months}])],
            "calculated": sorted({m.month for c in communities for m in c.months if m.month in months
                                  and ((export and m.export_kwh > 0 and m.export_eur is None)
                                       or (m.import_kwh > 0 and m.import_eur is None))})}


def community_price(cfg: EconomyConfig, db, price, tz_name: str, start: float, end: float, gridfees=None):
    """Preisfunktion für Ladevorgänge: Netzbezug mit den Energiegemeinschaften als Monatsdurchschnitt. Kam z. B. im Monat
    ein Drittel des Bezugs aus einer Gemeinschaft, zählt jede bezogene kWh zu einem Drittel mit deren Preis. Genauer geht
    es nicht, weil die Gemeinschaften ihre Werte je Monat liefern. PV-Überschuss zählt immer nur mit dem Einspeisetarif."""
    tz = ZoneInfo(tz_name)
    a, b = (datetime.fromtimestamp(t, tz).date().replace(day=1) for t in (start, end))
    first, last = a.strftime("%Y-%m"), b.strftime("%Y-%m")
    members = [c.model_copy(update={"months": ms}) for c in cfg.communities
               if (ms := [m for m in c.months if first <= m.month <= last and m.import_kwh > 0])]
    if not members:
        return price
    b = (b + timedelta(days=32)).replace(day=1)
    t0, t1 = (datetime(d.year, d.month, 1, tzinfo=tz).timestamp() for d in (a, b))
    months = {x["t"]: x for x in energy_report(db, t0, t1, "month", tz_name, price, devices=False)["buckets"]}
    _, summary = community_effects(cfg.model_copy(update={"communities": members}), months, price, tz_name, gridfees)
    diff: dict[str, float] = {}                             # Monat → Änderung des Bezugspreises in ct/kWh
    for k, m in months.items():
        imp = m.get("grid_import", 0.0) / 1000
        ci = sum(x.import_kwh for c in members for x in c.months if x.month == k)
        if imp > 0.5 and ci > 0:
            diff[k] = -100 * min(1.0, ci / imp) * sum(c["import_effect_by_month"].get(k, 0.0) for c in summary) / ci
    day = LocalDays(tz)

    def fn(key, t):
        return price(key, t) + (diff.get(day(t).strftime("%Y-%m"), 0.0) if key == "grid_import" else 0.0)
    return fn


def add_communities(cfg: EconomyConfig, rep: dict, price, tz_name: str, start: float, end: float, gridfees=None,
                    now: float | None = None) -> dict | None:
    """Energiegemeinschaften in die Beträge einer Energieauswertung einrechnen, wie in der Wirtschaftlichkeit: in
    rep["costs"] und – bei Auswertung je Monat – in die Abschnitte. Nur ganze Kalendermonate, weil die Gemeinschaften
    ihre Werte je Monat liefern; angebrochene Monate bleiben beim Tarif („partial“). Liefert die Aufteilung oder None
    (kein ganzer Monat mit Mitgliedschaft im Zeitraum)."""
    tz = ZoneInfo(tz_name)
    a, b = datetime.fromtimestamp(start, tz), datetime.fromtimestamp(end, tz)
    whole, partial = [], []
    d = date(a.year, a.month, 1)
    while (m0 := datetime(d.year, d.month, 1, tzinfo=tz)) < b:
        d = (d + timedelta(days=32)).replace(day=1)
        (whole if m0 >= a and datetime(d.year, d.month, 1, tzinfo=tz) <= b else partial).append(m0.strftime("%Y-%m"))
    this = datetime.fromtimestamp(now or time.time(), tz).strftime("%Y-%m")

    members = [c.model_copy(update={"months": [m for m in c.months if m.month in whole]})
               for c in cfg.communities if any(community_active(c, k) for k in whole)]
    if not members:
        return None
    months = {k: {"grid_export": 0.0, "cost_export_revenue": 0.0} for k in whole}
    for bk in rep["buckets"]:                               # Tage bzw. Monate der Auswertung → Monatssummen
        for k, v in months.get(bk["t"][:7], {}).items():
            months[bk["t"][:7]][k] = v + bk.get(k, 0.0)
    _, summary = community_effects(cfg.model_copy(update={"communities": members}), months, price, tz_name, gridfees)
    out = {"export_grid": 0.0, "export_community": 0.0, "export_kwh": 0.0, "import_saving": 0.0}
    delta = 0.0
    by_month = {bk["t"]: bk for bk in rep["buckets"]} if rep.get("group") == "month" else {}
    for k in whole:
        feed = feed_in_income(months, summary, k, k)
        saving = sum(c["import_effect_by_month"].get(k, 0.0) for c in summary)
        change = feed["total"] - months[k]["cost_export_revenue"] if feed["communities"] or feed["community_kwh"] else 0.0
        delta += change
        for x, v in (("export_grid", feed["grid"]), ("export_community", feed["communities"]),
                     ("export_kwh", feed["community_kwh"]), ("import_saving", saving)):
            out[x] += v
        if k in by_month:
            bk = by_month[k]
            bk["cost_export_revenue"] = round(bk.get("cost_export_revenue", 0.0) + change, 4)
            bk["cost_import_cost"] = round(bk.get("cost_import_cost", 0.0) - saving, 4)
            bk["cost_community_saving"] = round(saving, 4)
    money = rep["costs"]
    for k in partial:                                       # angebrochene Monate: alles zum Einspeisetarif
        out["export_grid"] += sum(bk.get("cost_export_revenue", 0.0) for bk in rep["buckets"] if bk["t"][:7] == k)
    money["import_cost"] = round(money["import_cost"] - out["import_saving"], 2)
    money["export_revenue"] = round(money["export_revenue"] + delta, 2)
    money["community_saving"] = round(out["import_saving"], 2)
    money["net"] = round(money["import_cost"] - money["export_revenue"], 2)
    money["benefit"] = round(money["without_pv"] - money["net"], 2)
    return {**{k: round(v, 2) for k, v in out.items()}, "import_kwh": round(sum(c["import_kwh"] for c in summary), 1),
            "partial": [k for k in partial if any(community_active(c, k) for c in cfg.communities)],
            **community_state(members, whole, this)}


def community_effects(cfg: EconomyConfig, buckets: dict[str, dict], price, tz_name: str, gridfees=None,
                      today: date | None = None) -> tuple[dict, list]:
    """Wirkung der Energiegemeinschaften je Monat (in €) und Zusammenfassung je Gemeinschaft.
    Einspeisung an die Gemeinschaft wird mit deren Vergütung statt mit dem Einspeisetarif bewertet; Bezug aus der
    Gemeinschaft ersetzt den Energiepreis des Lieferanten (zzgl. Netzentgelt-Ersparnis) und kostet den
    Gemeinschaftspreis. Die Netzentgelt-Ersparnis je kWh kommt – ohne eigenen Wert – automatisch aus den
    Netzentgelten des Monats. Monate, für die die Gemeinschaft noch keine Werte geliefert hat, stehen in „pending“
    und werden neu gerechnet, sobald die Werte (auch verspätet) eintreffen."""
    tz = ZoneInfo(tz_name)
    per: dict[str, float] = {}
    summary = []
    for c in cfg.communities:
        tot = {"name": c.name, "kind": c.kind, "from_date": c.from_date, "to_date": c.to_date, "import_kwh": 0.0,
               "export_kwh": 0.0, "paid": 0.0, "received": 0.0, "zero_kwh": 0.0, "zero_income": 0.0, "effect": 0.0,
               "months": len(c.months), "grid_saving": 0.0, "grid_saving_auto": not c.grid_saving_ct,
               "pending": community_pending(c, today) if today else [], "export_by_month": {},
               "export_kwh_by_month": {}, "import_effect_by_month": {}}
        for m in c.months:
            b = buckets.get(m.month, {})
            mid = datetime(int(m.month[:4]), int(m.month[5:7]), 15, 12, tzinfo=tz).timestamp()
            exp_kwh = b.get("grid_export", 0.0) / 1000
            plan_exp = (b.get("cost_export_revenue", 0.0) / exp_kwh) if exp_kwh > 0.5 else \
                price("grid_export", mid) / 100                                     # € je kWh
            ip = active_plan(cfg.import_tariffs, date(int(m.month[:4]), int(m.month[5:7]), 15))
            if ip is not None and ip.energy_ct is not None:
                energy = ip.energy_ct / 100
            else:   # Aufschlag bzw. automatische Netzentgelte fallen auch beim Bezug aus der Gemeinschaft an
                add = ip.add_ct if ip is not None and ip.kind in ("url", "spot") else 0.0
                gp = getattr(price, "grid_part", None)
                energy = (price("grid_import", mid) - add - (gp(mid) if gp else 0.0)) / 100
            received, paid = community_amounts(c, m)
            zp = zero_price(c, m.month)
            zero_income = m.export_free_kwh * zp.ct / 100 if zp else 0.0      # vom Empfänger bezahlt
            gs = c.grid_saving_ct or None
            if gs is None and gridfees is not None and hasattr(gridfees, "community_saving_ct"):
                gs = gridfees.community_saving_ct(date(int(m.month[:4]), int(m.month[5:7]), 1), c.kind, c.grid_scope)
            grid_saving = m.import_kwh * (gs or 0.0) / 100
            tot["grid_saving"] += grid_saving
            eff_exp = received + zero_income - m.export_kwh * plan_exp   # Einspeisung: Gemeinschaft statt Tarif
            tot["export_by_month"][m.month] = tot["export_by_month"].get(m.month, 0.0) + received + zero_income
            tot["export_kwh_by_month"][m.month] = tot["export_kwh_by_month"].get(m.month, 0.0) + m.export_kwh
            eff_imp = m.import_kwh * energy + grid_saving - paid         # Bezug: Gemeinschaft statt Lieferant
            tot["import_effect_by_month"][m.month] = tot["import_effect_by_month"].get(m.month, 0.0) + eff_imp
            eff = eff_exp + eff_imp
            per[m.month] = per.get(m.month, 0.0) + eff
            tot["import_kwh"] += m.import_kwh
            tot["export_kwh"] += m.export_kwh
            tot["paid"] += paid
            tot["received"] += received
            tot["zero_kwh"] += m.export_free_kwh
            tot["zero_income"] += zero_income
            tot["effect"] += eff
        summary.append({k: round(v, 2) if isinstance(v, float) else v for k, v in tot.items()})
    return per, summary


def feed_in_income(buckets: dict[str, dict], eg_summary: list[dict], m_first: str, m_last: str) -> dict:
    """Erträge aus allen Einspeisungen (Netz-Tarif bzw. OeMAG/tatsächlich ausbezahlt und Energiegemeinschaften) von
    m_first bis m_last (JJJJ-MM). Was an eine Gemeinschaft geht, zählt mit deren Gutschrift statt mit dem Tarif."""
    kwh = grid = comm = comm_kwh = 0.0
    for k, b in buckets.items():
        if m_first <= k <= m_last:
            kwh += b.get("grid_export", 0.0) / 1000
            grid += b.get("cost_export_revenue", 0.0)
    for c in eg_summary:
        for k, eur in c.get("export_by_month", {}).items():
            if m_first <= k <= m_last:
                comm += eur
    for k, b in buckets.items():                        # Tarif-Erlös der an Gemeinschaften gelieferten kWh abziehen
        if not (m_first <= k <= m_last):
            continue
        exp = b.get("grid_export", 0.0) / 1000
        ce = sum(c.get("export_kwh_by_month", {}).get(k, 0.0) for c in eg_summary)
        if exp > 0.5 and ce > 0:
            grid -= b.get("cost_export_revenue", 0.0) * min(1.0, ce / exp)
            comm_kwh += min(ce, exp)
    total = grid + comm
    return {"total": round(total, 2), "grid": round(grid, 2), "communities": round(comm, 2), "kwh": round(kwh, 1),
            "community_kwh": round(comm_kwh, 1), "avg_ct": round(100 * total / kwh, 2) if kwh > 0.5 else None}


def community_pending(c, today: date) -> list[str]:
    """Abgeschlossene Monate der Mitgliedschaft (letzte 12), für die noch keine Werte der Gemeinschaft vorliegen."""
    have = {m.month for m in c.months}
    out = []
    m = today.replace(day=1)
    for _ in range(12):
        m = (m - timedelta(days=1)).replace(day=1)
        k = m.strftime("%Y-%m")
        if c.from_date[:7] <= k and (c.to_date is None or c.to_date[:7] >= k) and k not in have:
            out.append(k)
    return sorted(out)


def community_amounts(c, m) -> tuple[float, float]:
    """Gutschrift für die Einspeisung und Kosten für den Bezug eines Monats in € – laut Abrechnung, sonst
    berechnet wie in den EG-Abrechnungen: Menge × (Preis − Servicegebühr), USt. auf Gebühren bzw. auf den Bezug.
    Verschenkte kWh („Zero“) bringen nichts und kosten keine Gebühr."""
    vat = c.vat_pct / 100
    paid_kwh = max(0.0, m.export_kwh - m.export_free_kwh)
    received = m.export_eur if m.export_eur is not None else \
        paid_kwh * (c.export_ct * (1 + c.export_vat_pct / 100) - c.export_fee_ct * (1 + vat)) / 100
    paid = m.import_eur if m.import_eur is not None else \
        m.import_kwh * (c.import_ct + c.import_fee_ct) * (1 + vat) / 100
    return received, paid


def lost_credit_ct(c) -> float:
    """Gutschrift je kWh, die für verschenkte Energie entgeht: Preis inkl. USt. − Servicegebühr inkl. USt."""
    return max(0.0, c.export_ct * (1 + c.export_vat_pct / 100) - c.export_fee_ct * (1 + c.vat_pct / 100))


def zero_price(c, month: str):
    """Zero-Tarif des Monats (JJJJ-MM) oder None."""
    return active_plan(c.zero_prices, date(int(month[:4]), int(month[5:7]), 15))


def zero_key(community: str, month: str) -> str:
    return f"{community}|{month}"


def zero_report(cfg: EconomyConfig, year: int | None = None, paid: dict | None = None) -> dict:
    """Verschenkte Energie (Zero) je Gemeinschaft und Monat – Grundlage für die Weiterverrechnung an den Empfänger.

    Die Menge stammt aus dem Beleg (PDF-Zeile „Zero“), sonst aus der Gutschrift zurückgerechnet („geschätzt“).
    Betrag = kWh × Zero-Tarif des Monats (ohne USt.). Ohne Zero-Tarif wird nichts verrechnet; zur Orientierung
    steht die entgangene Vergütung daneben. paid: {"Gemeinschaft|JJJJ-MM": "JJJJ-MM-TT"} – bereits bezahlte Monate."""
    paid = paid or {}
    rows, years = [], set()
    groups: dict[str, dict] = {}
    for c in cfg.communities:
        g = groups.setdefault(c.name, {"community": c.name, "recipient": c.zero_recipient, "kwh": 0.0, "export_kwh": 0.0,
                                       "amount": 0.0, "lost": 0.0, "paid_amount": 0.0, "months": 0, "paid_months": 0,
                                       "estimated": 0, "unpriced": 0,
                                       "prices": [p.model_dump() for p in sorted(c.zero_prices, key=lambda p: p.from_date)]})
        for m in c.months:
            if m.export_free_kwh <= 0:
                continue
            y = int(m.month[:4])
            years.add(y)
            if year is not None and y != year:
                continue
            from_doc = m.source == "pdf" or bool(m.refs)
            plan = zero_price(c, m.month)
            amount = m.export_free_kwh * plan.ct / 100 if plan else 0.0
            lost = m.export_free_kwh * lost_credit_ct(c) / 100
            rows.append({"community": c.name, "month": m.month, "kwh": round(m.export_free_kwh, 3),
                         "export_kwh": round(m.export_kwh, 3),
                         "share_pct": round(100 * m.export_free_kwh / m.export_kwh, 1) if m.export_kwh else None,
                         "ct": plan.ct if plan else None, "tariff": (plan.label or "Zero-Tarif") if plan else None,
                         "amount": round(amount, 2), "lost": round(lost, 2),
                         "basis": "Beleg" if from_doc else "geschätzt", "refs": list(m.refs), "source": m.source,
                         "paid": paid.get(zero_key(c.name, m.month))})
            if rows[-1]["paid"]:
                g["paid_amount"] += amount
                g["paid_months"] += 1
            g["kwh"] += m.export_free_kwh
            g["export_kwh"] += m.export_kwh
            g["amount"] += amount
            g["lost"] += lost
            g["months"] += 1
            g["estimated"] += 0 if from_doc else 1
            g["unpriced"] += 0 if plan else 1
    totals = [{**g, **{k: round(g[k], 3 if k.endswith("kwh") else 2)
                       for k in ("kwh", "export_kwh", "amount", "lost", "paid_amount")},
               "open_amount": round(g["amount"] - g["paid_amount"], 2),
               "share_pct": round(100 * g["kwh"] / g["export_kwh"], 1) if g["export_kwh"] else None}
              for g in groups.values() if g["months"]]
    rows.sort(key=lambda r: (r["month"], r["community"]))
    return {"year": year, "years": sorted(years, reverse=True), "rows": rows, "totals": totals}


def zero_csv(rep: dict) -> str:
    """Aufstellung als CSV für Excel (Trennzeichen „;“, Dezimalkomma). Ohne Umsatzsteuer."""
    def n(v, d=2):
        return "" if v is None else f"{v:.{d}f}".replace(".", ",")
    lines = [("Gemeinschaft;Monat;Zero kWh;Einspeisung kWh;Anteil %;Zero-Tarif ct/kWh;Betrag €;"
              "Grundlage;Belegnummern;Bezahlt am")]
    for r in rep["rows"]:
        lines.append(";".join([r["community"].replace(";", ","), r["month"], n(r["kwh"], 3), n(r["export_kwh"], 3),
                               n(r["share_pct"], 1), n(r["ct"], 4), n(r["amount"]),
                               "lt. Beleg" if r["basis"] == "Beleg" else "geschätzt", " ".join(r["refs"]),
                               r.get("paid") or ""]))
    for t in rep["totals"]:
        lines.append(";".join([f"Summe {t['community']}".replace(";", ","), "", n(t["kwh"], 3), n(t["export_kwh"], 3),
                               n(t["share_pct"], 1), "", n(t["amount"]), "", "",
                               f"offen {n(t['open_amount'])}"]))
    return "\ufeff" + "\r\n".join(lines) + "\r\n"


def community_fee(cfg: EconomyConfig, ms: date, me: date) -> float:
    """Mitgliedsbeiträge der Gemeinschaften für den Monat [ms, me)."""
    fee = 0.0
    for c in cfg.communities:
        if c.from_date < me.isoformat() and (c.to_date is None or c.to_date >= ms.isoformat()):
            fee += c.annual_fee / 12
    return fee


def calculate(db, cfg: EconomyConfig, price, tz_name: str, now: float, gridfees=None, price_grid=None) -> dict:
    """Wirtschaftlichkeitsrechnung. price(key, ts) -> ct/kWh (Preise aus „Strompreise“, nur für den Bezug)."""
    tz = ZoneInfo(tz_name)
    invs = sorted(cfg.investments, key=lambda i: i.date)
    if not invs:
        return {"configured": False}
    data = load_data(db, cfg)
    price = tariff_price(cfg, price, tz_name, data, getattr(gridfees, "kwh_ct", None), price_grid)
    today = datetime.fromtimestamp(now, tz).date()
    first = date.fromisoformat(invs[0].date)
    m0 = first.replace(day=1)
    n_months = cfg.lifetime_years * 12

    def ts(d: date) -> float:
        return datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()

    # gemessener Vorteil je Monat seit der ersten Investition
    starts = [r[0][0] for k in db.keys("energy", "site:")
              if (r := db.rows("SELECT MIN(bucket) FROM energy WHERE key=?", (k,)))]
    data_start = min(starts) if starts else None
    measured: dict[str, float] = {}
    measured_total = 0.0
    buckets: dict[str, dict] = {}
    if data_start is not None and now > ts(m0):
        rep = energy_report(db, ts(m0), now, "month", tz_name, price, devices=False)
        for b in rep["buckets"]:
            v = b.get("cost_without_pv", 0.0) - b.get("cost_import_cost", 0.0) + b.get("cost_export_revenue", 0.0)
            measured[b["t"]] = v
            buckets[b["t"]] = b
        measured_total = _benefit(rep.get("costs"))
    # Energiegemeinschaften: Einspeisung und Bezug teilen sich auf Gemeinschaften und Tarif (Rest) auf
    eg_month, eg_summary = community_effects(cfg, buckets, price, tz_name, gridfees, today)
    for k, v in eg_month.items():
        if k in measured or (date.fromisoformat(k + "-01") <= today and k >= m0.strftime("%Y-%m")):
            measured[k] = measured.get(k, 0.0) + v
            measured_total += v

    # Netzentgelte (ab 2027): Ersparnis durch PV/Speicher/Peak Shaving gegenüber „ohne Anlage“
    gf_months = []
    if gridfees is not None:
        try:
            gf_months = gridfees.months(m0, today)
        except Exception:                                   # noqa: BLE001 – fehlende Daten nicht fatal
            gf_months = []
        unclear = set()
        for g in gf_months:
            # Bezugstarif ist ein Gesamtpreis (Netzentgelte enthalten): die arbeitsabhängige Ersparnis steckt schon in
            # „Ersparnis Eigenverbrauch“ – nur der Leistungsanteil kommt dazu (sonst doppelt gezählt)
            ip = active_plan(cfg.import_tariffs, date.fromisoformat(g["month"] + "-15"))
            if ip is not None and ip.grid_included and not g.get("included"):
                g["saving_extra_eur"] = g["saving_power_eur"]
                g["included"] = True
                g["included_by"] = "tariff"
            elif ip is not None and not g.get("included") and not ip.grid_auto and ip.kind != "prices" \
                    and g["saving_extra_eur"] > 1:
                unclear.add(ip.label or ip.from_date)
            measured[g["month"]] = measured.get(g["month"], 0.0) + g["saving_extra_eur"]
            measured_total += g["saving_extra_eur"]

    # Kostenstellen (z. B. Heizung): Eigenverbrauch dieser Geräte zählt nicht als Ersparnis zum Strompreis
    w0 = max(float(data_start), now - 365 * 86400) if data_start is not None else None
    cc = costcenters.calculate(db, cfg.cost_centers, price, tz_name, ts(m0), now, gf_months, w0)
    for k, v in cc["by_month"].items():
        measured[k] = measured.get(k, 0.0) + v
        measured_total += v

    # Vorteil je Jahr für die Prognose
    rate, basis, days = None, None, 0.0
    hints = []
    if not cfg.export_tariffs and not cfg.export_actual and not data.get("oemag"):
        hints.append("Kein Einspeisetarif eingetragen – eingespeiste Energie wird mit 0 ct/kWh bewertet.")
    for c in eg_summary:
        if c["pending"]:
            hints.append(f"{c['name']}: noch keine Werte für {', '.join(c['pending'])} – diese Monate werden automatisch "
                         "nachgerechnet, sobald die Gemeinschaft sie liefert (bis dahin zählt der ganze Bezug zum Tarif).")
    for p in cfg.import_tariffs:
        if p.grid_auto and p.kind in ("url", "spot") and p.add_ct >= 5:
            hints.append(f"Bezugstarif {p.label or p.from_date}: Netzentgelte werden automatisch addiert, der Aufschlag "
                         f"von {p.add_ct:.2f} ct/kWh wohl zusätzlich – enthält er noch Netzentgelte, auf den "
                         "Händleraufschlag reduzieren.")
    if gridfees is not None and gf_months and unclear:
        names = sorted(unclear)
        hints.append(f"Bezugstarif {', '.join(names[:3])}{' …' if len(names) > 3 else ''}: Die Netzentgelt-Ersparnis wird "
                     "zusätzlich zum Tarifpreis gezählt. Ist der Preis ein Gesamtpreis mit Netzentgelten und Abgaben, "
                     "beim Tarif „Preis enthält Netzentgelte“ anhaken – sonst ist der Vorteil doppelt gezählt.")
    if cfg.expected_benefit is not None:
        rate, basis = float(cfg.expected_benefit), "manuell eingetragen"
    elif data_start is not None:
        days = (now - w0) / 86400
        if days >= 7:
            rep = energy_report(db, w0, now, "month", tz_name, price, devices=False)
            eg = 0.0
            for k, v in eg_month.items():                   # Gemeinschaften im Zeitraum (anteilig im 1. Monat)
                ms_ = date.fromisoformat(k + "-01")
                a, b_ = ts(ms_), ts(_month_add(ms_, 1))
                eg += v * max(0.0, min(b_, now) - max(a, w0)) / (b_ - a)
            gf = 0.0                                        # Netzentgelt-Ersparnis im Zeitraum (anteilig)
            for g in gf_months:
                ms_ = date.fromisoformat(g["month"] + "-01")
                a, b_ = ts(ms_), ts(_month_add(ms_, 1))
                gf += g["saving_extra_eur"] * max(0.0, min(b_, now) - max(a, w0)) / max(1.0, min(b_, now) - a)
            rate = (_benefit(rep.get("costs")) + eg + gf + cc["window"]) / days * 365
            basis = "gemessen, letzte 365 Tage" if days >= 360 else \
                f"hochgerechnet aus {days:.0f} Tagen – saisonabhängig, nach einem vollen Jahr genauer"
    if rate is None:
        hints.append("Noch zu wenige Messdaten für eine Prognose – erwarteten Jahresvorteil eintragen.")
    last_inv = date.fromisoformat(invs[-1].date)
    if cfg.expected_benefit is None and rate is not None and data_start is not None:
        since = (today - last_inv).days
        if 0 <= since < 365 and ts(last_inv) > data_start:
            hints.append(f"Die letzte Erweiterung ({invs[-1].label or invs[-1].date}) ist erst seit {since} Tagen in "
                         "den Messdaten; die Prognose enthält ihren Vorteil nur anteilig. Bei Bedarf den erwarteten "
                         "Jahresvorteil eintragen.")
    if any(date.fromisoformat(i.date) > today for i in invs):
        hints.append("Geplante Investitionen (Datum in der Zukunft) sind enthalten, ihr Zusatznutzen aber erst, "
                     "wenn er gemessen wird oder als erwarteter Jahresvorteil eingetragen ist.")

    g = cfg.price_increase_pct / 100
    cur_m = today.replace(day=1)
    months, cum, flows = [], 0.0, []
    cum_inv = cum_ben = cum_cost = 0.0
    for i in range(n_months):
        ms = _month_add(m0, i)
        me = _month_add(m0, i + 1)
        key = ms.strftime("%Y-%m")
        inv = sum(x.amount - x.subsidy for x in invs if ms <= date.fromisoformat(x.date) < me)
        ben, proj = measured.get(key, 0.0), 0.0
        if i == 0:
            ben += cfg.benefit_before
        if rate is not None and me > today:
            month_len = (me - ms).days
            part = (me - max(ms, today)).days / month_len if ms <= today else 1.0
            years_ahead = max(0.0, (ts(ms) - now) / YEAR_S)
            proj = rate / 12 * part * (1 + g) ** years_ahead
        cost = cfg.annual_costs / 12 + community_fee(cfg, ms, me)
        net = ben + proj - cost - inv
        cum += net
        cum_inv += inv
        cum_ben += ben + proj
        cum_cost += cost
        flows.append(net)
        months.append({"t": key, "ts": int(ts(ms)), "invest": round(inv, 2), "benefit": round(ben, 2),
                       "projected": round(proj, 2), "costs": round(cost, 2), "net": round(net, 2),
                       "cum": round(cum, 2), "cum_invest": round(cum_inv, 2),
                       "cum_return": round(cum_ben - cum_cost, 2), "future": ms > cur_m,
                       "pending": [c["name"] for c in eg_summary if key in c["pending"]]})

    # Amortisation: ab wann bleibt der Saldo dauerhaft ≥ 0?
    payback = None
    if months[-1]["cum"] >= 0:
        k = len(months) - 1
        while k > 0 and months[k - 1]["cum"] >= 0:
            k -= 1
        prev = months[k - 1]["cum"] if k > 0 else -months[0]["invest"]
        step = months[k]["cum"] - prev
        frac = min(1.0, max(0.0, -prev / step)) if step > 0 else 0.0
        ms = date.fromisoformat(months[k]["t"] + "-01")
        pd = ms + timedelta(days=round(frac * (_month_add(ms, 1) - ms).days))
        payback = {"date": pd.isoformat(), "years": round((pd - first).days / 365.25, 1),
                   "reached": pd <= today}

    total_inv = sum(x.amount - x.subsidy for x in invs)
    annual_cost = cfg.annual_costs + 12 * community_fee(cfg, today.replace(day=1), _month_add(today, 1))
    for k, why in sorted(price.missing.items()):
        if why.startswith("kein Einspeisetarif") and buckets.get(k, {}).get("grid_export", 0.0) < 500:
            continue                                        # Monat ohne nennenswerte Einspeisung (z. B. vor der PV)
        if k <= today.strftime("%Y-%m"):
            hints.append(f"{k}: {why} – betroffene Stunden sind mit 0 ct bewertet.")
            if len(hints) > 12:
                break
    for month in sorted({mm.month for c in cfg.communities for mm in c.months}):
        if buckets.get(month):
            e_kwh = buckets[month].get("grid_export", 0.0) / 1000
            if sum(x.export_kwh for cc in cfg.communities for x in cc.months if x.month == month) > e_kwh * 1.02 + 1:
                hints.append(f"{month}: An die Gemeinschaften gemeldete Einspeisung ist größer als die gemessene "
                             f"({e_kwh:.0f} kWh) – Werte prüfen.")
    feed = feed_in_income(buckets, eg_summary, m0.strftime("%Y-%m"), today.strftime("%Y-%m"))
    paid = measured_total + cfg.benefit_before - sum(m["costs"] for m in months if not m["future"]) + \
        next((m["costs"] * (1 - (today.day - 1) / 30.4) for m in months if m["t"] == today.strftime("%Y-%m")), 0.0)
    r_m = irr(flows)
    years: dict[str, dict] = {}
    for m in months:
        y = years.setdefault(m["t"][:4], {"year": int(m["t"][:4]), "invest": 0.0, "benefit": 0.0, "projected": 0.0,
                                           "costs": 0.0, "cum": 0.0, "future": True})
        for k in ("invest", "benefit", "projected", "costs"):
            y[k] = round(y[k] + m[k], 2)
        y["cum"] = m["cum"]
        y["future"] = y["future"] and m["future"]
    return {
        "configured": True,
        "first": first.isoformat(),
        "end": _month_add(m0, n_months).isoformat(),
        "invest_total": round(total_inv, 2),
        "invest_until_now": round(sum(x.amount - x.subsidy for x in invs if date.fromisoformat(x.date) <= today), 2),
        "measured_benefit": round(measured_total, 2),
        "returned": round(paid, 2),                       # Vorteil − laufende Kosten bis heute
        "feed_in": feed,                                  # Erträge aus allen Einspeisungen bis heute
        "amortized_pct": round(100 * paid / total_inv, 1) if total_inv > 0 else None,
        "annual_benefit": round(rate, 2) if rate is not None else None,
        "annual_basis": basis,
        "annual_net": round(rate - annual_cost, 2) if rate is not None else None,
        "roi_pct": round(100 * (rate - annual_cost) / total_inv, 2) if rate is not None and total_inv > 0
        else None,
        "irr_pct": round(100 * ((1 + r_m) ** 12 - 1), 2) if r_m is not None else None,
        "profit_end": months[-1]["cum"],
        "payback": payback,
        "data_start": int(data_start) if data_start is not None else None,
        "hints": hints,
        "tariffs": {"import_now": round(price("grid_import", now), 4), "export_now": round(price("grid_export", now), 4),
                    "import_parts": import_parts(cfg, price, gridfees, now, today),
                    "import_source": plan_name(active_plan(cfg.import_tariffs, today)) or "wie unter Strompreise",
                    "export_source": export_source(cfg, data, tz_name, today)},
        "export_months": export_months(cfg, data, price, tz_name, first, today, buckets),
        "split": split_months(cfg, buckets, first, today),
        "communities": eg_summary,
        "cost_centers": cc["centers"],
        "grid_fees": gf_months,
        "months": months,
        "years": list(years.values()),
    }


def export_months(cfg: EconomyConfig, data: dict, price, tz_name: str, first: date, today: date,
                  buckets: dict[str, dict] | None = None) -> list[dict]:
    """Monate seit der ersten Investition (neueste zuerst): gültiger Einspeisetarif, Rechenwert (Mitte des
    Monats bzw. heute), Marktpreis des Quartals (zum Vergleich), OeMAG-Gutschrift, von Hand eingetragen
    und verwendet; dazu die gemessene Einspeisung zum Abgleich mit der Gutschrift."""
    tz = ZoneInfo(tz_name)
    mk = {datetime.fromtimestamp(t, tz).date().isoformat(): c for t, c in data["market"]}
    actual = {p.date: p.ct for p in cfg.export_actual}
    oem = data.get("oemag") or {}
    oemag_est = oemag_estimator(data, tz)
    buckets = buckets or {}
    out, m = [], first.replace(day=1)
    # Monate vor der ersten Investition, für die es Gutschriften gibt, auch zeigen
    if oem:
        m = min(m, date.fromisoformat(min(oem)))
    while m <= today.replace(day=1):
        ref = min(today, m.replace(day=15))
        p = active_plan(cfg.export_tariffs, ref)
        q = quarter_start(m)
        mp = mk.get(q.isoformat())                       # Marktpreis immer zum Vergleich zeigen
        auto = None
        if p is not None:
            if p.kind == "spot":                          # Mittel der Stundenpreise im Monat
                st = data["spot"].get(p.market, ([], []))
                a = datetime(m.year, m.month, 1, tzinfo=tz).timestamp()
                b = datetime(_month_add(m, 1).year, _month_add(m, 1).month, 1, tzinfo=tz).timestamp()
                vals = [c for t, c in zip(*st) if a <= t < b]
                auto = round(sum(vals) / len(vals) * p.factor + p.add_ct, 4) if vals else None
            else:
                t = datetime(ref.year, ref.month, ref.day, 12, tzinfo=tz).timestamp()
                auto = round(price.plan_value(p, "grid_export", t, ref), 4)
        k = m.isoformat()
        o = oem.get(k)
        name, kind = plan_name(p), p.kind if p else None
        if p is None and o:
            name, kind = "OeMAG-Gutschrift", "oemag"
        elif p is None and (est := oemag_est(m)) is not None:
            auto = est[0]
            name, kind = f"OeMAG vorläufig (Marktpreis × {est[1] * 100:.0f} %)", "oemag_estimate"
        meas = buckets.get(m.strftime("%Y-%m"), {}).get("grid_export")
        # Einspeisung an Energiegemeinschaften kauft nicht die OeMAG – für den Abgleich abziehen
        eg_kwh = sum(x.export_kwh for c in cfg.communities for x in c.months if x.month == m.strftime("%Y-%m"))
        if k in actual:
            used, source = actual[k], "manual"
        elif o and o.get("ct") is not None:
            used, source = o["ct"], "oemag"
        else:
            used, source = (auto if auto is not None else 0.0), "tariff"
        out.append({"month": m.strftime("%Y-%m"), "start": k, "quarter": f"{q.year}-Q{(q.month - 1) // 3 + 1}",
                    "quarter_first": m == q, "plan": name, "kind": kind,
                    "market_ct": mp, "share_pct": p.share_pct if p is not None and p.kind == "market" else None,
                    "auto_ct": auto, "actual_ct": actual.get(k), "used_ct": used, "source": source,
                    "oemag": {"ct": o["ct"], "kwh": o["kwh"], "eur": o["eur"], "split": o["split"], "full": o["full"],
                              "refs": o["refs"]} if o else None,
                    "measured_kwh": round(meas / 1000, 1) if meas is not None else None,
                    "community_kwh": round(eg_kwh, 1),
                    "rest_kwh": round(meas / 1000 - eg_kwh, 1) if meas is not None else None,
                    "current": m == today.replace(day=1)})
        m = _month_add(m, 1)
    return out[::-1]


def split_months(cfg: EconomyConfig, buckets: dict[str, dict], first: date, today: date) -> list[dict]:
    """Aufteilung je Monat (neueste zuerst): gemessene Einspeisung/Bezug, davon je Gemeinschaft, Rest über Tarif."""
    out, m = [], first.replace(day=1)
    while m <= today.replace(day=1):
        k = m.strftime("%Y-%m")
        b = buckets.get(k, {})
        exp, imp = b.get("grid_export", 0.0) / 1000, b.get("grid_import", 0.0) / 1000
        eg = []
        for c in cfg.communities:
            mm = next((x for x in c.months if x.month == k), None)
            if mm is not None:
                eg.append({"name": c.name, "export_kwh": mm.export_kwh, "import_kwh": mm.import_kwh})
        out.append({"month": k, "export_kwh": round(exp, 1), "import_kwh": round(imp, 1), "communities": eg,
                    "export_rest_kwh": round(exp - sum(e["export_kwh"] for e in eg), 1),
                    "import_rest_kwh": round(imp - sum(e["import_kwh"] for e in eg), 1)})
        m = _month_add(m, 1)
    return out[::-1]
