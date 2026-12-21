"""Energie → Vergleich & Analyse (erfundene Werte)."""
import math
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ems import analysis
from ems.config import PvPlane
from ems.db import Database

TZ = "Europe/Vienna"


def fill(db, start: date, end: date, kwp_fn, weak=(), gap=()):
    """Je Tag eine Stunde mittags mit PV, Verbrauch, Bezug, Einspeisung (Wh)."""
    tz = ZoneInfo(TZ)
    rows, d = [], start
    while d < end:
        if (d.year, d.month) not in gap:
            season = 0.5 - 0.5 * math.cos(2 * math.pi * (d.timetuple().tm_yday - 10) / 365)
            pv = kwp_fn(d) * (1 + 4 * season) * 1000 * (0.4 if (d.year, d.month) in weak else 1.0)
            home = 12000.0
            own = min(pv, home) * 0.5
            ts = int(datetime(d.year, d.month, d.day, 12, tzinfo=tz).timestamp())
            rows += [("site:pv", ts, pv), ("site:home", ts, home), ("site:grid_export", ts, pv - own),
                     ("site:grid_import", ts, home - own)]
        d += timedelta(days=1)
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", rows)


def test_compare_periods(tmp_path):
    db = Database(str(tmp_path / "a.db"))
    fill(db, date(2024, 1, 1), date(2026, 1, 1), lambda d: 5)
    res = analysis.compare(db, [{"label": "Juni 24", "start": "2024-06-01", "end": "2024-07-01"},
                                {"start": "2025-06-01", "end": "2025-07-01"}], TZ)
    a, b = res
    assert a["label"] == "Juni 24" and b["label"] == "2025-06-01 – 2025-06-30"
    assert a["days"] == 30 and a["covered_days"] == 30 and a["kwh"]["home"] == 360.0
    assert a["kwh"]["self_used"] == round(a["kwh"]["pv"] - a["kwh"]["grid_export"], 1)
    assert 0 < a["autarky"] < 100 and a["costs"] is None
    try:
        analysis.compare(db, [{"start": "2025-02-01", "end": "2025-01-01"}], TZ)
        raise AssertionError("Ende vor Beginn")
    except ValueError:
        pass


def test_analyse_finds_gap_weak_month_and_expansion(tmp_path):
    db = Database(str(tmp_path / "a.db"))
    fill(db, date(2019, 1, 1), date(2026, 12, 1), lambda d: 6 if d.year < 2022 else 14,
         weak={(2021, 6)}, gap={(2020, 3)})
    res = analysis.analyse(db, TZ, date(2026, 12, 20))
    titles = [f["title"] for f in res["findings"]]
    assert "Datenlücken" in titles and "März 2020" in res["findings"][0]["text"]
    assert "PV schwach im Juni 2021" in titles
    assert sum(t.startswith("PV schwach") for t in titles) == 1      # Erweiterung 2022 erzeugt keine Fehlalarme
    assert "Mehr Erzeugung ab 2022" in titles
    assert any(t == "Letzte 12 Monate" for t in titles) and any(t == "Speicherpotenzial" for t in titles)
    y = {r["year"]: r for r in res["years"]}
    assert y[2023]["complete"] and y[2020]["coverage_pct"] < 95 and not y[2026]["complete"]
    # mit Modulflächen: Ertrag je kWp, Sprung wird erkannt, wenn die Erweiterung fehlt
    res = analysis.analyse(db, TZ, date(2026, 12, 20), [PvPlane(kwp=14)])
    assert res["kwp_known"] and any("sprunghaft" in f["title"] for f in res["findings"])
    planes = [PvPlane(kwp=6, valid_to="2021-12-31"), PvPlane(kwp=14, valid_from="2022-01-01")]
    res = analysis.analyse(db, TZ, date(2026, 12, 20), planes)
    titles = [f["title"] for f in res["findings"]]
    assert "Spezifischer Ertrag" in titles and not any("sprunghaft" in t for t in titles)
    assert {r["year"]: r["specific"] for r in res["years"]}[2023] > 0


def test_compare_series_by_day_and_month(tmp_path):
    db = Database(str(tmp_path / "s.db"))
    fill(db, date(2024, 1, 1), date(2025, 1, 1), lambda d: 5, gap={(2024, 3)})
    jun, = analysis.compare(db, [{"start": "2024-06-01", "end": "2024-07-01"}], TZ)
    assert jun["group"] == "day" and len(jun["series"]) == 30
    assert jun["series"][0]["t"] == "2024-06-01" and jun["series"][0]["home"] == 12.0
    assert abs(sum(x["pv"] for x in jun["series"]) - jun["kwh"]["pv"]) < 0.5
    yr, = analysis.compare(db, [{"start": "2024-01-01", "end": "2025-01-01"}], TZ)
    assert yr["group"] == "month" and [x["t"] for x in yr["series"]][:3] == ["2024-01", "2024-02", "2024-03"]
    mar = yr["series"][2]
    assert mar["pv"] == 0 and mar["covered_days"] == 0 and mar["autarky"] is None
    assert yr["series"][5]["covered_days"] == 30 and 0 < yr["series"][5]["autarky"] < 100
    # Auflösung erzwingen
    m, = analysis.compare(db, [{"start": "2024-06-01", "end": "2024-07-01"}], TZ, group="month")
    assert m["group"] == "month" and len(m["series"]) == 1


def test_analyse_months_have_ratios(tmp_path):
    db = Database(str(tmp_path / "r.db"))
    fill(db, date(2024, 1, 1), date(2025, 1, 1), lambda d: 5)
    an = analysis.analyse(db, TZ, date(2025, 2, 1))
    jun = next(m for m in an["months"] if m["month"] == "2024-06")
    assert jun["self_used"] == round(jun["pv"] - jun["grid_export"], 1)
    assert 0 < jun["autarky"] < 100 and 0 < jun["self_consumption"] < 100


def test_compare_costs_breakdown_and_unexplained_consumption(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    tz = ZoneInfo(TZ)
    rows = []
    for d in range(1, 31):
        ts = int(datetime(2024, 6, d, 12, tzinfo=tz).timestamp())
        # 20 kWh PV, 8 eingespeist → 12 selbst genutzt; 3 bezogen; Verbrauch gemessen 15 (stimmig) bzw. 25 ab dem 16.
        rows += [("site:pv", ts, 20000.0), ("site:grid_export", ts, 8000.0), ("site:grid_import", ts, 3000.0),
                 ("site:home", ts, 15000.0 if d <= 15 else 25000.0)]
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", rows)
    price = lambda key, t: 30.0 if key == "grid_import" else 10.0          # noqa: E731
    p, = analysis.compare(db, [{"start": "2024-06-01", "end": "2024-07-01"}], TZ, price)
    c = p["costs"]
    # Ersparnis = vermiedener Bezug (Verbrauch − Bezug): 15 Tage 12 kWh + 15 Tage 22 kWh
    assert c["pv_savings"] == round((15 * 12 + 15 * 22) * 0.30, 2) and c["export_revenue"] == 30 * 8 * 0.10
    assert c["unexplained"] == 0 and p["unexplained_kwh"] == 150.0          # Abweichung nur noch als kWh-Hinweis
    assert c["benefit"] == round(c["pv_savings"] + c["export_revenue"], 2)
    assert p["kwh"]["self_used"] == 15 * 12 + 15 * 22
    first, last = p["series"][0], p["series"][-1]
    assert first["unexplained_kwh"] == 0 and first["benefit"] == round(12 * 0.30 + 8 * 0.10, 2)
    assert last["unexplained_kwh"] == 10.0 and last["pv_savings"] == round(22 * 0.30, 2)
