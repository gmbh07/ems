"""Kostenstellen: Geräteverbrauch zählt nicht als Ersparnis, PV-Anteil zum Einspeisetarif, Netzanteil zum Bezugspreis."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ems import history_import as hi
from ems.config import CostCenter, EconomyConfig, Investment, TariffPlan
from ems.costcenters import candidates
from ems.db import Database
from ems.economy import calculate

TZ = "Europe/Vienna"
KEY = "dev:rod:in"


def ts(s):
    return datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(TZ)).timestamp()


def price(key, t):
    return 30.0


def put(db, t, **vals):
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)",
                   [(KEY if k == "rod" else f"site:{k}", int(ts(t)), float(v)) for k, v in vals.items()])


@pytest.fixture
def db(tmp_path):
    db = Database(str(tmp_path / "e.db"))
    db.add_device({"id": "rod", "name": "Heizstab", "driver": "x", "kind": "heater"}, "rod")
    return db


def cfg(credit=False, on=True, **kw):
    return EconomyConfig(investments=[Investment(date="2026-05-01", amount=1000)],
                         export_tariffs=[TariffPlan(from_date="2026-05-01", to_date="2026-05-31", ct=6),
                                         TariffPlan(from_date="2026-06-01", ct=10)],
                         cost_centers=[CostCenter(name="Heizung", devices=["rod"], credit=credit)] if on else [], **kw)


def calc(db, c, gridfees=None):
    return calculate(db, c, price, TZ, ts("2026-06-20T12:00"), gridfees)


def test_feed_in_tariff_of_the_month_and_grid_share(db):
    put(db, "2026-05-10T12:00", home=5000, grid_import=0, grid_export=2000, pv=7000, rod=4000)
    put(db, "2026-06-10T12:00", home=10000, grid_import=2000, grid_export=0, pv=8000, rod=5000)
    base, r, cr = calc(db, cfg(on=False)), calc(db, cfg()), calc(db, cfg(credit=True))
    c = r["cost_centers"][0]
    june, may = c["months"]
    assert c["devices"][0]["years"] == {"2026": 9.0} and c["devices"][0]["kwh"] == 9.0
    assert (may["month"], may["pv_kwh"], may["feed_ct"], may["pv_eur"], may["grid_kwh"]) == ("2026-05", 4, 6, 0.24, 0)
    # Juni: 20 % des Verbrauchs aus dem Netz, keine Einspeisung → Tarif zur Monatsmitte
    assert (june["pv_kwh"], june["grid_kwh"], june["pv_eur"], june["grid_eur"], june["total_eur"]) == (4, 1, 0.4, 0.3, 0.7)
    # Vorteil: PV-Anteil zählt nicht mehr zum Strompreis, Netzanteil war und ist neutral
    assert r["measured_benefit"] == pytest.approx(base["measured_benefit"] - 8 * 0.30, abs=0.011)
    assert cr["measured_benefit"] == pytest.approx(r["measured_benefit"] + 0.24 + 0.40, abs=0.011)
    assert cr["cost_centers"][0]["total_eur"] == c["total_eur"]
    # auch Prognose und Monatswerte ohne diese Ersparnis
    days = (ts("2026-06-20T12:00") - ts("2026-05-10T12:00")) / 86400
    assert base["annual_benefit"] - r["annual_benefit"] == pytest.approx(8 * 0.30 / days * 365, abs=0.02)
    assert sum(m["benefit"] for m in r["months"]) == pytest.approx(r["measured_benefit"], abs=0.1)


def test_same_as_plant_without_the_device(db, tmp_path):
    put(db, "2026-06-10T12:00", home=10000, grid_import=2000, grid_export=1000, pv=9000, rod=5000)
    other = Database(str(tmp_path / "o.db"))
    put(other, "2026-06-10T12:00", home=5000, grid_import=1000, grid_export=1000, pv=5000)
    assert calc(db, cfg())["measured_benefit"] == pytest.approx(calc(other, cfg(on=False))["measured_benefit"], abs=0.011)


def test_daily_site_values(db):
    """Verbrauch und Bezug als Tageswerte importiert: Netzanteil des ganzen Tages (hier 25 %)."""
    csv = "Datum;Verbrauch [kWh];Netzbezug [kWh]\n" + "\n".join(f"{d:02d}.06.2026;24;6" for d in range(8, 13))
    info = hi.analyse(hi.read_rows(csv.encode()))
    hi.apply(db, info, {c["index"]: {"key": c["key"], "unit": "kWh"} for c in info["columns"]}, TZ, "t.csv",
             now=ts("2026-06-20T00:00"))
    put(db, "2026-06-10T11:00", rod=8000)
    m = calc(db, cfg())["cost_centers"][0]["months"][0]
    assert (m["pv_kwh"], m["grid_kwh"], m["estimated_kwh"], m["effect_eur"]) == (6, 2, 8, -1.8)


def test_measured_import_limits_the_grid_share(db):
    """Verbrauch auf den Tag verteilt, Netzbezug gemessen: höchstens der Bezug der Stunde kam aus dem Netz."""
    for h in range(24):
        put(db, f"2026-06-10T{h:02d}:00", home=1000, grid_import=500 if h in (3, 11) else 0)
    put(db, "2026-06-10T11:00", rod=8000)
    m = calc(db, cfg())["cost_centers"][0]["months"][0]
    assert (m["pv_kwh"], m["grid_kwh"], m["estimated_kwh"]) == (7.5, 0.5, 8)


def test_missing_site_values(db):
    put(db, "2026-06-10T12:00", home=1000)
    put(db, "2026-06-11T11:00", rod=3000)                      # Kosten ja, vom Vorteil ist nichts abzuziehen
    m = calc(db, cfg())["cost_centers"][0]["months"][0]
    assert (m["total_eur"], m["effect_eur"], m["estimated_kwh"]) == (0.3, 0, 3)


def test_grid_fees_outside_of_the_price(db):
    put(db, "2026-06-10T12:00", home=10000, grid_import=2000, grid_export=1000, pv=9000, rod=5000)

    class Fees:
        def __init__(self, included):
            self.included = included

        def months(self, a, b):
            return [{"month": "2026-06", "included": self.included, "saving_extra_eur": 0.8, "saving_power_eur": 0.0,
                     "without": {"kwh": 10.0, "energy_eur": 0.7, "loss_eur": 0.3}, "with": {}}]
    out = calc(db, cfg(), Fees(False))["cost_centers"][0]
    assert (out["grid_eur"], out["effect_eur"]) == (0.4, -1.6)     # 30 ct + 10 ct Netzentgelte
    inc = calc(db, cfg(), Fees(True))["cost_centers"][0]
    assert (inc["grid_eur"], inc["effect_eur"]) == (0.3, -1.2)


def test_config_rejects_double_use():
    a = CostCenter(name=" Heizung ", devices=["a", "a"])
    assert a.name == "Heizung" and a.devices == ["a"] and a.credit
    with pytest.raises(ValueError, match="nur einer Kostenstelle"):
        EconomyConfig(cost_centers=[a, CostCenter(name="Auto", devices=["a"])])
    with pytest.raises(ValueError, match="eigenen Namen"):
        EconomyConfig(cost_centers=[a, CostCenter(name="heizung")])
    with pytest.raises(ValueError):
        CostCenter(name="  ")


LOXONE = """Datum;Zeit;Zählerstand [kWh]
24.10.2026;09:00:00;1000,000
24.10.2026;10:00:00;1002,500
24.10.2026;10:30:00;1003,000
24.10.2026;11:00:00;1004,000
24.10.2026;12:00:00;0,000
24.10.2026;13:00:00;1005,000
25.10.2026;02:00:00;1005,000
25.10.2026;02:00:00;1005,500
25.10.2026;03:00:00;1006,000
26.10.2026;03:00:00;2,000
26.10.2026;04:00:00;5,000
"""


def test_meter_reading_import(db):
    info = hi.analyse(hi.read_rows(LOXONE.encode()))
    col = info["columns"][0]
    assert len(info["columns"]) == 1 and col["unit"] == "kWh-Stand" and info["start"] == "2026-10-24T09:00:00"
    res = hi.apply(db, info, {col["index"]: {"key": KEY, "unit": col["unit"]}}, TZ, "loxone.csv", now=ts("2026-11-01T00:00"))
    got = {r["bucket"]: r["wh"] for r in db.query("SELECT bucket, wh FROM energy WHERE key=?", (KEY,))}
    assert got[int(ts("2026-10-24T09:00"))] == 2500 and got[int(ts("2026-10-24T10:00"))] == 1500
    assert sum(got.values()) == pytest.approx(6000 + 3000, abs=0.1)  # Aussetzer zählt nicht, Rücksetzen beginnt neu
    fold = int(ts("2026-10-25T03:00")) - 3600                 # zweite Stunde 02:00 der Zeitumstellung
    assert got[fold] == 500 and got[fold - 3600] == 500
    assert not db.query("SELECT 1 FROM energy WHERE key LIKE 'site:%'")
    assert candidates(db)[0]["kwh"] == pytest.approx(9, abs=0.05)
    hi.undo(db, res["id"])
    assert not db.query("SELECT 1 FROM energy")


def test_power_import_for_device(db):
    csv = "Datum;Zeit;Leistung [kW]\n" + "\n".join(f"01.06.2026;{h:02d}:{m:02d}:00;{'4,000' if h == 12 else '0,000'}"
                                                    for h in range(24) for m in (0, 30))
    info = hi.analyse(hi.read_rows(csv.encode()))
    hi.apply(db, info, {info["columns"][0]["index"]: {"key": KEY, "unit": "kW"}}, TZ, "p.csv", now=ts("2026-07-01T00:00"))
    assert db.one("SELECT TOTAL(wh) AS s FROM energy WHERE key=?", (KEY,))["s"] == 4000


def test_candidates_use_the_kind_of_the_running_device(db):
    db.add_device({"id": "wr", "name": "WR", "driver": "x"}, "wr")
    db.add_device({"id": "old", "name": "Alt", "driver": "x"}, "old")
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", [("dev:old:pv", 0, 5.0)])
    assert [d["series_id"] for d in candidates(db, {"wr": "inverter", "rod": "heater"})] == ["rod"]
