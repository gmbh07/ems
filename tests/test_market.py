"""Einspeisung nach Marktpreis je Quartal mit 60-%-Regel und Korrektur per Hand."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from ems.config import EconomyConfig, Investment
from ems.db import Database
from ems.economy import calculate
from ems.market import MarketService, parse_market

TZ = "Europe/Vienna"

# Aufbau wie bei der Marktpreis-Seite (Werte erfunden): Fließtext, Futures-Tabelle ohne Einheit, Diagramm-Link
PAGE = """<html><body><h1>Marktpreis</h1>
<p>Gemäß Gesetz wird am Ende eines jeden Quartals der Marktpreis veröffentlicht. In nachstehender Tabelle finden Sie
die Berechnung des Marktpreises, der für das 4. Quartal 2026 Gültigkeit hat. Dieser Marktpreis beträgt demzufolge
120,00 Euro/MWh * (nach 100,00 Euro/MWh für das 3. Quartal 2026). Die Berechnung erfolgt seit dem 2. Quartal 2019
ausschließlich auf Basis der Futures (Phelix-AT). * 120,00 Euro/MWh entsprechen 12,00 Cent/kWh</p>
<table><tr><td>Q4 2026 (Phelix AT)</td><td>191,69</td><td>188,91</td></tr>
<tr><td>Q1 2027 (Phelix AT)</td><td>187,44</td><td>184,19</td></tr></table>
<iframe id="chart-iframe" srcdoc=""></iframe><script>$.get( "/documents/x/Marktpreis_Chart.html", function(d){});</script>
</body></html>"""

CHART = ('<script type="application/json">{"x":{"hc_opts":{"series":[{"data":[[1767225600000,80],[1775001600000,90.5],'
         '[1782864000000,100],[1790812800000,120]],"name":"Marktpreis gemäß Gesetz","type":"column"}]}}}</script>')


def ts(day, hour=12):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00").replace(tzinfo=ZoneInfo(TZ)).timestamp()


def test_parse_text_and_chart():
    assert parse_market(PAGE) == [(date(2026, 7, 1), 10.0), (date(2026, 10, 1), 12.0)]
    assert parse_market(CHART) == [(date(2026, 1, 1), 8.0), (date(2026, 4, 1), 9.05), (date(2026, 7, 1), 10.0),
                                   (date(2026, 10, 1), 12.0)]
    assert parse_market("<tr><td>Q2 2025</td><td>7,85 ct/kWh</td></tr>") == [(date(2025, 4, 1), 7.85)]


@pytest.fixture
def db(tmp_path):
    db = Database(str(tmp_path / "m.db"))
    rows = []
    for d in range(365):                                     # je Tag 10 kWh Einspeisung, sonst nichts
        rows.append(("site:grid_export", int(ts("2025-12-17")) + d * 86400, 10000.0))
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", rows)
    return db


async def test_market_fetch_60_percent_and_manual_correction(db):
    def handler(req):
        return httpx.Response(200, text=CHART if "Chart" in req.url.path else PAGE)
    cfg = EconomyConfig(investments=[Investment(date="2025-12-01", amount=5000)], export_source="market")
    svc = MarketService(db, lambda: cfg, lambda: TZ)
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    st = await svc.check()
    assert st["ok"] and st["count"] == 4 and st["latest"] == {"quarter": "2026-Q4", "ct": 12.0}
    assert (await svc.check())["changed"] == 0                 # nichts Neues -> nichts geschrieben

    price = lambda k, t: 30.0
    now = ts("2026-12-17", 13)
    r = calculate(db, cfg, price, TZ, now)
    m = {x["month"]: x for x in r["export_months"]}
    assert list(m)[0] == "2026-12" and m["2026-12"]["current"] and len(m) == 13
    assert all(m[k]["market_ct"] == 10.0 and m[k]["auto_ct"] == 6.0 and m[k]["used_ct"] == 6.0
               for k in ("2026-07", "2026-08", "2026-09"))
    assert m["2026-07"]["quarter"] == "2026-Q3" and m["2026-07"]["quarter_first"] and not m["2026-08"]["quarter_first"]
    assert m["2025-12"]["market_ct"] is None and m["2025-12"]["used_ct"] == 4.8  # vor dem 1. Marktpreis: ältester Wert
    assert r["tariffs"]["export_now"] == pytest.approx(7.2)        # 60 % von 12 ct
    base = r["measured_benefit"]
    # Abrechnung kommt: im August wurden tatsächlich 9 ct ausbezahlt -> nur dieser Monat, rückwirkend neu gerechnet
    cfg2 = EconomyConfig.model_validate({**cfg.model_dump(), "export_actual": [{"date": "2026-08-15", "ct": 9.0}]})
    assert cfg2.export_actual[0].date == "2026-08-01"              # auf Monatsbeginn gesetzt
    r2 = calculate(db, cfg2, price, TZ, now)
    m2 = {x["month"]: x for x in r2["export_months"]}
    assert m2["2026-08"]["actual_ct"] == 9.0 and m2["2026-08"]["used_ct"] == 9.0
    assert m2["2026-07"]["used_ct"] == 6.0 and m2["2026-09"]["used_ct"] == 6.0  # restliche Monate des Quartals: 60 %
    assert r2["measured_benefit"] - base == pytest.approx(31 * 10 * (0.09 - 0.06), rel=0.01)
    # anderer Anteil
    r3 = calculate(db, EconomyConfig.model_validate({**cfg.model_dump(), "export_tariffs": [
        {"from_date": "2000-01-01", "kind": "market", "share_pct": 100}]}), price, TZ, now)
    assert r3["tariffs"]["export_now"] == pytest.approx(12.0)


async def test_market_page_unreachable(db):
    cfg = EconomyConfig(export_source="market")
    svc = MarketService(db, lambda: cfg, lambda: TZ)
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    st = await svc.check()
    assert st["ok"] is False and "nicht abrufbar" in st["error"]


def test_export_source_names_the_price_actually_used():
    """Ohne eigenen Tarif, aber mit OeMAG-Vertrag: Marktpreis nennen statt „kein Tarif“."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    from ems.config import EconomyConfig
    from ems.economy import export_source
    tz = "Europe/Vienna"
    data = {"market": [(int(datetime(2026, 1, 1, tzinfo=ZoneInfo(tz)).timestamp()), 10.0)],
            "oemag": {"2025-12-01": {"ct": 7.0}}}

    def src(day, cfg=None, d=data):
        return export_source(EconomyConfig.model_validate(cfg or {}), d, tz, day)
    assert src(date(2026, 2, 10)) == "60 % vom Marktpreis Q1/2026, vorläufig bis zur OeMAG-Gutschrift"
    assert "Q1/2026" in src(date(2026, 5, 10))               # Q2 noch nicht veröffentlicht: letzter Wert gilt
    assert src(date(2025, 12, 5)) == "OeMAG-Gutschrift"
    assert src(date(2026, 2, 10), {"export_actual": [{"date": "2026-02-01", "ct": 8}]}) == "von Hand eingetragen"
    assert src(date(2026, 2, 10), {"export_tariffs": [{"from_date": "2026-01-01", "kind": "fixed", "ct": 7}]}) == "Manueller Preis"
    assert src(date(2026, 2, 10), d={"market": [], "oemag": {}}) == "kein Tarif"
