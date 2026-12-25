"""Wirtschaftlichkeit: Amortisation und Rendite mit Erweiterungen."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from ems.config import EconomyConfig, Investment, TariffPeriod
from ems.db import Database
from ems.economy import calculate, irr

TZ = "Europe/Vienna"


def ts(day, hour=12):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00").replace(tzinfo=ZoneInfo(TZ)).timestamp()


def price(key, t):
    return 30.0 if key == "grid_import" else 8.0


@pytest.fixture
def db(tmp_path):
    db = Database(str(tmp_path / "e.db"))
    start = int(ts("2025-12-17", 12))
    rows = []
    for d in range(365):                                     # ein Jahr Messdaten, je Tag eine Stunde
        b = start + d * 86400
        rows += [("site:home", b, 10000.0), ("site:grid_import", b, 2000.0), ("site:pv", b, 11000.0),
                 ("site:grid_export", b, 3000.0)]
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", rows)
    return db


FEED = [TariffPeriod(date="2020-01-01", ct=8.0)]           # Einspeisetarif der Wirtschaftlichkeit
DAY_BENEFIT = 10 * 0.30 - (2 * 0.30 - 3 * 0.08)              # ohne Anlage − Netto-Stromkosten = 2,64 €


def test_no_investments(db):
    assert calculate(db, EconomyConfig(), price, TZ, ts("2026-12-17"))["configured"] is False


def test_payback_and_return_with_extension(db):
    base = [Investment(date="2025-12-01", label="PV 10 kWp", category="pv", amount=8000, subsidy=1000)]
    ext = Investment(date="2026-06-01", label="Speicher", category="battery", amount=3000)
    now = ts("2026-12-17", 13)
    r1 = calculate(db, EconomyConfig(investments=base, annual_costs=100, export_prices=FEED), price, TZ, now)
    r2 = calculate(db, EconomyConfig(investments=[*base, ext], annual_costs=100, export_prices=FEED), price, TZ, now)
    assert r1["invest_total"] == 7000 and r2["invest_total"] == 10000
    assert r2["annual_benefit"] == pytest.approx(DAY_BENEFIT * 365, rel=0.01)
    assert r2["measured_benefit"] == pytest.approx(DAY_BENEFIT * 365, rel=0.01)
    assert r2["returned"] == pytest.approx(DAY_BENEFIT * 365 - 100 * 1.04, rel=0.02)
    assert r2["roi_pct"] == pytest.approx(100 * (DAY_BENEFIT * 365 - 100) / 10000, rel=0.01)
    # Erweiterung verschiebt die Amortisation nach hinten: ~ 7000/864 bzw. 10000/864 Jahre
    assert r1["payback"]["years"] == pytest.approx(7000 / (DAY_BENEFIT * 365 - 100), abs=0.3)
    assert r2["payback"]["years"] == pytest.approx(10000 / (DAY_BENEFIT * 365 - 100), abs=0.3)
    assert r2["payback"]["reached"] is False and r2["irr_pct"] < r1["irr_pct"]
    assert r2["profit_end"] == pytest.approx(20 * (DAY_BENEFIT * 365 - 100) - 10000, rel=0.03)
    y2026 = next(y for y in r2["years"] if y["year"] == 2026)
    assert y2026["invest"] == 3000 and y2026["benefit"] > 0
    assert any("Erweiterung" in h for h in r2["hints"])          # Speicher erst ein halbes Jahr in den Daten


def test_expected_benefit_price_increase_and_planned(db):
    invs = [Investment(date="2025-12-01", amount=10000),
            Investment(date="2027-06-01", label="Wallbox", category="wallbox", amount=1500)]
    now = ts("2026-12-17", 13)
    r = calculate(db, EconomyConfig(investments=invs, expected_benefit=1500), price, TZ, now)
    assert r["annual_basis"] == "manuell eingetragen" and r["annual_benefit"] == 1500
    assert r["invest_until_now"] == 10000 and r["invest_total"] == 11500
    assert any("Geplante" in h for h in r["hints"])
    faster = calculate(db, EconomyConfig(investments=invs, expected_benefit=1500, price_increase_pct=5),
                       price, TZ, now)
    assert faster["payback"]["years"] < r["payback"]["years"]


def test_never_pays_back(db):
    r = calculate(db, EconomyConfig(investments=[Investment(date="2025-12-01", amount=90000)], lifetime_years=10),
                  price, TZ, ts("2026-12-17", 13))
    assert r["payback"] is None and r["profit_end"] < 0 and r["amortized_pct"] < 2


def test_irr():
    assert irr([-1000] + [100] * 12) == pytest.approx(0.0292, abs=0.001)
    assert irr([100, 100]) is None


def test_own_tariffs_feed_in_not_taken_from_prices(db):
    invs = [Investment(date="2025-12-01", amount=10000)]
    now = ts("2026-12-17", 13)
    # ohne eigenen Einspeisetarif: 0 ct, auch wenn „Strompreise“ 8 ct liefern würde
    r = calculate(db, EconomyConfig(investments=invs), price, TZ, now)
    assert r["tariffs"]["export_now"] == 0 and r["tariffs"]["import_source"] == "wie unter Strompreise"
    assert r["measured_benefit"] == pytest.approx((10 * 0.30 - 2 * 0.30) * 365, rel=0.01)
    assert any("Einspeisetarif" in h for h in r["hints"])
    # eigener Stromtarif und Einspeisetarif, der sich zur Jahresmitte ändert
    cfg = EconomyConfig(investments=invs, import_prices=[TariffPeriod(date="2025-01-01", ct=25.0)],
                        export_prices=[TariffPeriod(date="2025-01-01", ct=10.0),
                                       TariffPeriod(date="2026-06-17", ct=5.0)])
    r = calculate(db, cfg, price, TZ, now)
    assert r["tariffs"]["import_now"] == 25.0 and r["tariffs"]["export_now"] == 5.0
    assert r["tariffs"]["import_source"] == "Manueller Preis"
    days_hi = (date(2026, 6, 17) - date(2025, 12, 17)).days
    exp = (days_hi * 3 * 0.10 + (365 - days_hi) * 3 * 0.05)
    assert r["measured_benefit"] == pytest.approx((10 * 0.25 - 2 * 0.25) * 365 + exp, rel=0.01)


def test_grid_fee_saving_counts_in_benefit(db):
    """Netzentgelt-Ersparnis (SNE-G-V) fließt in den gemessenen Vorteil und den Jahresvorteil ein."""
    class Fees:
        def months(self, first, last):
            return [{"month": m, "saving_extra_eur": 10.0} for m in ("2026-10", "2026-11")]
    base = [Investment(date="2025-12-01", label="PV", category="pv", amount=8000)]
    now = ts("2026-12-17", 13)
    cfg = EconomyConfig(investments=base, export_prices=FEED)
    r0 = calculate(db, cfg, price, TZ, now)
    r1 = calculate(db, cfg, price, TZ, now, Fees())
    assert r1["measured_benefit"] == pytest.approx(r0["measured_benefit"] + 20, abs=0.01)
    assert r1["annual_benefit"] == pytest.approx(r0["annual_benefit"] + 20, abs=0.5)
    assert len(r1["grid_fees"]) == 2


def test_import_tariff_with_automatic_grid_fees(db):
    """Bezugstarif + Netzentgelte automatisch je Stunde; Gemeinschaftsbezug ersetzt nur den Energiepreis."""
    from ems.config import EnergyCommunity, CommunityMonth, TariffPlan
    from ems.economy import community_effects, tariff_price

    class Fees:
        def kwh_ct(self, t):
            return 12.0 if datetime.fromtimestamp(t, ZoneInfo(TZ)).hour == 12 else 10.0
    plan = TariffPlan(from_date="2020-01-01", kind="fixed", ct=25.0, grid_auto=True)
    cfg = EconomyConfig(import_tariffs=[plan], communities=[EnergyCommunity(
        name="EEG", kind="eeg_regional", from_date="2026-01-01", import_ct=10.0,
        months=[CommunityMonth(month="2026-10", import_kwh=10.0)])])
    fn = tariff_price(cfg, price, TZ, None, Fees().kwh_ct)
    assert fn("grid_import", ts("2026-10-15", 12)) == 37.0
    assert fn("grid_import", ts("2026-10-15", 20)) == 35.0
    assert fn("grid_export", ts("2026-10-15", 12)) == 0.0
    per, _ = community_effects(cfg, {}, fn, TZ)
    assert per["2026-10"] == pytest.approx(10 * 0.25 - 10 * 0.10)            # nur Energiepreis ersetzt
    plan.grid_auto = False
    fn = tariff_price(cfg, price, TZ, None, Fees().kwh_ct)
    assert fn("grid_import", ts("2026-10-15", 12)) == 25.0


def test_community_grid_saving_automatic_and_pending_months(db):
    from ems.config import CommunityMonth, EnergyCommunity

    class Fees:
        def months(self, first, last):
            return []

        def community_saving_ct(self, day, kind, scope="auto"):
            return 3.8 if kind == "eeg_regional" else 0.0
    eg = EnergyCommunity(name="EEG", kind="eeg_regional", from_date="2026-09-01", import_ct=10.0,
                         months=[CommunityMonth(month="2026-09", import_kwh=100.0)])
    base = [Investment(date="2025-12-01", label="PV", category="pv", amount=8000)]
    cfg = EconomyConfig(investments=base, export_prices=FEED, communities=[eg])
    now = ts("2026-12-17", 13)
    r = calculate(db, cfg, price, TZ, now, Fees())
    c = r["communities"][0]
    assert c["grid_saving"] == pytest.approx(3.8) and c["grid_saving_auto"]
    assert c["pending"] == ["2026-10", "2026-11"]
    assert any("2026-10, 2026-11" in h for h in r["hints"])
    assert next(m for m in r["months"] if m["t"] == "2026-10")["pending"] == ["EEG"]
    # verspätete Werte: Monat wird beim nächsten Aufruf mitgerechnet
    before = r["measured_benefit"]
    eg.months.append(CommunityMonth(month="2026-10", import_kwh=50.0))
    r2 = calculate(db, cfg, price, TZ, now, Fees())
    assert r2["communities"][0]["pending"] == ["2026-11"]
    assert r2["measured_benefit"] == pytest.approx(before + 50 * (0.30 + 0.038 - 0.10), abs=0.02)
    # eigener Wert hat Vorrang
    eg.grid_saving_ct = 1.0
    assert calculate(db, cfg, price, TZ, now, Fees())["communities"][0]["grid_saving"] == pytest.approx(1.5)


def test_feed_in_income_grid_and_communities():
    from ems.economy import feed_in_income
    buckets = {"2025-12": {"grid_export": 50_000, "cost_export_revenue": 9.0},
               "2026-01": {"grid_export": 100_000, "cost_export_revenue": 8.0},
               "2026-02": {"grid_export": 200_000, "cost_export_revenue": 16.0}}
    eg = [{"export_by_month": {"2026-02": 5.0}, "export_kwh_by_month": {"2026-02": 50.0}}]
    f = feed_in_income(buckets, eg, "2026-01", "2026-02")
    # Februar: 50 von 200 kWh an die Gemeinschaft → Tarif-Erlös 16 × 0,75 = 12, Gemeinschaft 5
    assert (f["total"], f["grid"], f["communities"], f["kwh"], f["community_kwh"]) == (25.0, 20.0, 5.0, 300.0, 50.0)
    assert f["avg_ct"] == round(100 * 25 / 300, 2)


def test_grid_included_tariff_counts_only_power_saving(db):
    """Gesamtpreis mit Netzentgelten: die arbeitsabhängige Netzentgelt-Ersparnis nicht doppelt zählen."""
    from ems.config import EnergyCommunity, CommunityMonth, TariffPlan
    from ems.economy import community_effects, tariff_price

    class Fees:
        def months(self, first, last):
            return [{"month": m, "saving_extra_eur": 10.0, "saving_power_eur": 2.0, "included": False}
                    for m in ("2026-10", "2026-11")]

        def kwh_ct(self, t):
            return 12.0
    base = [Investment(date="2025-12-01", label="PV", category="pv", amount=8000)]
    now = ts("2026-12-17", 13)
    plan = TariffPlan(from_date="2020-01-01", kind="fixed", ct=30.0, label="Rechnung")
    cfg = EconomyConfig(investments=base, export_prices=FEED, import_tariffs=[plan])
    r0 = calculate(db, cfg, price, TZ, now)
    r1 = calculate(db, cfg, price, TZ, now, Fees())
    assert r1["measured_benefit"] == pytest.approx(r0["measured_benefit"] + 20, abs=0.01)
    assert any("Preis enthält Netzentgelte" in h for h in r1["hints"])
    plan.grid_included = True
    r2 = calculate(db, cfg, price, TZ, now, Fees())
    assert r2["measured_benefit"] == pytest.approx(r0["measured_benefit"] + 4, abs=0.01)   # nur Leistungsanteil
    assert not any("Preis enthält Netzentgelte" in h for h in r2["hints"])
    assert r2["grid_fees"][0]["included_by"] == "tariff"
    # Bezug aus der Gemeinschaft ersetzt nur den Energieanteil (Gesamtpreis − Netzentgelte)
    cfg.communities = [EnergyCommunity(name="EEG", kind="eeg_regional", from_date="2026-01-01", import_ct=10.0,
                                       months=[CommunityMonth(month="2026-10", import_kwh=10.0)])]
    fn = tariff_price(cfg, price, TZ, None, Fees().kwh_ct)
    assert fn("grid_import", ts("2026-10-15", 12)) == 30.0
    per, _ = community_effects(cfg, {}, fn, TZ)
    assert per["2026-10"] == pytest.approx(10 * 0.18 - 10 * 0.10)


def test_export_months_subtracts_community_export_for_oemag_check():
    from datetime import date
    from ems.config import EconomyConfig
    from ems.economy import export_months
    cfg = EconomyConfig.model_validate({"communities": [
        {"name": "EEG A", "from_date": "2025-01-01", "months": [{"month": "2025-03", "export_kwh": 120.0}]},
        {"name": "BEG B", "from_date": "2025-01-01", "months": [{"month": "2025-03", "export_kwh": 30.0}]}]})
    rows = export_months(cfg, {"market": [], "oemag": {}, "spot": {}}, None, "Europe/Vienna",
                         date(2025, 3, 1), date(2025, 3, 20), {"2025-03": {"grid_export": 1_000_000.0}})
    m = rows[0]
    assert (m["measured_kwh"], m["community_kwh"], m["rest_kwh"]) == (1000.0, 150.0, 850.0)


def test_import_price_split_into_energy_and_grid_fees(db):
    """Aktueller Bezugspreis = Energiepreis + Netzentgelte & Abgaben (Netznutzung, Netzverlust, Abgaben)."""
    from ems.config import TariffPlan

    class Fees:
        def months(self, first, last):
            return []

        def kwh_ct(self, t):
            return 12.0

        def kwh_parts(self, t):
            return {"use": 9.0, "loss": 1.0, "levies": 2.0, "vat_pct": 20.0, "low": False}
    base = [Investment(date="2025-12-01", label="PV", category="pv", amount=8000)]
    now = ts("2026-12-17", 13)
    plan = TariffPlan(from_date="2020-01-01", kind="fixed", ct=40.0, grid_included=True)
    cfg = EconomyConfig(investments=base, export_prices=FEED, import_tariffs=[plan])
    ip = calculate(db, cfg, price, TZ, now, Fees())["tariffs"]["import_parts"]
    assert (ip["energy"], ip["grid"], ip["mode"]) == (28.0, 12.0, "included")
    plan.grid_included, plan.grid_auto = False, True                 # automatisch: Netzentgelte kommen dazu
    r = calculate(db, cfg, price, TZ, now, Fees())
    assert r["tariffs"]["import_now"] == 52.0 and r["tariffs"]["import_parts"]["energy"] == 40.0
    assert calculate(db, cfg, price, TZ, now)["tariffs"]["import_parts"] is None


def test_energy_report_with_communities(tmp_path):
    """Energie-Seite: ganze Monate mit Energiegemeinschaften, rückwirkend korrigiert, gleich wie in der Wirtschaftlichkeit."""
    from ems.config import CommunityMonth, EnergyCommunity
    from ems.economy import add_communities, tariff_price
    from ems.recorder import energy_report
    db = Database(str(tmp_path / "g.db"))
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", [
        (k, int(ts(day)), wh) for day in ("2026-10-10", "2026-10-20", "2026-11-10")
        for k, wh in (("site:grid_export", 50000.0), ("site:grid_import", 20000.0), ("site:home", 60000.0))])
    c = EnergyCommunity(name="EEG", from_date="2026-10-01", export_ct=12.0, import_ct=10.0, grid_saving_ct=2.0, vat_pct=0)
    cfg = EconomyConfig(export_prices=FEED, communities=[c])
    now = ts("2026-12-05")

    def rep(a, b, group):
        s, e = ts(a, 0), ts(b, 0)
        fn = tariff_price(cfg, price, TZ)
        r = energy_report(db, s, e, group, TZ, fn)
        return r["costs"], add_communities(cfg, r, fn, TZ, s, e, None, now)
    m, eg = rep("2026-10-01", "2026-11-01", "day")
    assert m["export_revenue"] == 8.0 and eg["export_community"] == 0 and eg["pending"] == [{"month": "2026-10", "names": ["EEG"]}]
    c.months = [CommunityMonth(month="2026-10", export_kwh=40, import_kwh=10)]       # kWh vom Portal
    m, eg = rep("2026-10-01", "2026-11-01", "day")
    assert (eg["export_grid"], eg["export_community"], eg["calculated"], eg["pending"]) == (4.8, 4.8, ["2026-10"], [])
    assert m["export_revenue"] == 9.6 and m["import_cost"] == pytest.approx(12 - 10 * 0.30 - 10 * 0.02 + 10 * 0.10)
    assert m["benefit"] == pytest.approx(m["without_pv"] - m["import_cost"] + m["export_revenue"])
    c.months = [CommunityMonth(month="2026-10", export_kwh=40, import_kwh=10, export_eur=5.5, import_eur=0.9)]   # Abrechnung
    m, eg = rep("2026-10-01", "2026-11-01", "day")
    assert m["export_revenue"] == 10.3 and eg["calculated"] == []
    y, eg = rep("2026-01-01", "2027-01-01", "month")
    assert y["export_revenue"] == pytest.approx(10.3 + 4.0)
    assert [p["month"] for p in eg["pending"]] == ["2026-11", "2026-12"]             # Zukunft und vor dem Beitritt nicht
    assert rep("2026-10-10", "2026-10-11", "hour")[1] is None                        # Tag: nur Tarif
    assert rep("2026-08-01", "2026-09-01", "day")[1] is None                         # vor dem Beitritt


def test_compare_with_communities(tmp_path):
    """Vergleich: Gemeinschaften in ganzen Monaten, Summe = Monatswerte, angebrochene Monate nur mit Tarif."""
    from ems import analysis
    from ems.config import CommunityMonth, EnergyCommunity
    from ems.economy import add_communities, tariff_price
    db = Database(str(tmp_path / "v.db"))
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", [
        (k, int(ts(day)), wh) for day in ("2025-10-10", "2026-10-10", "2026-11-05", "2026-11-20")
        for k, wh in (("site:grid_export", 100000.0), ("site:grid_import", 20000.0), ("site:home", 60000.0))])
    cfg = EconomyConfig(export_prices=FEED, communities=[EnergyCommunity(
        name="EEG", from_date="2026-10-01", export_ct=12.0, import_ct=10.0, grid_saving_ct=2.0, vat_pct=0,
        months=[CommunityMonth(month="2026-10", export_kwh=40, import_kwh=10, export_eur=5.0, import_eur=1.0),
                CommunityMonth(month="2026-11", export_kwh=50, export_eur=7.0)])])
    fn = tariff_price(cfg, price, TZ)

    def cmp(*spans, group=None):
        return analysis.compare(db, [{"start": a, "end": b} for a, b in spans], TZ, fn, group,
                                lambda r, a, b: add_communities(cfg, r, fn, TZ, a, b, None, ts("2026-12-05")))
    old, new = cmp(("2025-01-01", "2026-01-01"), ("2026-01-01", "2027-01-01"))
    assert old["communities"] is None and old["costs"]["export_revenue"] == 8.0
    c = new["costs"]
    assert c["export_revenue"] == pytest.approx((60 * 0.08 + 5) + (150 * 0.08 + 7)) and c["community_saving"] == pytest.approx(2.2)
    assert c["unexplained"] == 0 and c["benefit"] == pytest.approx(c["pv_savings"] + c["export_revenue"] + 2.2)
    for k in ("export_revenue", "import_cost", "community_saving", "benefit"):
        assert sum(m[k] for m in new["series"]) == pytest.approx(c[k], abs=0.02)
    # bis zum Stichtag 10. November: Oktober mit, der angebrochene November ohne Gemeinschaft
    part, = cmp(("2026-01-01", "2026-11-11"))
    assert part["costs"]["export_revenue"] == pytest.approx(9.8 + 8.0) and part["communities"]["partial"] == ["2026-11"]
    assert part["communities"]["export_grid"] == pytest.approx(4.8 + 8.0)
    # Tageswerte nur mit Tarif, Summe des Monats mit Gemeinschaft
    day, = cmp(("2026-10-01", "2026-11-01"), group="day")
    assert day["costs"]["export_revenue"] == 9.8 and sum(x["export_revenue"] for x in day["series"]) == pytest.approx(8.0)


def test_charging_price_with_communities(tmp_path):
    """Ladevorgänge: Netzbezug mit Gemeinschaft im Monatsdurchschnitt, PV-Überschuss immer nur zum Einspeisetarif."""
    from ems.config import CommunityMonth, EnergyCommunity
    from ems.economy import add_communities, community_price, community_state, tariff_price
    from ems.recorder import energy_report
    db = Database(str(tmp_path / "l.db"))
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", [
        (k, int(ts(day)), wh) for day in ("2026-10-10", "2026-11-05")
        for k, wh in (("site:grid_export", 100000.0), ("site:grid_import", 20000.0), ("site:home", 60000.0))])
    c = EnergyCommunity(name="EEG", from_date="2026-10-01", export_ct=12.0, import_ct=10.0, grid_saving_ct=2.0, vat_pct=0,
                        months=[CommunityMonth(month="2026-10", export_kwh=40, import_kwh=10, export_eur=6.0)])
    cfg = EconomyConfig(export_prices=FEED, communities=[c])
    base = tariff_price(cfg, price, TZ)
    fn = community_price(cfg, db, base, TZ, ts("2026-10-12"), ts("2026-11-06"))
    assert fn("grid_export", ts("2026-10-12")) == 8.0        # trotz Gutschrift der Gemeinschaft: Einspeisetarif
    assert fn("grid_import", ts("2026-10-12")) == pytest.approx(0.5 * 30 + 0.5 * (10 - 2))  # Hälfte zu 10 ct, 2 ct Netzersparnis
    assert (fn("grid_export", ts("2026-11-05")), fn("grid_import", ts("2026-11-05"))) == (8.0, 30.0)   # Werte fehlen noch
    r = energy_report(db, ts("2026-10-01", 0), ts("2026-11-01", 0), "day", TZ, base)
    add_communities(cfg, r, base, TZ, ts("2026-10-01", 0), ts("2026-11-01", 0))
    assert r["costs"]["import_cost"] == pytest.approx(20 * fn("grid_import", ts("2026-10-12")) / 100)
    # Gemeinschaft meldet mehr als gemessen: höchstens deren Preis
    c.months = [CommunityMonth(month="2026-10", import_kwh=400, export_kwh=5)]
    assert community_price(cfg, db, base, TZ, ts("2026-10-12"), ts("2026-10-13"))("grid_import", ts("2026-10-12")) == pytest.approx(8.0)
    assert community_state([c], ["2026-10"], "2026-12", export=False)["calculated"] == ["2026-10"]
    c.months = [CommunityMonth(month="2026-10", export_kwh=400)]            # nur Einspeisung: für das Laden ohne Belang
    assert community_price(cfg, db, base, TZ, ts("2026-10-12"), ts("2026-10-13")) is base
    assert community_state([c], ["2026-10"], "2026-12", export=False) == {"pending": [], "calculated": []}
    assert community_price(cfg, db, base, TZ, ts("2026-11-12"), ts("2026-11-13")) is base
    assert community_state([c], ["2026-09", "2026-10", "2026-11"], "2026-12") == {"pending": [{"month": "2026-11", "names": ["EEG"]}], "calculated": ["2026-10"]}


def test_manual_example():
    """Rechenbeispiel der Betriebsanleitung (docs/Betriebsanleitung.md, „Durchgerechnetes Beispiel“): Zahlen dort anpassen,
    wenn sich hier etwas ändert."""
    from ems import costcenters
    from ems.config import CommunityMonth, CostCenter, EnergyCommunity, GridFeeConfig, TariffPlan
    from ems.economy import add_communities, community_price, tariff_price
    from ems.gridfees import GridFeeService
    from ems.recorder import energy_report
    from ems.vehicles import session_cost
    db = Database(":memory:")
    day, night = int(ts("2026-10-10")), int(ts("2026-10-10", 22))
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", [
        ("site:pv", day, 900e3), ("site:grid_export", day, 500e3), ("site:home", day, 400e3),
        ("site:grid_import", night, 200e3), ("site:home", night, 200e3), ("dev:hz:in", day, 90e3), ("dev:hz:in", night, 10e3)])
    c = EnergyCommunity(name="EEG Muster", kind="eeg_regional", from_date="2026-10-01", export_ct=10, export_fee_ct=1,
                        import_ct=10, import_fee_ct=1, months=[CommunityMonth(month="2026-10", export_kwh=200, import_kwh=50)])
    cfg = EconomyConfig(communities=[c], cost_centers=[CostCenter(name="Heizung", devices=["hz"])],
                        import_tariffs=[TariffPlan(from_date="2026-01-01", ct=15, grid_auto=True)],
                        export_tariffs=[TariffPlan(from_date="2026-01-01", ct=6)])
    gf = GridFeeService(db, lambda: GridFeeConfig(enabled=True, area="steiermark"), lambda: TZ)
    fn = tariff_price(cfg, price, TZ, grid=gf.kwh_ct)
    assert fn("grid_import", day) == pytest.approx(26.85, abs=0.005)
    a, b = ts("2026-10-01", 0), ts("2026-11-01", 0)
    r = energy_report(db, a, b, "month", TZ, fn)
    m = r["costs"]
    assert (m["without_pv"], m["import_cost"], m["export_revenue"], m["benefit"]) == (161.11, 53.70, 30.0, 137.40)
    add_communities(cfg, r, fn, TZ, a, b, gf)
    assert (m["import_cost"], m["export_revenue"], m["benefit"]) == (49.79, 36.0, 147.32)
    cc = costcenters.calculate(db, cfg.cost_centers, fn, TZ, a, b, [])
    k = cc["centers"][0]
    assert (k["pv_eur"], k["grid_eur"], k["total_eur"], k["effect_eur"]) == (5.40, 2.69, 8.09, -18.77)
    lp = community_price(cfg, db, fn, TZ, a, b - 1, gf)
    assert lp("grid_import", day) == pytest.approx(24.89, abs=0.005) and lp("grid_export", day) == 6
    assert session_cost({"energy_wh": 20e3, "pv_wh": 15e3, "start_ts": day}, [(day, 20e3, 15e3)], lp) == pytest.approx(2.14, abs=0.005)
    new = GridFeeConfig(enabled=True, area="steiermark", new_system=True, new_system_from="2027-01-01")
    tf = gf.tariff(date(2027, 2, 1), new)
    assert [round(gf.power_cost(tf, kw)[0] * 1.2 / 100, 2) for kw in (6.0, 2.5)] == [23.11, 9.63]
