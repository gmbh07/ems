"""Lesen über eigene Verbindungen, Auswertungen und vorgehaltene Wirtschaftlichkeit."""
import asyncio
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ems import eco_cache
from ems.app import EmsApp
from ems.config import Config
from ems.db import Database
from ems.localday import LocalDays
from ems.recorder import Recorder, energy_report

VIE = ZoneInfo("Europe/Vienna")


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "e.db")
    yield d
    d.close()


def test_reading_does_not_wait_for_a_writer(db):
    db.set_meta("a", 1)
    with db._lock:                                           # jemand schreibt gerade lange
        db._conn.execute("BEGIN")
        db._conn.execute("UPDATE meta SET value='2' WHERE key='a'")
        got = []
        t = threading.Thread(target=lambda: got.append(db.get_meta("a")))
        t.start()
        t.join(3)
        assert got == ["1"]                                  # sofort, mit dem letzten gespeicherten Stand
        db._conn.execute("COMMIT")
    assert db.get_meta("a") == "2"


def test_own_transaction_is_visible_and_readers_cannot_write(db):
    def rows():
        for i in range(3):
            yield (f"k{i}", str(db.one("SELECT COUNT(*) n FROM meta")["n"]))
    db.executemany("INSERT INTO meta(key,value) VALUES(?,?)", rows())
    assert [r["value"] for r in db.query("SELECT value FROM meta ORDER BY key")] == ["0", "1", "2"]
    with pytest.raises(Exception, match="readonly|read-only"):
        db.query("DELETE FROM meta")
    assert db.rows("SELECT COUNT(*) FROM meta") == [(3,)]


def test_connections_are_reused_and_closed(tmp_path):
    db = Database(tmp_path / "e.db")
    ts = [threading.Thread(target=lambda: [db.query("SELECT 1 AS x") for _ in range(20)]) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert 1 <= len(db._readers) <= 6
    done = []
    db._pool.submit(lambda: (time.sleep(0.2), db.set_meta("spaet", 1), done.append(1)))
    db.close()                                               # noch wartende Messwerte werden gespeichert
    assert done and not db._readers
    db2 = Database(tmp_path / "e.db")
    assert db2.get_meta("spaet") == "1"
    db2.backup(str(tmp_path / "kopie.db"))
    db2.close()
    db3 = Database(tmp_path / "kopie.db")
    assert db3.get_meta("spaet") == "1"
    db3.close()


@pytest.mark.parametrize("make", [lambda p: Database(p / "e.db"), lambda p: Database(":memory:")])
def test_keys_by_prefix(tmp_path, make):
    db = make(tmp_path)
    assert db.keys("energy") == []
    db.executemany("INSERT INTO energy VALUES(?,?,?)", [(k, t, 1.0) for k in ("dev:a:pv", "site:home", "site:pv", "sitf")
                                                        for t in range(50)])
    assert db.keys("energy") == ["dev:a:pv", "site:home", "site:pv", "sitf"]
    assert db.keys("energy", "site:") == ["site:home", "site:pv"]


def test_local_days_across_time_change():
    day = LocalDays(VIE)
    for start in (datetime(2026, 3, 28, tzinfo=VIE), datetime(2026, 10, 24, tzinfo=VIE)):
        t0 = int(start.timestamp())
        for t in [*range(t0, t0 + 4 * 86400, 900), *range(t0 + 86400, t0, -3600)]:
            assert day(t) == datetime.fromtimestamp(t, VIE).date()


def test_energy_report_without_devices(db):
    t0 = int(datetime(2026, 10, 24, tzinfo=VIE).timestamp())
    db.executemany("INSERT INTO energy VALUES(?,?,?)", [(k, t0 + h * 3600, 100.0) for h in range(73)
                                                        for k in ("site:pv", "site:grid_import", "dev:x:pv")])
    full = energy_report(db, t0, t0 + 73 * 3600, "day", "Europe/Vienna", lambda k, t: 10.0)
    assert [(b["t"], b["pv"], b["dev:x:pv"]) for b in full["buckets"]] == [
        ("2026-10-24", 2400, 2400), ("2026-10-25", 2500, 2500), ("2026-10-26", 2400, 2400)]   # 25-Stunden-Tag
    site = energy_report(db, t0, t0 + 73 * 3600, "day", "Europe/Vienna", lambda k, t: 10.0, devices=False)
    assert site["devices"] == [] and len(full["devices"]) == 1
    assert site["site"] == full["site"] and site["costs"] == full["costs"]
    assert site["buckets"] == [{k: v for k, v in b.items() if not k.startswith("dev:")} for b in full["buckets"]]


def test_cleanup_keeps_quarter_hours(db):
    old = time.time() - 900 * 86400
    db.executemany("INSERT INTO series VALUES(?,?,1,1,1)",
                   [("site:pv", old), ("site:import_q15", old), ("site:pv", time.time())])
    Recorder(db)._write([], [])
    assert sorted(db.rows("SELECT key, COUNT(*) FROM series GROUP BY key")) == [("site:import_q15", 1), ("site:pv", 1)]


async def test_economy_is_kept_and_refreshed(tmp_path, monkeypatch):
    raw = {"database": str(tmp_path / "ems.db"),
           "economy": {"investments": [{"date": "2025-01-01", "amount": 1000, "label": "PV"}]}}
    ems = EmsApp(Config.model_validate(raw), raw)
    ems.cfg.economy = Config.model_validate(raw).economy
    calls = []
    real = eco_cache.calculate
    monkeypatch.setattr(eco_cache, "calculate", lambda *a: calls.append(1) or real(*a))
    try:
        cache = ems.economy
        a, b = await asyncio.gather(cache.get(), cache.get())
        assert a["as_of"] == b["as_of"] and len(calls) == 1                  # gleichzeitig: nur eine Rechnung
        now = int(time.time())
        ems.db.execute("INSERT INTO energy VALUES('site:pv',?,500)", (now // 3600 * 3600,))
        assert (await cache.get())["as_of"] == a["as_of"] and len(calls) == 1   # laufender Tag: Ergebnis bleibt
        cache._hit = (cache._hit[0], cache._hit[1] - 300, cache._hit[2])
        assert (await cache.get())["as_of"] == a["as_of"]                    # sofort das vorhandene …
        await cache._task
        assert len(calls) == 2 and (await cache.get())["as_of"] > a["as_of"]  # … und danach das neue
        ems.db.execute("INSERT INTO energy VALUES('site:pv',?,500)", (now // 3600 * 3600 - 5 * 86400,))
        await cache.get()
        assert len(calls) == 3                                               # nachgetragene Energie: neu
        ems.cfg.economy.lifetime_years = 21
        await cache.get()
        assert len(calls) == 4                                               # Einstellung: neu
        cache._hit = (cache._hit[0], cache._hit[1] - 7200, cache._hit[2])
        await cache.get()
        assert len(calls) == 5                                               # zu alt: neu rechnen statt ausliefern
    finally:
        ems.db.close()
