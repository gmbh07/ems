"""Notstromspeicher: Aufteilung beim Laden/Entladen, Reserve und empfohlener Ladestand."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from ems import backup as bk
from ems.config import BatteryConfig, Config
from ems.control.allocator import BatteryUnit, allocate_battery
from ems.db import Database
from test_multi_inverter import Plant

TZ = ZoneInfo("Europe/Vienna")


def units(soc_a=60, soc_b=60, reserve=40, max_a=5000):
    return [BatteryUnit("a", soc_a, 10, 100, 5000, max_a), BatteryUnit("b", soc_b, reserve, 100, 5000, 5000, backup=True)]


def test_discharge_share_and_fallback():
    r = allocate_battery(-2000, units())
    assert r == {"a": pytest.approx(-1600), "b": pytest.approx(-400)}
    assert allocate_battery(-2000, units(), backup_share=0)["b"] == 0
    assert allocate_battery(-2000, units(soc_a=10)) == {"a": 0, "b": pytest.approx(-2000)}        # andere leer
    assert allocate_battery(-2000, units(soc_b=40)) == {"a": pytest.approx(-2000), "b": 0}        # Reserve erreicht
    assert allocate_battery(-4000, units(max_a=1000)) == {"a": pytest.approx(-1000), "b": pytest.approx(-3000)}
    assert allocate_battery(-2000, units(soc_a=10, soc_b=40)) == {"a": 0, "b": 0}
    only = [BatteryUnit("b", 60, 40, 100, 5000, 5000, backup=True)]
    assert allocate_battery(-2000, only) == {"b": pytest.approx(-2000)}


def test_charge_backup_first():
    assert allocate_battery(3000, units(soc_b=30)) == {"a": 0, "b": pytest.approx(3000)}
    assert allocate_battery(7000, units(soc_b=30)) == {"a": pytest.approx(2000), "b": pytest.approx(5000)}
    assert allocate_battery(3000, units(soc_b=100)) == {"a": pytest.approx(3000), "b": 0}          # voll: die anderen


def test_nearly_empty_goes_first():
    def low(**kw):
        a, b = units(soc_a=11, **kw)
        a.low = True
        return [a, b]
    ab = lambda a, b: {"a": pytest.approx(a), "b": pytest.approx(b)}                   # noqa: E731
    assert allocate_battery(3000, low()) == ab(3000, 0)
    assert allocate_battery(7000, low()) == ab(5000, 2000)
    assert allocate_battery(7000, low(soc_b=30)) == ab(2000, 5000)                     # unter der Notstromreserve: der geht vor
    assert allocate_battery(20000, low()) == ab(5000, 5000)


def test_charge_above_reserve_with_share_until_soc():
    ab = lambda a, b: {"a": pytest.approx(a), "b": pytest.approx(b)}                   # noqa: E731
    for soc in (40, 60, 89.9):                                                         # Reserve erreicht: 70 % von 5 kW zuerst
        assert allocate_battery(3000, units(soc_b=soc)) == ab(0, 3000)
        assert allocate_battery(6000, units(soc_b=soc)) == ab(2500, 3500)
    assert allocate_battery(9500, units()) == ab(5000, 4500)                           # andere an der Grenze: auch mehr
    assert allocate_battery(6000, units(soc_a=100)) == ab(0, 5000)                     # andere voll
    r = allocate_battery(3000, units(soc_b=90))                                        # ab 90 % dynamisch: der leerere bekommt mehr
    assert r["a"] > r["b"] > 0 and sum(r.values()) == pytest.approx(3000)
    assert allocate_battery(6000, units(), charge_share=.5) == ab(3500, 2500)
    assert allocate_battery(3000, units(soc_b=80), charge_soc=80)["a"] > 0
    assert allocate_battery(6000, units(reserve=95, soc_b=92)) == ab(1000, 5000)       # Reserve über 90 % geht vor
    weak = units()
    weak[1].max_charge, weak[1].rated_charge = 4000, 5000                              # nimmt gerade weniger: Anteil vom Nennwert
    assert allocate_battery(6000, weak) == ab(2500, 3500)
    assert allocate_battery(0, units()) == {"a": 0, "b": 0}


def test_backup_reserve():
    assert BatteryConfig(backup=True, backup_soc=45).backup_reserve(70) == 45
    assert BatteryConfig(backup=False, backup_soc=45).backup_reserve() is None and BatteryConfig(backup=True).backup_reserve() is None
    auto = BatteryConfig(backup=True, backup_auto=True, backup_auto_min=30, backup_auto_max=70)
    assert [auto.backup_reserve(x) for x in (None, 20, 55, 90)] == [30, 30, 55, 70]
    assert BatteryConfig(backup=True, backup_auto=True, backup_soc=50).backup_reserve() == 50      # noch keine Empfehlung
    with pytest.raises(ValueError):
        BatteryConfig(backup=True, backup_auto=True, backup_auto_min=80, backup_auto_max=40)


def test_auto_raises_at_once_and_lowers_once_a_day():
    a = bk.next_advice(None, 50, "2026-10-01")
    assert a == {"soc": 50, "day": "2026-10-01"}
    assert bk.next_advice(a, 45, "2026-10-01") == a and bk.next_advice(a, 50, "2026-10-05") == a
    up = bk.next_advice(a, 65, "2026-10-01")
    assert up["soc"] == 65 and bk.next_advice(up, 50, "2026-10-02") == {"soc": 50, "day": "2026-10-02"}


async def test_app_follows_advice(tmp_path):
    from ems.app import EmsApp
    raw = {"database": str(tmp_path / "ems.db"), "site": {"timezone": "Europe/Vienna"}, "devices": [
        {"id": "h", "name": "Hybrid", "kind": "hybrid", "driver": "solinteg_hybrid", "host": "192.0.2.1", "rated_power_w": 10000,
         "battery": {"min_soc": 10, "capacity_wh": 10000, "backup": True, "backup_auto": True, "backup_auto_min": 20, "backup_auto_max": 60}}]}
    app = EmsApp(Config.model_validate(raw), raw)
    app._first_start_import()
    row = app.db.get_device("h")
    d = app._spawn(row)
    assert d.reserve_soc == 20                                     # noch keine Empfehlung: untere Grenze
    async def advice(dev_id):
        return {"soc": app.test_soc}
    app.backup_advice = advice
    app.test_soc = 45
    await app.update_reserves()
    assert d.reserve_soc == 45 and "20 % → 45 %" in app.db.query("SELECT message FROM events ORDER BY id DESC")[0]["message"]
    app.test_soc = 90
    await app.update_reserves()
    assert d.reserve_soc == 60 and d.to_dict()["backup_reserve"] == 60
    app.test_soc = None                                            # Kapazität gerade nicht lesbar
    await app.update_reserves()
    assert d.reserve_soc == 60
    app.devices.clear()
    assert app._spawn(row).reserve_soc == 60                       # nach einem Neustart gilt der letzte Wert
    app.db.close()


async def test_controller_uses_share_and_reserve():
    p = Plant(soc_dc=60, soc_ac=60, load=4000)
    h = next(d for d in p.ctl.devices if d.id == "h")
    h.cfg.battery.backup, h.cfg.battery.backup_soc = True, 50
    await p.run(sun_s=0, sun_h=0)
    assert p.h.values["battery_power"] == pytest.approx(-800, abs=60) and p.a.values["battery_power"] == pytest.approx(-3200, abs=60)
    p.h.values["battery_soc"] = 50
    await p.run(sun_s=0, sun_h=0)
    assert p.h.values["battery_power"] == 0 and p.a.values["battery_power"] == pytest.approx(-4000, abs=60)
    assert "Notstromreserve 50 %" in p.ctl.battery_note
    p.h.raw["island"], p.meter_ok = 1, False                       # Stromausfall: Speicher ist frei
    await p.run(3, sun_s=0, sun_h=0)
    assert h.batt_sp.value is None


def _t(*a):
    return datetime(*a, tzinfo=TZ).timestamp()


def test_night_from_sunset_to_sunrise():
    def clock(day, lat=48.21, lon=16.37):
        return [datetime.fromtimestamp(t, TZ) for t in bk.night(day, TZ, lat, lon)]
    a, b = clock(date(2026, 6, 21))
    assert abs((a - datetime(2026, 6, 21, 20, 58, tzinfo=TZ)).total_seconds()) < 120
    assert abs((b - datetime(2026, 6, 22, 4, 54, tzinfo=TZ)).total_seconds()) < 120
    a, b = clock(date(2026, 12, 21))
    assert abs((a - datetime(2026, 12, 21, 16, 3, tzinfo=TZ)).total_seconds()) < 120
    assert abs((b - datetime(2026, 12, 22, 7, 43, tzinfo=TZ)).total_seconds()) < 120
    a, b = bk.night(date(2026, 6, 21), TZ, 70.0, 25.0)             # Mitternachtssonne: keine Nacht
    assert a == b


def test_requirement_and_soc():
    sunset, sunrise, sunset2 = _t(2026, 3, 2, 17, 30), _t(2026, 3, 3, 6, 30), _t(2026, 3, 3, 17, 30)
    load = [500.0] * 24
    hour = lambda b: datetime.fromtimestamp(b, TZ).hour            # noqa: E731
    def need(pv):
        return bk.requirement(load, lambda b: pv.get(hour(b), 0.0), sunset, sunrise, sunset2, TZ)
    sunny = {h: 2000.0 for h in range(8, 17)}
    assert need(sunny) == pytest.approx((13 * 500, 14.5 * 500, 250))                     # Nacht, dann 1,5 h bis die PV reicht
    dark, peak, left = need({})
    assert dark == pytest.approx(6500) and peak == left == pytest.approx(24 * 500)       # keine PV: auch der ganze Tag
    dark, peak, left = need({h: 500.0 for h in range(6, 18)})
    assert peak == pytest.approx(6500) and 5500 < left <= 6500                           # deckt den Verbrauch, lädt kaum
    assert bk.recommend(4750, 10000) == (55, True) and bk.recommend(20000, 10000, 95) == (95, False)
    assert bk.cover_hours(55, 10000, [(500.0, 0.0)] * 24, 0) == 9 and bk.cover_hours(100, 10000, [(0.0, 0.0)] * 24, 0) == 72


def _fill(db, key, t0, days, fn):
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)",
                   [(key, t0 + i * 3600, fn(datetime.fromtimestamp(t0 + i * 3600, TZ))) for i in range(days * 24)])


def _cfg(**site):
    return Config.model_validate({"site": {"timezone": "Europe/Vienna", **site},
                                  "forecast": {"latitude": 47.07, "longitude": 15.44, "base_load_w": 300,
                                               "planes": [{"kwp": 10, "tilt": 30, "azimuth": 0}]}})


def test_seasons_without_measurements(tmp_path):
    now = _t(2026, 6, 20, 12)
    r = bk.BackupPlanner(Database(tmp_path / "a.db"), _cfg()).compute("h", 10000, 10000, now)
    m = r["months"]
    assert r["load_source"] == "base" and r["pv_source"] == "model" and 15 < r["pv_day_wh"] / 1000 < 45
    assert m[11] > 1.7 * m[5] and m[0] > m[3] and m[5] == pytest.approx(300 * 1.1 * 8, rel=0.05)
    assert r["night_wh"] == pytest.approx(m[5], rel=0.01) and r["night_wh"] <= r["need_wh"] < r["night_wh"] + 700
    assert r["left_wh"] < 400                                      # am Tag fast ganz wieder geladen


def test_measured_consumption_without_shed_loads(tmp_path):
    db = Database(tmp_path / "b.db")
    now, t0 = _t(2026, 6, 20, 12), int(_t(2026, 5, 25))
    _fill(db, "site:home", t0, 26, lambda t: 1500 if t.hour in (1, 2) else 500)
    _fill(db, "site:ev", t0, 26, lambda t: 1000 if t.hour in (1, 2) else 0)
    _fill(db, "dev:h:pv", t0, 26, lambda t: 3000 if 5 <= t.hour < 21 else 0)
    _fill(db, "site:pv", t0, 26, lambda t: 6000 if 5 <= t.hour < 21 else 0)
    r = bk.BackupPlanner(db, _cfg()).compute("h", 10000, 20000, now)
    # ohne Wallbox bleibt jede Stunde gleich – das ist trotzdem eine Messung, keine verteilte Tagessumme
    assert r["load_source"] == "season" and r["pv_source"] == "measured" and r["start_hour"] == 21
    assert r["night_wh"] == pytest.approx(8 * 500 * 1.1, rel=0.03) and r["sunset"] == "20:57" and r["sunrise"] in ("05:02", "05:03")
    more = bk.BackupPlanner(db, _cfg(island_shed_loads=False)).compute("h", 10000, 20000, now)
    assert more["night_wh"] == pytest.approx(r["night_wh"] + 2 * 1000 * 1.1)


def test_daily_sums_get_measured_course(tmp_path):
    """Importierte Tagessummen sind gleichmäßig verteilt: Die Menge zählt, der Tagesverlauf kommt aus echten Messungen."""
    db, now = Database(tmp_path / "d.db"), _t(2026, 6, 20, 12)
    _fill(db, "site:home", int(_t(2025, 6, 10)), 20, lambda t: 1000)                     # 24 kWh je Tag
    _fill(db, "site:home", int(_t(2026, 4, 1)), 20, lambda t: 200 if t.hour < 6 or t.hour >= 20 else 800)
    r = bk.BackupPlanner(db, _cfg()).compute("h", 10000, 10000, now)
    share = 200 / (10 * 200 + 14 * 800)
    assert r["load_source"] == "daily" and r["night_wh"] == pytest.approx(8 * 24000 * share * 1.1, rel=0.03)


def test_days_with_missing_night_values_do_not_count(tmp_path):
    """Fehlt im Import der Netzbezug, ist der Verbrauch nachts 0 – solche Tage würden die Reserve viel zu klein machen."""
    db, now = Database(tmp_path / "e.db"), _t(2026, 6, 20, 12)
    _fill(db, "site:home", int(_t(2026, 6, 1)), 10, lambda t: 0 if t.hour < 6 or t.hour >= 20 else 3000)
    planner = bk.BackupPlanner(db, _cfg())
    assert planner.compute("h", 10000, 10000, now)["load_source"] == "base"
    _fill(db, "site:home", int(_t(2026, 6, 11)), 8, lambda t: 700 if t.hour < 6 else 900)
    r = planner.compute("h", 10000, 10000, now)
    assert r["load_source"] == "season" and r["night_wh"] > 8 * 700
    spread = {h: 500.0 for h in range(24)}
    assert bk._spread(spread) and bk._spread({**spread, 2: 1000.0}) and not bk._spread({**spread, 2: 900, 9: 700, 18: 800})


class Fc:
    active = True

    def __init__(self, t0, w, hours=72, band=None):
        self.raw, self.band = {int(t0) + i * 3600: w(datetime.fromtimestamp(t0 + i * 3600, TZ)) for i in range(hours)}, band

    def hours(self, now, span):
        b0 = int(now) // 3600 * 3600
        return [(b, self.raw.get(b, 0.0), 0.0) for b in range(b0, b0 + span * 3600, 3600)]

    def band_at(self, b):
        return self.band


def test_forecast_decides_what_the_day_after_needs(tmp_path):
    now, db = _t(2026, 12, 20, 12), Database(tmp_path / "c.db")
    def run(w, t=now, **kw):
        return bk.BackupPlanner(db, _cfg(), Fc(_t(2026, 12, 20), w, **kw)).compute("h", 10000, 10000, t)
    day = lambda w: lambda t: w if 8 <= t.hour < 16 else 0.0       # noqa: E731
    usual = bk.BackupPlanner(db, _cfg()).compute("h", 10000, 10000, now)
    dark, sunny = run(day(0.0)), run(day(5000.0))
    assert dark["pv_source"] == sunny["pv_source"] == "forecast" and usual["pv_source"] == "model"
    assert dark["night_wh"] == sunny["night_wh"] == usual["night_wh"] == pytest.approx(15.65 * 330, rel=0.02)
    assert dark["need_wh"] == pytest.approx(24 * 330, rel=0.01) and dark["left_wh"] == dark["need_wh"]
    assert sunny["extra_wh"] < 200 and sunny["left_wh"] < 200      # schönes Wetter: nur die Nacht zählt
    # nur der Tag nach der Nacht zählt, nicht der heutige
    assert run(lambda t: 5000.0 if t.day == 20 else 0.0)["need_wh"] == pytest.approx(dark["need_wh"])
    # unsicheres Wetter: unterer Wert der Modelle statt des Sicherheitsanteils
    assert run(day(450.0))["pv_day_wh"] == pytest.approx(8 * 450 * 0.8) and run(day(450.0), band=[0.5, 1.4])["pv_day_wh"] == pytest.approx(8 * 450 * 0.5)
    # Prognose endet vor dem nächsten Sonnenuntergang: übliches Wetter
    assert run(day(5000.0), hours=34)["pv_source"] == "model"
    # nach Mitternacht gilt noch dieselbe Nacht, nach Sonnenaufgang die nächste
    assert run(day(5000.0), _t(2026, 12, 21, 3))["need_wh"] == pytest.approx(sunny["need_wh"])
    assert run(lambda t: 5000.0 if t.day == 21 else 0.0, _t(2026, 12, 21, 9))["extra_wh"] > 2000


async def test_advice_for_a_small_storage(tmp_path):
    from ems.app import EmsApp
    raw = {"database": str(tmp_path / "ems.db"), "site": {"timezone": "Europe/Vienna"}, "devices": [
        {"id": "h", "name": "Hybrid", "kind": "hybrid", "driver": "solinteg_hybrid", "host": "192.0.2.1", "rated_power_w": 10000,
         "battery": {"min_soc": 10, "capacity_wh": 10000, "backup": True, "backup_soc": 30}}]}
    app = EmsApp(Config.model_validate(raw), raw)
    app._first_start_import()
    app.forecast.raw = {}
    big, small = await app.backup_advice("h", 60000), await app.backup_advice("h", 2000)
    assert big["enough"] and big["night_enough"] and 5 < big["night_soc"] <= big["soc"] < 60 and big["cover_h"] >= 7
    assert not small["enough"] and not small["night_enough"] and small["soc"] == 100 and len(small["months"]) == 12
    assert big["cover_set_h"] > small["cover_set_h"] and ":" in big["sunset"]
    app.db.close()
