"""Wirkungsgrad Laden → Entladen je Speicher (erfundene Werte)."""
from ems.db import Database
from ems.storage_eff import efficiency

NOW = 1_700_000_000 // 3600 * 3600


def _db(tmp_path, days=60, ch=10_000.0, dis=8_500.0):
    db = Database(str(tmp_path / "e.db"))
    rows = []
    for d in range(days):
        t = NOW - (d + 1) * 86400
        rows += [("dev:s1:charge", t + 10 * 3600, ch), ("dev:s1:discharge", t + 20 * 3600, dis)]
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", rows)
    return db


def test_efficiency_per_period_without_capacity(tmp_path):
    e = efficiency(_db(tmp_path), "s1", None, now=NOW + 60)
    ids = [p["id"] for p in e["periods"]]
    assert ids == ["30d", "all"]          # Aufzeichnung kürzer als 12 Monate → keine doppelte Zeile
    p30 = e["periods"][0]
    assert p30["charge_wh"] == 300_000 and p30["discharge_wh"] == 255_000
    assert p30["eff_pct"] == 85.0 and p30["loss_wh"] == 45_000
    assert "Kapazität unbekannt" in p30["note"]


def test_soc_change_is_taken_into_account(tmp_path):
    db = _db(tmp_path)
    start = NOW - 30 * 86400
    # Anfang 20 %, Ende 80 % bei 10 kWh: 6 kWh stecken noch im Speicher
    db.executemany("INSERT INTO series(key,ts,avg,min,max) VALUES(?,?,?,?,?)",
                   [("dev:s1:m:battery_soc", start + 300, 20, 20, 20), ("dev:s1:m:battery_soc", NOW - 300, 80, 80, 80)])
    e = efficiency(db, "s1", 10_000, now=NOW + 60, counters=(1_000_000, 900_000))
    p30 = e["periods"][0]
    assert p30["stored_wh"] == 6000
    assert p30["eff_pct"] == round(100 * (255_000 + 6000) / 300_000, 1)
    assert p30["note"] is None
    assert e["counter"]["eff_pct"] == 90.0


def test_too_little_charge_and_no_battery(tmp_path):
    db = _db(tmp_path, days=2, ch=1000, dis=900)
    e = efficiency(db, "s1", 10_000, now=NOW + 60)
    assert e["periods"][0]["eff_pct"] is None and "zu wenig" in e["periods"][0]["note"]
    assert efficiency(db, "other", None, now=NOW) is None
