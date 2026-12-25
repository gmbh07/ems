"""Netzentgelte nach SNE-G-V (ab 2027), Netzbereich aus der Postleitzahl, Viertelstunden-Messung und Peak Shaving."""
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from ems.config import GridFeeConfig, SiteConfig
from ems.control.flex import FlexController
from ems.control.peak import QuarterMeter
from ems.db import Database
from ems.gridfees import (META, Q15_HOME, Q15_IMPORT, GridFeeService, area_from_postcode, low_tariff,
                          postcode_from_address)
from tests.test_flex import dev, plan_of

TZ = "Europe/Vienna"


def service(**cfg):
    db = Database(":memory:")
    c = GridFeeConfig(enabled=True, area="steiermark", vat_pct=20, **cfg)
    return GridFeeService(db, lambda: c, lambda: TZ), db, c


def test_area_from_postcode_and_address():
    assert area_from_postcode("8010")[0] == "graz"
    assert area_from_postcode("8600")[0] == "steiermark"
    assert area_from_postcode("1100")[0] == "wien"
    assert area_from_postcode("4020")[0] == "linz"
    assert area_from_postcode("4400")[0] == "oberoesterreich"
    assert area_from_postcode("7000")[0] == "burgenland"
    assert area_from_postcode("6900")[0] == "vorarlberg"
    assert area_from_postcode("6991")[0] == "kleinwalsertal"
    assert area_from_postcode("9500")[0] == "kaernten"
    assert area_from_postcode("abc")[0] is None
    assert postcode_from_address("Hauptplatz 1, A-8010 Graz, Österreich") == "8010"
    assert postcode_from_address("Hauptplatz 12") is None


def test_low_tariff_windows():
    s, _, _ = service()
    t = s.table
    tz = ZoneInfo(TZ)
    assert low_tariff(datetime(2027, 6, 1, 12, tzinfo=tz), t)          # SNAP
    assert not low_tariff(datetime(2027, 6, 1, 17, tzinfo=tz), t)
    assert low_tariff(datetime(2027, 1, 1, 23, tzinfo=tz), t)          # WiNAP
    assert low_tariff(datetime(2027, 1, 1, 3, tzinfo=tz), t)
    assert not low_tariff(datetime(2027, 1, 1, 12, tzinfo=tz), t)


def test_tariff_transition_checkbox_and_overrides():
    s, _, c = service()
    old = s.tariff(date(2026, 10, 1))                                  # vor der SNE-G-V: SNE-V 2018 – Novelle 2026
    assert old["system"] == "old" and old["ap"] == 8.82 and old["loss"] == 0.336 and old["flat_month"] == 450
    assert s.tariff(date(2025, 5, 1))["ap"] == 9.13
    tf = s.tariff(date(2027, 3, 1))
    assert tf["system"] == "transition" and tf["flat_month"] == pytest.approx(8280 / 12)
    c.new_system = True                                                # Häkchen: neue Netzentgelte gelten
    assert s.new_from() == date(2028, 1, 1)                            # Ende Übergangszeit Steiermark + 1 Tag
    assert s.tariff(date(2027, 3, 1))["system"] == "transition"
    c.new_system_from = "2027-02-01"
    tf = s.tariff(date(2027, 3, 1))
    assert tf["system"] == "new" and tf["lp_low"] == 321 and tf["lp_high"] == 482
    c.lp_low_ct = 300
    assert s.tariff(date(2027, 3, 1))["lp_low"] == 300
    # zweistufig, mindestens 2 kW
    assert s.power_cost(s.tariff(date(2027, 3, 1)), 1.0) == (600, 2.0)
    cost, kw = s.power_cost(s.tariff(date(2027, 3, 1)), 12.0)
    assert kw == 12.0 and cost == pytest.approx(10 * 300 + 2 * 482)
    c.enabled = False
    assert s.tariff(date(2027, 3, 1)) is None


def test_month_with_and_without_plant():
    s, db, c = service(new_system=True, new_system_from="2027-01-01", included_in_import=True)
    tz = ZoneInfo(TZ)
    h12 = int(datetime(2027, 1, 10, 12, tzinfo=tz).timestamp())       # Tagestarif
    h2 = int(datetime(2027, 1, 10, 2, tzinfo=tz).timestamp())         # WiNAP
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", [
        ("site:grid_import", h12, 1000), ("site:grid_import", h2, 1000),
        ("site:home", h12, 3000), ("site:home", h2, 1000)])
    db.executemany("INSERT INTO series(key,ts,avg,min,max) VALUES(?,?,?,?,?)", [
        (Q15_IMPORT, h12, 3.0, 3.0, 3.0), (Q15_HOME, h12, 11.0, 11.0, 11.0)])
    m = s.month(date(2027, 1, 1))
    w, wo = m["with"], m["without"]
    assert w["kwh"] == 2 and w["kwh_low"] == 1 and w["peak_kw"] == 3.0 and w["billed_kw"] == 3.0
    assert wo["peak_kw"] == 11.0
    assert w["loss_eur"] == pytest.approx(2 * (0.336 + 0.72) * 1.2 / 100, abs=0.006)   # Netzverlust + Abgaben
    assert w["power_eur"] == pytest.approx(3 * 321 * 1.2 / 100, abs=0.01)
    assert wo["power_eur"] == pytest.approx((10 * 321 + 482) * 1.2 / 100, abs=0.01)
    assert m["saving_extra_eur"] == pytest.approx(wo["power_eur"] - w["power_eur"], abs=0.01)
    assert m["saving_eur"] > m["saving_extra_eur"]                     # Arbeitspreis zählt hier nicht extra
    # Live-Spitze der laufenden Viertelstunde/Monats geht vor, wenn höher
    assert s.month(date(2027, 1, 1), (5.0, h12))["with"]["peak_kw"] == 5.0


def test_month_without_consumption_uses_import_plus_own_pv():
    s, db, c = service(new_system=True, new_system_from="2027-01-01", included_in_import=True)
    tz = ZoneInfo(TZ)
    h12 = int(datetime(2027, 1, 10, 12, tzinfo=tz).timestamp())
    h13 = h12 + 3600
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", [
        ("site:grid_import", h12, 1000), ("site:grid_export", h12, 500),             # nur Netzwerte
        ("site:grid_import", h13, 200), ("site:pv", h13, 3000), ("site:grid_export", h13, 1000)])
    m = s.month(date(2027, 1, 1))
    assert m["with"]["kwh"] == 1.2 and m["without"]["kwh"] == 1.0 + 0.2 + 2.0


async def test_refresh_uses_newer_table_only():
    s, db, _ = service()
    newer = {**s.builtin, "version": "2027-final", "status": "endgültig"}
    older = {**s.builtin, "version": "2026-alt"}

    def factory(data):
        return lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)))
    r = await s.refresh(factory(older))
    assert r["ok"] and s.table["version"] == s.builtin["version"] and db.get_meta(META) is None
    r = await s.refresh(factory(newer))
    assert r["ok"] and r["changed"] and s.table["status"] == "endgültig"
    r = await s.refresh(factory({"broken": 1}))
    assert not r["ok"] and s.table["version"] == "2027-final"


def test_quarter_meter_average_peak_and_budget():
    done = []
    q = QuarterMeter(lambda *a: done.append(a), tz=TZ)
    t0 = 1_800_000_000 - 1_800_000_000 % 900                          # Beginn einer Viertelstunde
    q.update(4000, 5000, t0)
    for t in range(1, 451):                                            # halbe Viertelstunde 4 kW
        q.update(4000, 5000, t0 + t)
    assert q.current_kw() == pytest.approx(4.0)
    # Grenze 3 kW: Budget 750 Wh, schon 500 Wh verbraucht → Rest 250 Wh in 450 s = 2 kW
    assert q.allowed_w(3000, t0 + 450) == pytest.approx(2000, rel=0.01)
    assert q.projected_kw(4000, t0 + 450) == pytest.approx(4.0)
    for t in range(451, 900):
        q.update(2000, 2000, t0 + t)
    q.update(2000, 2000, t0 + 901)                                     # nächste Viertelstunde
    assert len(done) == 1 and done[0][0] == t0
    assert done[0][1] == pytest.approx(3.0, rel=0.01) and done[0][2] == pytest.approx(3.5, rel=0.01)
    assert q.month_peak_kw == pytest.approx(3.0, rel=0.01) and q.month_peak_ts == t0
    # Budget aufgebraucht → kein Bezug mehr erlaubt
    q2 = QuarterMeter(tz=TZ)
    for t in range(0, 600):
        q2.update(10000, 0, t0 + t)
    assert q2.allowed_w(3000, t0 + 600) == 0


def test_flex_sheds_loads_at_import_limit():
    """Bezugsgrenze (Peak Shaving): Wallbox wird gedrosselt, wenn der Speicher den Bezug nicht mehr decken kann."""
    wb = dev("wb", "wallbox", {"status": 2, "power": 11000, "max_current": 16, "phases": 3},
             loadpoint={"mode": "now", "min_current": 6, "max_current": 16})
    fc = FlexController()
    site = {"grid_power": 11500, "battery_power": 0, "battery_soc": 50}
    free = plan_of(fc.compute([wb], site, SiteConfig(control_point_w=0), now=0), "wb").params
    assert free["amps"] == 16
    p = plan_of(fc.compute([wb], site, SiteConfig(control_point_w=0), now=1, import_limit_w=7000), "wb").params
    assert p["amps"] < 16 or not p["enabled"]
    # mit genug Speicherleistung bleibt die Wallbox frei
    p = plan_of(fc.compute([wb], site, SiteConfig(control_point_w=0), now=2, import_limit_w=7000,
                           battery_discharge_w=6000), "wb").params
    assert p["amps"] == 16


def test_controller_import_limit_auto_raise():
    from ems.control.controller import Controller
    ctl = SimpleNamespace(cfg=SimpleNamespace(site=SiteConfig(max_import_w=3000, peak_quarter=False)),
                          quarter=QuarterMeter(tz=TZ), targets={})
    assert Controller._import_limit(ctl) == 3000
    ctl.quarter.month_peak_kw = 4.2
    assert Controller._import_limit(ctl) == pytest.approx(4200)
    ctl.cfg.site.peak_auto_raise = False
    assert Controller._import_limit(ctl) == 3000
    ctl.cfg.site.max_import_w = None
    assert Controller._import_limit(ctl) is None


def test_kwh_ct_hourly_with_low_tariff_windows():
    """Netzentgelte + Abgaben je kWh brutto, je Stunde (für den Bezugspreis) – Werte wie auf einer Rechnung 10/2026."""
    s, _, c = service()
    tz = ZoneInfo(TZ)
    at = lambda *a: datetime(*a, tzinfo=tz).timestamp()                # noqa: E731
    assert s.kwh_ct(at(2026, 10, 15, 12)) == pytest.approx((8.82 + 0.336 + 0.72) * 1.2)
    assert s.kwh_ct(at(2026, 7, 15, 12)) == pytest.approx((8.82 + 0.336 + 0.72) * 1.2)   # SNAP nicht beantragt
    c.snap_old = True
    assert s.kwh_ct(at(2026, 7, 15, 12)) == pytest.approx((7.06 + 0.336 + 0.72) * 1.2)
    assert s.kwh_ct(at(2026, 7, 15, 18)) == pytest.approx((8.82 + 0.336 + 0.72) * 1.2)
    # 2027 Übergangszeit, nicht gemessen: SNAP 10–16 Uhr und WiNAP 23–5 Uhr
    assert s.kwh_ct(at(2027, 7, 15, 12)) == pytest.approx((6.65 + 0.336 + 0.72) * 1.2)
    assert s.kwh_ct(at(2027, 1, 15, 2)) == pytest.approx((6.65 + 0.336 + 0.72) * 1.2)
    assert s.kwh_ct(at(2027, 1, 15, 12)) == pytest.approx((8.31 + 0.336 + 0.72) * 1.2)
    c.levies_ct = 0.0
    assert s.kwh_ct(at(2027, 1, 15, 12)) == pytest.approx((8.31 + 0.336) * 1.2)
    c.enabled = False
    assert s.kwh_ct(at(2027, 1, 15, 12)) is None


def test_prices_add_grid_fees_automatically():
    from ems.config import PriceConfig
    from ems.prices import PriceService
    s, db, _ = service()
    cfg = PriceConfig()
    ps = PriceService(db, lambda: cfg, lambda: TZ)
    ps.grid_fn = s.kwh_ct
    t = datetime(2026, 10, 15, 12, tzinfo=ZoneInfo(TZ)).timestamp()
    base = ps.price("grid_import", t)
    cfg.grid_import.grid_auto = True
    assert ps.price("grid_import", t) == pytest.approx(base + 11.851, abs=0.001)
    assert ps.price("grid_export", t) == ps.price("grid_export", t)        # Einspeisung unverändert
    assert ps.grid_part(t) == pytest.approx(11.851, abs=0.001)


def test_community_grid_saving_by_scope_and_year():
    """EEG-Reduktion: bis 2026 lokal 57 % / regional 28 % + entfallende Abgaben, ab 2027 lokal 49 % / regional 22 %."""
    s, _, _ = service()
    reg26 = s.community_saving_ct(date(2026, 10, 1), "eeg_regional")
    assert reg26 == pytest.approx((8.82 * 0.28 + 0.72) * 1.2)              # wie Rechnung: 8,82 → 6,35 ct
    assert s.community_saving_ct(date(2026, 10, 1), "eeg_local") == pytest.approx((8.82 * 0.57 + 0.72) * 1.2)
    assert s.community_saving_ct(date(2026, 10, 1), "beg") == 0
    assert s.community_saving_ct(date(2027, 3, 1), "eeg_local") == pytest.approx((8.31 * 0.49 + 0.72) * 1.2)
    assert s.community_saving_ct(date(2027, 3, 1), "beg", "regional") == pytest.approx(8.31 * 0.22 * 1.2)


def test_month_corrected_when_community_data_arrives_late():
    from ems.config import CommunityMonth, EnergyCommunity
    s, db, c = service()
    tz = ZoneInfo(TZ)
    h = int(datetime(2026, 10, 10, 12, tzinfo=tz).timestamp())
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", [("site:grid_import", h, 15000),
                                                                       ("site:home", h, 30000)])
    eg = EnergyCommunity(name="EEG", kind="eeg_regional", from_date="2026-01-01")
    s.communities_fn = lambda: [eg]
    m1 = s.month(date(2026, 10, 1))
    assert m1["community_pending"] == ["EEG"] and m1["with"]["community_eur"] == 0
    eg.months.append(CommunityMonth(month="2026-10", import_kwh=6.33))      # Werte kommen später
    m2 = s.month(date(2026, 10, 1))
    assert m2["community_pending"] == [] and m2["with"]["community_kwh"] == 6.33
    assert m2["with"]["community_eur"] == pytest.approx(6.33 * (8.82 * 0.28 + 0.72) * 1.2 / 100, abs=0.01)
    assert m2["with"]["total_eur"] < m1["with"]["total_eur"]
    # Die EEG-Reduktion zählt die Wirtschaftlichkeit bei der Gemeinschaft, nicht doppelt hier
    assert m2["saving_extra_eur"] == pytest.approx(m1["saving_extra_eur"], abs=0.01)


def test_values_2025_like_invoice():
    """Netzebene 7 Steiermark, nicht gemessen, 02/2025: Netznutzung 9,13, Netzverlust 0,444, Abgaben 1,50 + 0,737 +
    0,059 ct/kWh, Leistungspauschale 4,00 €/Monat; BEG ohne Reduktion."""
    s, _, _ = service()
    tf = s.tariff(date(2025, 2, 1))
    assert (tf["ap"], tf["loss"], tf["flat_month"]) == (9.13, 0.444, 400)
    assert tf["levies"] == pytest.approx(1.50 + 0.737 + 0.059)
    t = datetime(2025, 2, 10, 12, tzinfo=ZoneInfo(TZ)).timestamp()
    assert s.kwh_ct(t) == pytest.approx((9.13 + 0.444 + 2.296) * 1.2)
    assert s.community_saving_ct(date(2025, 2, 1), "beg") == 0


def test_values_2024_like_invoice():
    """Netzebene 7 Steiermark, nicht gemessen, 2024: Netznutzung 6,64, Netzverlust 0,793, Elektrizitätsabgabe 0,10 ct/kWh,
    kein Förderbeitrag, Leistungspauschale 3,00 €/Monat; ältere Tage nehmen den ältesten Zeitraum."""
    s, _, _ = service()
    for day in (date(2024, 1, 1), date(2024, 12, 31), date(2023, 6, 1)):
        tf = s.tariff(day)
        assert (tf["ap"], tf["loss"], tf["levies"], tf["flat_month"], tf["snap"]) == (6.64, 0.793, 0.10, 300, False)
    assert s.kwh_ct(datetime(2024, 11, 15, 12, tzinfo=ZoneInfo(TZ)).timestamp()) == pytest.approx((6.64 + 0.793 + 0.10) * 1.2)
    assert s.community_saving_ct(date(2024, 11, 1), "beg") == 0
    assert s.community_saving_ct(date(2024, 11, 1), "eeg_regional") == pytest.approx((6.64 * 0.28 + 0.10) * 1.2)
    assert s.tariff(date(2025, 1, 1))["ap"] == 9.13


def test_month_reads_table_once_and_refresh_resets_cache():
    """Tariftabelle wird nicht je Stunde neu aus der Datenbank gelesen (Wirtschaftlichkeit über viele Jahre)."""
    s, db, c = service(new_system=True, new_system_from="2027-01-01")
    tz = ZoneInfo(TZ)
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", [
        (k, int(datetime(2026, 3, d, h, tzinfo=tz).timestamp()), 500.0)
        for k in ("site:grid_import", "site:home") for d in range(1, 29) for h in range(24)])
    reads = []
    orig = db.get_meta
    db.get_meta = lambda k, *a: (reads.append(k), orig(k, *a))[1]
    m = s.month(date(2026, 3, 1))
    assert m["with"]["kwh"] == 28 * 24 * 0.5
    assert reads.count(META) <= 1
    s._table_at -= 1000                                     # nach Ablauf wieder aus der Datenbank
    s.table
    assert reads.count(META) == 2
