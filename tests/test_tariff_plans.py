"""Tarife mit Zeitraum (gemischt), Börsenpreise, Tarifseite und Energiegemeinschaften."""
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from ems.config import EconomyConfig
from ems.db import Database
from ems.economy import calculate, spot_key
from ems.market import MarketService

TZ = "Europe/Vienna"


def ts(day, hour=12):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00").replace(tzinfo=ZoneInfo(TZ)).timestamp()


def strompreise(key, t):
    return 30.0 if key == "grid_import" else 99.0           # 99: darf für die Einspeisung nie verwendet werden


@pytest.fixture
def db(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    rows = []
    for d in range(365):                                     # je Tag 10 kWh Einspeisung, 4 kWh Bezug, 8 kWh Verbrauch
        b = int(ts("2025-12-17")) + d * 86400
        rows += [("site:grid_export", b, 10000.0), ("site:grid_import", b, 4000.0), ("site:home", b, 8000.0)]
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", rows)
    # Marktpreis Q2/Q3 2026 und Börsenpreise im Juli/August 2026 (konstant 5 ct)
    for q, ct in (("2026-04-01", 10.0), ("2026-07-01", 12.0)):
        db.execute("INSERT INTO prices(key, ts, ct, source) VALUES('export_market',?,?,'e-control')", (int(ts(q, 0)), ct))
    t = int(ts("2026-07-01", 0))
    db.executemany("INSERT INTO prices(key, ts, ct, source) VALUES(?,?,?,'börse')",
                   [(spot_key("awattar_at"), t + h * 3600, 5.0) for h in range(62 * 24)])
    return db


MIX = [{"from_date": "2026-03-01", "to_date": "2026-06-30", "kind": "market", "share_pct": 60, "label": "OeMAG"},
       {"from_date": "2026-07-01", "to_date": "2026-08-31", "kind": "spot", "market": "awattar_at", "factor": 1,
        "add_ct": -1, "label": "Börse"},
       {"from_date": "2026-09-01", "to_date": "2026-09-30", "kind": "fixed", "ct": 7, "label": "Fix"}]


def test_mixed_export_tariffs_by_period(db):
    cfg = EconomyConfig(investments=[{"date": "2025-12-01", "amount": 5000}], export_tariffs=MIX)
    r = calculate(db, cfg, strompreise, TZ, ts("2026-12-17", 13))
    m = {x["month"]: x for x in r["export_months"]}
    assert m["2026-05"]["plan"] == "OeMAG" and m["2026-05"]["auto_ct"] == pytest.approx(6.0)   # 60 % von 10
    assert m["2026-07"]["plan"] == "Börse" and m["2026-07"]["auto_ct"] == pytest.approx(4.0)   # 5 − 1
    assert m["2026-09"]["plan"] == "Fix" and m["2026-09"]["auto_ct"] == 7
    assert m["2026-11"]["plan"] == "" and m["2026-11"]["used_ct"] == 0                       # Lücke
    assert any("kein Einspeisetarif" in h for h in r["hints"])
    # Einspeiseerlös im September: 30 Tage × 10 kWh × 7 ct
    sep = next(b for b in r["months"] if b["t"] == "2026-09")
    without = 30 * 8 * 0.30 - 30 * 4 * 0.30                                                     # Verbrauch − Bezug
    assert sep["benefit"] == pytest.approx(without + 30 * 10 * 0.07, rel=0.01)


def test_overlap_later_start_wins_and_validation():
    cfg = EconomyConfig(export_tariffs=[{"from_date": "2026-01-01", "kind": "fixed", "ct": 5},
                                        {"from_date": "2026-06-01", "to_date": "2026-06-30", "kind": "fixed", "ct": 9}])
    from datetime import date

    from ems.economy import active_plan
    assert active_plan(cfg.export_tariffs, date(2026, 6, 10)).ct == 9
    assert active_plan(cfg.export_tariffs, date(2026, 7, 1)).ct == 5
    with pytest.raises(ValidationError):
        EconomyConfig(export_tariffs=[{"from_date": "2026-01-01", "kind": "prices"}])      # nie aus Strompreise
    with pytest.raises(ValidationError):
        EconomyConfig(import_tariffs=[{"from_date": "2026-01-01", "kind": "market"}])
    with pytest.raises(ValidationError):
        EconomyConfig(export_tariffs=[{"from_date": "2026-05-01", "to_date": "2026-04-01"}])
    with pytest.raises(ValidationError):
        EconomyConfig(export_tariffs=[{"from_date": "2026-05-01", "kind": "url"}])          # Link fehlt


def test_communities_split_export_and_import(db):
    base = {"investments": [{"date": "2025-12-01", "amount": 5000}],
            "export_tariffs": [{"from_date": "2025-01-01", "kind": "fixed", "ct": 8}],
            "import_tariffs": [{"from_date": "2025-01-01", "kind": "fixed", "ct": 30, "energy_ct": 15}]}
    now = ts("2026-12-17", 13)
    r0 = calculate(db, EconomyConfig(**base), strompreise, TZ, now)
    eg = [{"name": "BEG Steiermark", "kind": "beg", "from_date": "2026-01-01", "import_ct": 12, "export_ct": 11,
           "annual_fee": 24, "months": [{"month": "2026-10", "export_kwh": 100, "import_kwh": 30}]},
          {"name": "EEG Ort", "kind": "eeg_local", "from_date": "2026-01-01", "import_ct": 10, "export_ct": 10,
           "grid_saving_ct": 4, "months": [{"month": "2026-10", "export_kwh": 50, "import_kwh": 20, "export_eur": 6.0}]}]
    r1 = calculate(db, EconomyConfig(**base, communities=eg), strompreise, TZ, now)
    effect = (100 * (0.11 - 0.08) + 30 * (0.15 - 0.12)) + (6.0 - 50 * 0.08 + 20 * (0.15 + 0.04 - 0.10))
    assert r1["measured_benefit"] - r0["measured_benefit"] == pytest.approx(effect, rel=0.01)
    c = {x["name"]: x for x in r1["communities"]}
    assert c["EEG Ort"]["received"] == 6.0 and c["BEG Steiermark"]["paid"] == pytest.approx(3.6)
    sp = next(x for x in r1["split"] if x["month"] == "2026-10")
    assert sp["export_kwh"] == 310 and sp["export_rest_kwh"] == 160 and sp["import_rest_kwh"] == 74
    assert [e["name"] for e in sp["communities"]] == ["BEG Steiermark", "EEG Ort"]
    oct_ = next(b for b in r1["months"] if b["t"] == "2026-10")
    assert oct_["costs"] == pytest.approx(2.0)                                             # Beitrag 24 €/Jahr


def test_migration_of_old_settings():
    c = EconomyConfig.model_validate({"export_source": "market", "market_share_pct": 55,
                                      "export_prices": [{"date": "2025-01-01", "ct": 7}],
                                      "import_prices": [{"date": "2025-01-01", "ct": 30}, {"date": "2026-01-01", "ct": 25}]})
    assert c.export_tariffs[0].kind == "market" and c.export_tariffs[0].share_pct == 55
    assert [(p.from_date, p.to_date, p.ct) for p in c.import_tariffs] == [("2025-01-01", "2025-12-31", 30.0),
                                                                          ("2026-01-01", None, 25.0)]


async def test_spot_backfill_and_url_tariff(tmp_path):
    db = Database(str(tmp_path / "s.db"))
    cfg = EconomyConfig(export_tariffs=[
        {"from_date": "2026-12-10", "to_date": "2026-12-12", "kind": "spot", "market": "awattar_at"},
        {"from_date": "2026-12-13", "kind": "url", "url": "https://tarif.example/einspeisung", "label": "Seite"}])
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if "awattar" in req.url.host:
            a, b = int(req.url.params["start"]), int(req.url.params["end"])
            return httpx.Response(200, json={"data": [{"start_timestamp": t, "end_timestamp": t + 3600000,
                                                        "marketprice": 80.0} for t in range(a, b, 3600000)]})
        return httpx.Response(200, text="<p>Einspeisevergütung 9,5 ct/kWh</p>")
    svc = MarketService(db, lambda: cfg, lambda: TZ)
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    st = await svc.check_spot(now=ts("2026-12-17"))
    assert st["ok"] and st["fetched"] == 72 and sum("awattar" in c for c in calls) == 1   # ein Abruf für 3 Tage
    st = await svc.check_spot(now=ts("2026-12-17"))
    assert st["fetched"] == 0                                                              # nichts mehr fehlt
    st = await svc.check_urls(now=ts("2026-12-17"))
    assert st["results"]["Seite"]["ct"] == 9.5
    from ems.economy import load_data, tariff_price
    fn = tariff_price(cfg, strompreise, TZ, load_data(db, cfg))
    assert fn("grid_export", ts("2026-12-11", 10)) == pytest.approx(8.0)                 # 80 €/MWh
    assert fn("grid_export", ts("2026-12-20", 10)) == pytest.approx(9.5)


INVOICE_EXPORT = """GUTSCHRIFT
Du warst im Abrechnungszeitraum mit folgenden Einspeisezählpunkten angemeldet:
AT 000000 00000 X0000 00000 00000 00000
Stromeinspeisung: 1.200,500 kWh
Abrechnungszeitraum: 01.07.2026 – 31.07.2026
Energieertrag 98,04
Gebühren -10,01
Umsatzsteuer 20% -2,00
Deine Gesamtvergütung inkl. USt. 86,03
Rechnungsnummer C0001-20260815-0001
Stromvergütung Fix 1.000,500 kWh 0,09800 98,05
Stromvergütung Zero 200,000 kWh 0,00000 0,00
Servicegebühr Fix 1.000,500 kWh -0,01000 -10,01
Servicegebühr Zero 200,000 kWh 0,00000 0,00
Muster - BEG | Musterweg 1, 1010 Wien | E-Mail: rechnung@example.at | ZVR: 1
"""

INVOICE_IMPORT = """RECHNUNG
Rechnungsnummer R0001-20260901-0002
Du warst im Abrechnungszeitraum mit folgenden Bezugszählpunkten angemeldet:
Strombezug: 10,000 kWh
Abrechnungszeitraum: 01.08.2026 – 31.08.2026
Energiekosten 0,90
Summe exkl. USt. 1,00
Umsatzsteuer 20% 0,20
Deine Gesamtkosten inkl. USt. 1,20
Stromkosten Fix 10,000 kWh 0,09000 0,90
Servicegebühr Fix 10,000 kWh 0,01000 0,10
EEG Musterdorf | Dorfplatz 1 | E-Mail: rechnung@example.at | ZVR: 2
"""


def test_parse_community_invoices():
    from ems.eginvoice import parse_invoice
    r = parse_invoice(INVOICE_EXPORT)
    assert r == {"community": "Muster - BEG", "direction": "export", "month": "2026-07", "full_month": True,
                 "kwh": 1200.5, "free_kwh": 200.0, "price_ct": 9.8, "fee_ct": 1.0, "vat_pct": 20.0, "export_vat_pct": None,
                 "total_eur": 86.03, "number": "C0001-20260815-0001"}
    r = parse_invoice(INVOICE_IMPORT)
    assert (r["community"], r["direction"], r["month"], r["kwh"], r["price_ct"], r["fee_ct"], r["total_eur"]) == \
        ("EEG Musterdorf", "import", "2026-08", 10.0, 9.0, 1.0, 1.2)
    with pytest.raises(ValueError):
        parse_invoice("Irgendein anderes Dokument")


def test_community_amounts_like_invoice():
    from ems.config import EnergyCommunity
    from ems.economy import community_amounts
    c = EnergyCommunity(name="B", from_date="2026-01-01", export_ct=9.8, export_fee_ct=1, import_ct=9, import_fee_ct=1,
                        vat_pct=20)
    m = c.model_validate({**c.model_dump(), "months": [{"month": "2026-07", "export_kwh": 1200.5, "export_free_kwh": 200,
                                                        "import_kwh": 10}]}).months[0]
    rec, paid = community_amounts(c, m)
    assert rec == pytest.approx(1000.5 * (0.098 - 0.012), abs=0.01)     # 86,04 – wie Gutschrift (86,03)
    assert paid == pytest.approx(1.2)


INVOICE_QUARTER = """Muster EEG
Rechnungsnummer: 99-RE2026000001
STROMABRECHNUNG
Abrechnungszeitraum: 01.01.2026 - 31.03.2026
Detailansicht
Lieferung
Zählpunktnummer Bemerkung Zeitraum Menge
AT0000000000000000000000000000001
an EG 01.01.2026 - 31.01.2026 400,00 9,25 € -37,00 13% € -41,81
an EG 01.02.2026 - 28.02.2026 1.200,50 9,00 € -108,05 13% € -122,09
Durchschnittssteuersatz 13% gem. § 22 UStG.
Verbrauch
von EG 01.01.2026 - 31.01.2026 2,00 12,25 € 0,25 20% € 0,29
Muster EEG | ZVR-Zahl: 1
"""


def test_parse_quarter_invoice_with_monthly_lines():
    from ems.eginvoice import parse_invoices
    r = parse_invoices(INVOICE_QUARTER)
    assert [(e["month"], e["direction"], e["kwh"], e["total_eur"]) for e in r] == [
        ("2026-01", "export", 400.0, 41.81), ("2026-01", "import", 2.0, 0.29), ("2026-02", "export", 1200.5, 122.09)]
    assert r[0]["community"] == "Muster EEG" and r[0]["export_vat_pct"] == 13 and r[1]["vat_pct"] == 20
    assert r[2]["price_ct"] == 9.0 and r[0]["number"] == "99-RE2026000001"
    assert len(parse_invoices(INVOICE_EXPORT)) == 1                      # Monatsabrechnung: ein Eintrag


def test_export_vat_on_feed_in():
    from ems.config import EnergyCommunity
    from ems.economy import community_amounts
    c = EnergyCommunity(name="E", from_date="2026-01-01", export_ct=9.25, export_vat_pct=13)
    m = EnergyCommunity.model_validate({**c.model_dump(), "months": [{"month": "2026-01", "export_kwh": 400}]}).months[0]
    assert community_amounts(c, m)[0] == pytest.approx(400 * 0.0925 * 1.13)


def test_zero_report_for_rebilling():
    from ems.economy import community_effects, zero_csv, zero_report
    cfg = EconomyConfig(communities=[
        {"name": "BEG A", "from_date": "2025-07-01", "export_ct": 8.95, "export_fee_ct": 1, "vat_pct": 20,
         "zero_recipient": "Empfänger X",
         "zero_prices": [{"from_date": "2026-01-01", "ct": 10, "label": "Zero 2026"},
                         {"from_date": "2026-09-01", "to_date": "2026-12-31", "ct": 12}],
         "months": [
             {"month": "2026-08", "export_kwh": 177.101, "export_free_kwh": 54.045, "export_eur": 9.53,
              "refs": ["C0001-7"], "source": "portal"},
             {"month": "2026-09", "export_kwh": 100, "export_free_kwh": 30, "source": "portal"},
             {"month": "2025-12", "export_kwh": 50, "export_free_kwh": 10, "source": "pdf"}]},
        {"name": "EEG B", "from_date": "2026-01-01", "export_ct": 10,
         "months": [{"month": "2026-08", "export_kwh": 20, "source": "portal"}]}])
    rep = zero_report(cfg, 2026)
    assert rep["years"] == [2026, 2025]
    assert [(r["month"], r["basis"], r["ct"]) for r in rep["rows"]] == [("2026-08", "Beleg", 10), ("2026-09", "geschätzt", 12)]
    r = rep["rows"][0]
    assert r["amount"] == pytest.approx(5.40) and r["tariff"] == "Zero 2026"
    assert r["lost"] == pytest.approx(54.045 * 0.0775, abs=0.01)                 # 8,95 − 1,00 × 1,2 = 7,75 ct
    t = rep["totals"][0]
    assert t["recipient"] == "Empfänger X" and t["amount"] == pytest.approx(5.40 + 3.60) and t["estimated"] == 1
    assert len(rep["totals"]) == 1 and "vat" not in r and "gross" not in r      # keine Umsatzsteuer
    old = zero_report(cfg, 2025)["rows"][0]                                       # 2025: noch kein Zero-Tarif
    assert old["amount"] == 0 and old["ct"] is None and zero_report(cfg, 2025)["totals"][0]["unpriced"] == 1
    csv = zero_csv(rep)
    assert csv.startswith("\ufeffGemeinschaft;Monat") and "54,045" in csv and "5,40;lt. Beleg;C0001-7" in csv
    # bezahlte Monate abhaken
    paid = zero_report(cfg, 2026, {"BEG A|2026-08": "2026-10-05"})
    assert [r["paid"] for r in paid["rows"]] == ["2026-10-05", None]
    t = paid["totals"][0]
    assert t["paid_amount"] == pytest.approx(5.40) and t["open_amount"] == pytest.approx(3.60) and t["paid_months"] == 1
    assert "C0001-7;2026-10-05" in zero_csv(paid) and "offen 3,60" in zero_csv(paid)
    # Ertrag fließt in die Wirkung der Gemeinschaft ein
    _, summary = community_effects(cfg, {}, lambda k, t: 0.0, "Europe/Vienna")
    assert summary[0]["zero_income"] == pytest.approx(9.0) and summary[0]["zero_kwh"] == pytest.approx(94.045, abs=0.01)
    # alter Einzelpreis wird übernommen
    c = EconomyConfig(communities=[{"name": "X", "from_date": "2026-03-01", "zero_ct": 7}]).communities[0]
    assert [(z.from_date, z.ct) for z in c.zero_prices] == [("2026-03-01", 7)]


def test_invoice_tariffs_override_imported_tariffs():
    from ems.config import EconomyConfig
    eco = EconomyConfig.model_validate({"import_tariffs": [
        {"from_date": "2024-01-01", "to_date": "2024-06-30", "ct": 20.5, "label": "Import: tarife.csv"},
        {"from_date": "2024-07-01", "to_date": "2024-12-31", "ct": 22.0, "label": "Import: tarife.csv"},
        {"from_date": "2025-01-01", "to_date": "2025-03-31", "ct": 19.0, "label": "Import: tarife.csv"},
        {"from_date": "2025-04-01", "ct": 18.0, "label": "Import: tarife.csv"},
        {"from_date": "2024-01-01", "to_date": "2024-03-31", "ct": 20.5, "label": "Rechnung Energie Steiermark"},
        {"from_date": "2024-04-01", "to_date": "2024-06-30", "ct": 20.5, "label": "Rechnung Energie Steiermark"},
        {"from_date": "2024-07-01", "to_date": "2024-12-31", "ct": 23.0, "label": "Rechnung Energie Steiermark"},
        {"from_date": "2025-01-01", "to_date": "2025-02-28", "ct": 19.0, "label": "Rechnung Energie Steiermark"},
        {"from_date": "2025-06-01", "to_date": "2025-06-30", "ct": 17.5, "label": "Rechnung Energie Steiermark"},
        {"from_date": "2020-01-01", "to_date": "2020-12-31", "ct": 30.0, "label": "Mein Tarif"},
    ], "export_tariffs": [
        {"from_date": "2024-01-01", "to_date": "2024-12-31", "ct": 7.0, "label": "Import: tarife.csv"},
        {"from_date": "2024-01-01", "to_date": "2024-12-31", "ct": 7.5, "label": "Rechnung OeMAG"},
    ]})
    left = [(p.from_date, p.to_date, p.ct) for p in eco.import_tariffs if p.label.startswith("Import:")]
    # ganz von Rechnungen abgedeckt (gleicher oder anderer Preis) → weg; teilweise → auf die Tage ohne Rechnung
    # gekürzt; unbefristet → Lücke für die Junirechnung, danach weiter unbefristet
    assert left == [("2025-03-01", "2025-03-31", 19.0), ("2025-04-01", "2025-05-31", 18.0), ("2025-07-01", None, 18.0)]
    assert any(p.label == "Mein Tarif" for p in eco.import_tariffs)          # von Hand eingetragen bleibt
    assert [p.label for p in eco.export_tariffs] == ["Rechnung OeMAG"]
    # ohne Rechnung bleibt alles
    eco2 = EconomyConfig.model_validate({"import_tariffs": [
        {"from_date": "2024-01-01", "to_date": "2024-06-30", "ct": 20.5, "label": "Import: tarife.csv"}]})
    assert len(eco2.import_tariffs) == 1
