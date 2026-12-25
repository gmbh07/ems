"""Zeiträume vergleichen und Anlage analysieren (Energie → Vergleich & Analyse).

* compare: beliebige Zeiträume (Jahre, gleicher Monat über die Jahre, frei) mit Erzeugung, Verbrauch, Netzbezug,
  Einspeisung, Eigenverbrauch, Autarkie und Kosten nebeneinander.
* analyse: Jahres- und Monatswerte über die ganze Datenbasis und daraus abgeleitete Hinweise – Datenlücken,
  auffällig schwache PV-Monate, Erweiterung bzw. Leistungsverlust, Trend der letzten 12 Monate, Speicherpotenzial,
  Speicher-Wirkungsgrad, Grundlast.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .localday import LocalDays
from .recorder import energy_report

KEYS = ("pv", "home", "grid_import", "grid_export", "battery_charge", "battery_discharge")
MONTHS = ("Jänner", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember")


def _ts(d: date, tz: ZoneInfo) -> float:
    return datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()


def _month_add(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def _kwh(wh: float) -> float:
    return round(wh / 1000, 1)


def _de(v: float, digits: int = 0) -> str:
    s = f"{v:,.{digits}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def _self_used(s: dict) -> float:
    return max(0.0, s.get("pv", 0.0) - s.get("grid_export", 0.0) - s.get("battery_charge", 0.0)) + \
        s.get("battery_discharge", 0.0)


def _home(s: dict) -> float:
    """Verbrauch; ohne Messwert Bezug + selbst genutzter PV-Strom (wie in der Kostenrechnung)."""
    return s["home"] if s.get("home") else s.get("grid_import", 0.0) + _self_used(s)


def _ratios(s: dict) -> dict:
    home, pv = _home(s), s.get("pv", 0.0)
    # Eigenverbrauch = vermiedener Netzbezug (Verbrauch − Bezug), wie in der Kostenrechnung; die PV-Bilanz
    # (PV − Einspeisung ± Speicher) kann bei Werten aus verschiedenen Quellen davon abweichen (→ _gap)
    return {"self_used": max(0.0, home - s.get("grid_import", 0.0)),
            "autarky": round(100 * max(0.0, 1 - s.get("grid_import", 0.0) / home), 1) if home > 0 else None,
            "self_consumption": round(100 * max(0.0, 1 - s.get("grid_export", 0.0) / pv), 1) if pv > 0 else None}


def daily(db, tz: ZoneInfo, start: float | None = None, end: float | None = None) -> dict[date, dict[str, float]]:
    """Wh je Ortstag und Größe (nur Anlagenwerte)."""
    q, args = "SELECT bucket, wh FROM energy WHERE key=?", []
    if start is not None:
        q += " AND bucket >= ?"
        args.append(int(start))
    if end is not None:
        q += " AND bucket < ?"
        args.append(int(end))
    out: dict[date, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    day = LocalDays(tz)
    for k in KEYS:
        for t, wh in db.rows(q + " ORDER BY bucket", (f"site:{k}", *args)):
            out[day(t)][k] += wh
    return out


def _covered(day_vals: dict) -> bool:
    return any(day_vals.get(k) for k in ("grid_import", "pv", "home", "grid_export"))


def _gap(s: dict) -> float:
    """Bilanzabweichung in Wh: Verbrauch − Bezug − (PV − Einspeisung − Laden + Entladen); 0 bei stimmigen Daten."""
    return s.get("home", 0.0) - s.get("grid_import", 0.0) - (s.get("pv", 0.0) - s.get("grid_export", 0.0)
                                                             - s.get("battery_charge", 0.0)
                                                             + s.get("battery_discharge", 0.0))


def _bucket_row(s: dict) -> dict:
    """kWh-Werte eines Abschnitts; s enthält Wh je Größe, „home“ bereits je Tag ergänzt."""
    r = _ratios(s)
    return {**{k: _kwh(s.get(k, 0.0)) for k in KEYS}, "self_used": _kwh(r["self_used"]),
            "autarky": r["autarky"], "self_consumption": r["self_consumption"], "unexplained_kwh": _kwh(_gap(s))}


COSTS = ("import_cost", "export_revenue", "pv_savings", "without_pv")


def _money(c: dict | None) -> dict:
    """Kosten eines Abschnitts mit Vorteil und Abweichung (Verbrauch passt nicht zu Bezug + Eigenverbrauch)."""
    if c is None:
        return {}
    v = {k: round(c.get(k, 0.0), 2) for k in COSTS}
    v["community_saving"] = round(c.get("community_saving", 0.0), 2)       # günstigerer Bezug aus Energiegemeinschaften
    v["benefit"] = round(v["without_pv"] - v["import_cost"] + v["export_revenue"], 2)
    # Vorteil = Ersparnis Eigenverbrauch + Einspeiseerlös + Ersparnis Gemeinschaftsbezug; die Ersparnis ist (Verbrauch − Bezug) × Bezugspreis, der Rest
    # nur Rundung (Datenabweichungen stehen in kWh unter unexplained_kwh)
    v["unexplained"] = round(v["without_pv"] - v["import_cost"] - v["pv_savings"] - v["community_saving"], 2)
    return v


def _series(days: dict, a: date, b: date, group: str, costs: dict | None = None) -> list[dict]:
    """Verlauf innerhalb eines Zeitraums: je Tag oder je Monat (alle Abschnitte, auch ohne Daten).
    costs: Abschnitt → {import_cost, export_revenue, pv_savings, without_pv} in €."""
    acc: dict[str, dict] = {}
    order: list[str] = []
    d = a
    while d < b:
        k = d.isoformat() if group == "day" else d.strftime("%Y-%m")
        if k not in acc:
            acc[k] = {"covered": 0, **{x: 0.0 for x in KEYS}}
            order.append(k)
        v = days.get(d)
        if v:
            for x in KEYS:
                acc[k][x] += v.get(x, 0.0)
            if not v.get("home"):
                acc[k]["home"] += v.get("grid_import", 0.0) + _self_used(v)
            acc[k]["covered"] += _covered(v)
        d += timedelta(days=1)
    return [{"t": k, "covered_days": acc[k]["covered"], **_bucket_row(acc[k]),
             **(_money(costs.get(k, {})) if costs is not None else {})} for k in order]


def _unexplained_kwh(days: dict) -> float:
    """Verbrauch über Bezug + Eigenverbrauch hinaus (nur Tage mit gemessenem Verbrauch), kWh."""
    return _kwh(sum(v["home"] - v.get("grid_import", 0.0) - _self_used(v) for v in days.values() if v.get("home")))


def compare(db, periods: list[dict], tz_name: str, price=None, group: str | None = None,
            communities=None) -> list[dict]:
    """periods: [{label, start: JJJJ-MM-TT, end: JJJJ-MM-TT (ausschließlich)}] → Kennzahlen je Zeitraum.

    group: Auflösung des Verlaufs je Zeitraum („day“ oder „month“); ohne Angabe Tage bis 62 Tage Länge, sonst Monate.
    communities(rep, start, end): rechnet Energiegemeinschaften in die Auswertung ein (economy.add_communities).
    """
    tz = ZoneInfo(tz_name)
    spans = [(date.fromisoformat(p["start"]), date.fromisoformat(p["end"])) for p in periods]
    if group not in ("day", "month"):
        group = "day" if max((b - a).days for a, b in spans) <= 62 else "month"
    out = []
    for p in periods:
        a, b = date.fromisoformat(p["start"]), date.fromisoformat(p["end"])
        if b <= a:
            raise ValueError(f"Zeitraum „{p.get('label') or p['start']}“: Ende liegt vor dem Beginn")
        ta, tb = _ts(a, tz), _ts(b, tz)
        rep = energy_report(db, ta, tb, group, tz_name, price, devices=False)
        eg = communities(rep, ta, tb) if communities is not None and price is not None else None
        costs = None
        if price is not None:
            costs = {bk["t"]: {k: bk.get(f"cost_{k}", 0.0) for k in (*COSTS, "community_saving")} for bk in rep["buckets"]}
        site = {k: rep["site"].get(k, 0.0) for k in KEYS}
        days = daily(db, tz, ta, tb)
        n_days = (b - a).days
        covered = sum(1 for v in days.values() if _covered(v))
        r = _ratios(site)
        out.append({"label": p.get("label") or f"{a.isoformat()} – {(b - timedelta(days=1)).isoformat()}",
                    "start": a.isoformat(), "end": b.isoformat(), "days": n_days, "covered_days": covered,
                    "coverage_pct": round(100 * covered / n_days, 1) if n_days else 0.0,
                    "kwh": {**{k: _kwh(v) for k, v in site.items()}, "home": _kwh(_home(site)),
                            "self_used": _kwh(r["self_used"])},
                    "autarky": r["autarky"], "self_consumption": r["self_consumption"],
                    "costs": {**rep["costs"], **_money(rep["costs"])} if rep.get("costs") else None,
                    "communities": eg, "unexplained_kwh": _unexplained_kwh(days),
                    "group": group, "series": _series(days, a, b, group, costs)})
    return out


def _kwp_at(planes, d: date) -> float:
    iso = d.isoformat()
    return round(sum(p.kwp for p in planes if (not p.valid_from or p.valid_from <= iso)
                     and (not p.valid_to or iso <= p.valid_to)), 2)


def analyse(db, tz_name: str, today: date, planes=(), price=None) -> dict:
    tz = ZoneInfo(tz_name)
    days = daily(db, tz)
    if not days:
        return {"years": [], "months": [], "findings": [], "first": None}
    first = min(days)
    cur_month = today.replace(day=1)
    # Monate
    months: dict[str, dict] = {}
    for d, v in days.items():
        if d >= today:
            continue
        m = months.setdefault(d.strftime("%Y-%m"), {"month": d.strftime("%Y-%m"), "covered": 0,
                                                    **{k: 0.0 for k in KEYS}})
        for k in KEYS:
            m[k] += v.get(k, 0.0)
        m["covered"] += _covered(v)
        if not v.get("home"):                          # Verbrauch ergänzen, wo nur Netzwerte vorliegen
            m["home"] += v.get("grid_import", 0.0) + _self_used(v)
    m_iter = first.replace(day=1)                      # Monate ganz ohne Daten auch aufführen
    while m_iter <= cur_month:
        k = m_iter.strftime("%Y-%m")
        months.setdefault(k, {"month": k, "covered": 0, **{x: 0.0 for x in KEYS}})
        m_iter = _month_add(m_iter, 1)
    months = dict(sorted(months.items()))
    for k, m in months.items():
        ms = date(int(k[:4]), int(k[5:7]), 1)
        me = min(_month_add(ms, 1), today)
        m["days"] = (me - ms).days
        m["complete"] = ms < cur_month
        m["coverage_pct"] = round(100 * m["covered"] / m["days"], 1) if m["days"] else 0.0
        m["kwp"] = _kwp_at(planes, ms + timedelta(days=14)) if planes else 0.0
    # Jahre
    years: dict[int, dict] = {}
    for k, m in sorted(months.items()):
        y = years.setdefault(int(k[:4]), {"year": int(k[:4]), "covered": 0, "days": 0, **{x: 0.0 for x in KEYS}})
        for x in KEYS:
            y[x] += m[x]
        y["covered"] += m["covered"]
        y["days"] += m["days"]
    year_rows = []
    for y in years.values():
        full_days = (date(y["year"] + 1, 1, 1) - date(y["year"], 1, 1)).days
        r = _ratios(y)
        kwp = _kwp_at(planes, date(y["year"], 7, 1)) if planes else 0.0
        cov = round(100 * y["covered"] / full_days, 1)
        year_rows.append({"year": y["year"], **{k: _kwh(y[k]) for k in KEYS}, "self_used": _kwh(r["self_used"]),
                          "autarky": r["autarky"], "self_consumption": r["self_consumption"],
                          "coverage_pct": cov, "complete": y["year"] < today.year and cov >= 90, "kwp": kwp,
                          "specific": round(y["pv"] / 1000 / kwp) if kwp and cov >= 90 else None})
    month_rows = [{"month": k, **_bucket_row(m), "coverage_pct": m["coverage_pct"],
                   "complete": m["complete"], "kwp": m["kwp"]} for k, m in sorted(months.items())]
    findings = _findings(days, months, year_rows, today, planes, price, tz)
    return {"first": first.isoformat(), "years": year_rows, "months": month_rows, "findings": findings,
            "kwp_known": bool(planes and any(p.kwp for p in planes))}


def _f(level: str, title: str, text: str) -> dict:
    return {"level": level, "title": title, "text": text}


def _findings(days, months, years, today: date, planes, price, tz) -> list[dict]:
    out: list[dict] = []
    kwp_known = bool(planes and any(p.kwp for p in planes))
    # 1. Datenlücken (abgeschlossene Monate)
    gaps = [k for k, m in sorted(months.items()) if m["complete"] and m["coverage_pct"] < 80]
    if gaps:
        show = ", ".join(f"{MONTHS[int(k[5:]) - 1]} {k[:4]} ({_de(months[k]['coverage_pct'])} %)" for k in gaps[:8])
        out.append(_f("warn", "Datenlücken", f"In {len(gaps)} Monat{'en' if len(gaps) > 1 else ''} fehlen Werte für mehr "
                      f"als ein Fünftel der Tage: {show}{' …' if len(gaps) > 8 else ''}. Vergleiche und Jahressummen "
                      "sind dort zu niedrig – fehlende Zeiträume lassen sich unter Energie → Datenimport "
                      "nachtragen."))
    # 2. auffällig schwache PV-Monate gegenüber demselben Monat anderer Jahre (spezifisch je kWp, sonst absolut)
    good = {k: m for k, m in months.items() if m["complete"] and m["coverage_pct"] >= 90 and m["pv"] > 0}

    def norm(m):                                              # kWh bzw. kWh je kWp
        return m["pv"] / 1000 / m["kwp"] if kwp_known and m["kwp"] else m["pv"] / 1000
    # Sprünge der Jahreserzeugung (je kWp bzw. absolut) teilen die Jahre in Abschnitte gleicher Anlagengröße;
    # verglichen wird nur innerhalb eines Abschnitts
    full = [y for y in years if y["complete"] and y["pv"] > 0]
    seg, cur = {}, 0
    for a, b in zip(full, full[1:]):
        va = a["specific"] if kwp_known and a["specific"] else a["pv"]
        vb = b["specific"] if kwp_known and b["specific"] else b["pv"]
        seg.setdefault(a["year"], cur)
        if va and (vb > 1.4 * va or vb < 0.6 * va):
            cur += 1
        seg[b["year"]] = cur
    last = max(seg.values(), default=0)

    def segment(year: int) -> int:
        if year in seg:
            return seg[year]
        return last if not full or year > full[-1]["year"] else 0

    weak = []
    for k, m in good.items():
        others = [norm(o) for ok, o in good.items() if ok[5:] == k[5:] and ok != k
                  and segment(int(ok[:4])) == segment(int(k[:4]))]
        if len(others) >= 2:
            med = statistics.median(others)
            if med > 0 and norm(m) < 0.7 * med:
                weak.append((k, m, med, 100 * (1 - norm(m) / med)))
    for k, m, med, pct in sorted(weak, key=lambda w: -w[3])[:5]:
        unit = "kWh/kWp" if kwp_known and m["kwp"] else "kWh"
        ref, val = f"{_de(med, 1 if unit != 'kWh' else 0)} {unit}", f"{_de(norm(m), 1 if unit != 'kWh' else 0)} {unit}"
        out.append(_f("warn", f"PV schwach im {MONTHS[int(k[5:]) - 1]} {k[:4]}",
                      f"{val} – {_de(pct)} % unter dem Mittel desselben Monats in den anderen Jahren ({ref}). "
                      "Mögliche Ursachen: Ausfall von Wechselrichter oder String, Schnee, Verschmutzung, Abschattung, "
                      "Abregelung oder unvollständige Daten."))
    # 3. Erweiterung / Leistungsverlust über ganze Jahre
    if kwp_known:
        spec = [(y["year"], y["specific"]) for y in full if y["specific"]]
        for (ya, a), (yb, b) in zip(spec, spec[1:]):
            if yb == ya + 1 and a and (b > 1.4 * a or b < 0.6 * a):
                out.append(_f("warn", f"Ertrag je kWp {ya} → {yb} sprunghaft",
                              f"{_de(a)} → {_de(b)} kWh/kWp. Stimmt die Anlagengröße? Bei Erweiterung oder Rückbau "
                              "unter Regelung → Prognose die Modulflächen mit „gültig ab/bis“ eintragen – sonst sind "
                              "Ertragsvergleiche und Trend verfälscht."))
                spec = []
                break
        if len(spec) >= 3:
            n = len(spec)
            xs = [s[0] for s in spec]
            ys = [s[1] for s in spec]
            mx, my = sum(xs) / n, sum(ys) / n
            slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
            pct = 100 * slope / my if my else 0.0
            best = max(spec, key=lambda s: s[1])
            lvl = "warn" if pct < -1.5 else "good" if pct > -0.7 else "info"
            out.append(_f(lvl, "Spezifischer Ertrag", f"Ø {_de(my)} kWh je kWp und Jahr ({spec[0][0]}–{spec[-1][0]}), "
                          f"bestes Jahr {best[0]} mit {_de(best[1])} kWh/kWp. Trend {'+' if pct >= 0 else ''}"
                          f"{_de(pct, 1)} % pro Jahr" + (" – deutlich mehr als die übliche Alterung (0,3–0,7 %); "
                                                         "Module und Wechselrichter prüfen lassen." if pct < -1.5
                                                         else " (Wetterschwankungen eingeschlossen).")))
    else:
        for a, b in zip(full, full[1:]):
            if b["year"] == a["year"] + 1 and a["pv"] > 0 and b["pv"] > 1.4 * a["pv"]:
                out.append(_f("info", f"Mehr Erzeugung ab {b['year']}",
                              f"PV {b['year']}: {_de(b['pv'])} kWh gegenüber {_de(a['pv'])} kWh im Jahr davor "
                              f"(+{_de(100 * (b['pv'] / a['pv'] - 1))} %) – wohl eine Erweiterung. Mit den "
                              "Modulflächen (kWp, „gültig ab“) unter Regelung → Prognose vergleicht die Analyse den "
                              "Ertrag je kWp und erkennt Leistungsverluste."))
            elif b["year"] == a["year"] + 1 and b["pv"] < 0.75 * a["pv"]:
                out.append(_f("warn", f"Weniger Erzeugung {b['year']}",
                              f"PV {b['year']}: {_de(b['pv'])} kWh, {_de(100 * (1 - b['pv'] / a['pv']))} % weniger "
                              f"als {a['year']} – Ausfälle oder Abschattung prüfen."))
    # 4. letzte 12 Monate gegenüber den 12 davor
    end = today.replace(day=1)
    l12 = [_month_add(end, -i).strftime("%Y-%m") for i in range(1, 13)]
    p12 = [_month_add(end, -i).strftime("%Y-%m") for i in range(13, 25)]
    if all(k in months and months[k]["coverage_pct"] >= 80 for k in l12 + p12):
        def tot(ks, key):
            return sum(months[k][key] for k in ks)
        parts = []
        for key, name in (("home", "Verbrauch"), ("grid_import", "Netzbezug"), ("grid_export", "Einspeisung"),
                          ("pv", "PV")):
            a, b = tot(p12, key), tot(l12, key)
            if a > 0:
                parts.append(f"{name} {_de(b / 1000)} kWh ({'+' if b >= a else '−'}{_de(abs(100 * (b / a - 1)))} %)")
        out.append(_f("info", "Letzte 12 Monate", f"{MONTHS[int(l12[-1][5:]) - 1]} {l12[-1][:4]} bis "
                      f"{MONTHS[int(l12[0][5:]) - 1]} {l12[0][:4]} gegenüber den 12 Monaten davor: " + ", ".join(parts) + "."))
    # 5. Speicherpotenzial: Tage mit Einspeisung und Bezug (letzte 12 Monate)
    start = _month_add(end, -12)
    recent = {d: v for d, v in days.items() if start <= d < end}
    if len(recent) > 200:
        shift = sum(min(v.get("grid_export", 0.0), v.get("grid_import", 0.0)) for v in recent.values()) / 1000
        exp = sum(v.get("grid_export", 0.0) for v in recent.values()) / 1000
        imp = sum(v.get("grid_import", 0.0) for v in recent.values()) / 1000
        has_batt = sum(v.get("battery_charge", 0.0) for v in recent.values()) > 10_000
        if shift > 50:
            val = ""
            if price is not None:
                t = _ts(today, tz)
                d_ct = price("grid_import", t) - price("grid_export", t)
                if d_ct > 0:
                    val = f" – bei heutigen Preisen ({_de(d_ct, 1)} ct/kWh Unterschied) rund {_de(shift * d_ct / 100)} € im Jahr"
            out.append(_f("info", "Speicherpotenzial" if not has_batt else "Weiteres Speicherpotenzial",
                          f"An vielen Tagen wurde eingespeist und später doch bezogen: bis zu {_de(shift)} kWh im Jahr "
                          f"(von {_de(imp)} kWh Bezug, {_de(exp)} kWh Einspeisung) hätte ein "
                          f"{'größerer ' if has_batt else ''}Speicher selbst nutzen können{val}. Obergrenze, ohne "
                          "Speicherverluste und -größe."))
        # 6. Speicher-Wirkungsgrad
        ch = sum(v.get("battery_charge", 0.0) for v in recent.values()) / 1000
        dis = sum(v.get("battery_discharge", 0.0) for v in recent.values()) / 1000
        if ch > 100:
            eff = 100 * dis / ch
            out.append(_f("warn" if eff < 75 else "good", "Speicher",
                          f"Letzte 12 Monate {_de(ch)} kWh geladen, {_de(dis)} kWh entladen – Wirkungsgrad "
                          f"{_de(eff)} %" + (" (niedrig – Standby-Verbrauch oder Messung prüfen)." if eff < 75 else ".")))
        # 7. Winterbezug
        winter = sum(v.get("grid_import", 0.0) for d, v in recent.items() if d.month in (11, 12, 1, 2)) / 1000
        if imp > 100:
            out.append(_f("info", "Bezug im Winter", f"{_de(100 * winter / imp)} % des Netzbezugs der letzten 12 Monate "
                          f"fallen auf November bis Februar ({_de(winter)} kWh)."))
    # 8. bester Monat
    if good:
        k, m = max(good.items(), key=lambda kv: kv[1]["pv"])
        out.append(_f("good", "Bester PV-Monat", f"{MONTHS[int(k[5:]) - 1]} {k[:4]} mit {_de(m['pv'] / 1000)} kWh."))
    return out
