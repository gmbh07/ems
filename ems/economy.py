"""Wirtschaftlichkeit: Amortisation und Rendite der Anlage.

Grundlage sind die erfassten Investitionen (Erstanlage und spätere Erweiterungen, jeweils mit Datum) und der
gemessene Vorteil aus der Kostenrechnung: was der Verbrauch ohne Anlage gekostet hätte, abzüglich der tatsächlichen
Netto-Stromkosten (Bezug − Einspeiseerlös). Für die Zukunft wird der Vorteil der letzten 365 Tage (oder ein
eingetragener Erwartungswert) fortgeschrieben, optional mit jährlicher Strompreisänderung.

Gerechnet wird in Monatsschritten über den Betrachtungszeitraum ab der ersten Investition:
  Saldo = Σ Vorteil − Σ laufende Kosten − Σ Investitionen
Amortisiert ist die Anlage ab dem Monat, ab dem der Saldo dauerhaft ≥ 0 bleibt. Eine Erweiterung erhöht die
Investition zu ihrem Datum und verschiebt so die Amortisation; ihr zusätzlicher Vorteil fließt über die Messwerte ein.
"""
from __future__ import annotations

import bisect
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .config import EconomyConfig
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


def quarter_start(d: date) -> date:
    return date(d.year, (d.month - 1) // 3 * 3 + 1, 1)


def market_rows(db) -> list[tuple[int, float]]:
    return [(r["ts"], r["ct"]) for r in db.query("SELECT ts, ct FROM prices WHERE key=? ORDER BY ts", (MARKET_KEY,))]


def tariff_price(cfg: EconomyConfig, price, tz_name: str, market: list[tuple[int, float]] | None = None):
    """Preisfunktion für die Wirtschaftlichkeit.
    Bezug: eigene Tarifperioden, sonst die Preise aus „Strompreise“.
    Einspeisung – absichtlich unabhängig von „Strompreise“:
      manual: eigene Tarifperioden (ohne Eintrag 0 ct)
      market: je Quartal der per Hand eingetragene tatsächliche Wert, sonst Marktpreis × Anteil (60-%-Regel);
              ohne veröffentlichten Marktpreis gilt der letzte bekannte."""
    tz = ZoneInfo(tz_name)
    share = cfg.market_share_pct / 100
    mk = ([t for t, _ in market or []], [c for _, c in market or []])
    actual = {p.date: p.ct for p in cfg.export_actual}

    def export_market(t):
        d = datetime.fromtimestamp(t, tz).date()
        mon = d.replace(day=1).isoformat()
        if mon in actual:                           # tatsächlich ausbezahlt in diesem Monat
            return actual[mon]
        q = quarter_start(d)
        if not mk[0]:
            return 0.0
        i = bisect.bisect_right(mk[0], datetime(q.year, q.month, 1, tzinfo=tz).timestamp()) - 1
        return mk[1][max(i, 0)] * share

    def steps(periods):
        rows = sorted((datetime.fromisoformat(p.date).replace(tzinfo=tz).timestamp(), p.ct) for p in periods)
        return [t for t, _ in rows], [c for _, c in rows]
    imp, exp = steps(cfg.import_prices), steps(cfg.export_prices)

    def at(st, t):
        i = bisect.bisect_right(st[0], t) - 1
        return st[1][max(i, 0)]                     # vor dem ersten Eintrag: erster Preis

    def fn(key, t):
        if key == "grid_export":
            if cfg.export_source == "market":
                return export_market(t)
            return at(exp, t) if exp[0] else 0.0
        return at(imp, t) if imp[0] else price(key, t)
    return fn


def calculate(db, cfg: EconomyConfig, price, tz_name: str, now: float) -> dict:
    """Wirtschaftlichkeitsrechnung. price(key, ts) -> ct/kWh (Preise aus „Strompreise“, nur für den Bezug)."""
    tz = ZoneInfo(tz_name)
    invs = sorted(cfg.investments, key=lambda i: i.date)
    if not invs:
        return {"configured": False}
    market = market_rows(db)
    price = tariff_price(cfg, price, tz_name, market)
    today = datetime.fromtimestamp(now, tz).date()
    first = date.fromisoformat(invs[0].date)
    m0 = first.replace(day=1)
    n_months = cfg.lifetime_years * 12

    def ts(d: date) -> float:
        return datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()

    # gemessener Vorteil je Monat seit der ersten Investition
    row = db.one("SELECT MIN(bucket) AS b FROM energy WHERE key LIKE 'site:%'")
    data_start = row["b"] if row and row["b"] is not None else None
    measured: dict[str, float] = {}
    measured_total = 0.0
    if data_start is not None and now > ts(m0):
        rep = energy_report(db, ts(m0), now, "month", tz_name, price)
        for b in rep["buckets"]:
            v = b.get("cost_without_pv", 0.0) - b.get("cost_import_cost", 0.0) + b.get("cost_export_revenue", 0.0)
            measured[b["t"]] = v
        measured_total = _benefit(rep.get("costs"))

    # Vorteil je Jahr für die Prognose
    rate, basis, days = None, None, 0.0
    hints = []
    if cfg.export_source == "market" and not market and not cfg.export_actual:
        hints.append("Noch kein Marktpreis abgerufen und kein ausbezahlter Wert eingetragen – Einspeisung wird mit "
                     "0 ct/kWh bewertet.")
    if cfg.export_source == "manual" and not cfg.export_prices:
        hints.append("Kein Einspeisetarif eingetragen – eingespeiste Energie wird mit 0 ct/kWh bewertet.")
    if cfg.expected_benefit is not None:
        rate, basis = float(cfg.expected_benefit), "manuell eingetragen"
    elif data_start is not None:
        w0 = max(float(data_start), now - 365 * 86400)
        days = (now - w0) / 86400
        if days >= 7:
            rep = energy_report(db, w0, now, "month", tz_name, price)
            rate = _benefit(rep.get("costs")) / days * 365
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
        cost = cfg.annual_costs / 12
        net = ben + proj - cost - inv
        cum += net
        cum_inv += inv
        cum_ben += ben + proj
        cum_cost += cost
        flows.append(net)
        months.append({"t": key, "ts": int(ts(ms)), "invest": round(inv, 2), "benefit": round(ben, 2),
                       "projected": round(proj, 2), "costs": round(cost, 2), "net": round(net, 2),
                       "cum": round(cum, 2), "cum_invest": round(cum_inv, 2),
                       "cum_return": round(cum_ben - cum_cost, 2), "future": ms > cur_m})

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
    paid = measured_total + cfg.benefit_before - cfg.annual_costs * max(0.0, (now - ts(first)) / YEAR_S)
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
        "amortized_pct": round(100 * paid / total_inv, 1) if total_inv > 0 else None,
        "annual_benefit": round(rate, 2) if rate is not None else None,
        "annual_basis": basis,
        "annual_net": round(rate - cfg.annual_costs, 2) if rate is not None else None,
        "roi_pct": round(100 * (rate - cfg.annual_costs) / total_inv, 2) if rate is not None and total_inv > 0
        else None,
        "irr_pct": round(100 * ((1 + r_m) ** 12 - 1), 2) if r_m is not None else None,
        "profit_end": months[-1]["cum"],
        "payback": payback,
        "data_start": int(data_start) if data_start is not None else None,
        "hints": hints,
        "tariffs": {"import_now": round(price("grid_import", now), 4), "export_now": round(price("grid_export", now), 4),
                    "import_source": "eigener Tarif" if cfg.import_prices else "aus Strompreise"},
        "export_months": export_months(cfg, market, tz_name, first, today),
        "share_pct": cfg.market_share_pct,
        "months": months,
        "years": list(years.values()),
    }


def export_months(cfg: EconomyConfig, market: list[tuple[int, float]], tz_name: str, first: date,
                  today: date) -> list[dict]:
    """Monate seit der ersten Investition (neueste zuerst): Marktpreis des Quartals, Anteil (z. B. 60 %),
    tatsächlich ausbezahlt (je Monat per Hand) und der verwendete Wert."""
    tz = ZoneInfo(tz_name)
    mk = {datetime.fromtimestamp(t, tz).date().isoformat(): c for t, c in market}
    actual = {p.date: p.ct for p in cfg.export_actual}
    keys = sorted(mk)
    out, m = [], first.replace(day=1)
    while m <= today.replace(day=1):
        q = quarter_start(m)
        known = [k for k in keys if k <= q.isoformat()]
        mp = mk.get(q.isoformat())
        share = round(mk[known[-1]] * cfg.market_share_pct / 100, 4) if known else None
        k = m.isoformat()
        out.append({"month": m.strftime("%Y-%m"), "start": k, "quarter": f"{q.year}-Q{(q.month - 1) // 3 + 1}",
                    "quarter_first": m == q, "market_ct": mp, "estimated": mp is None and bool(known),
                    "share_ct": share, "actual_ct": actual.get(k),
                    "used_ct": actual.get(k, share if share is not None else 0.0),
                    "current": m == today.replace(day=1)})
        m = _month_add(m, 1)
    return out[::-1]
