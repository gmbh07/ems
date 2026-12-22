"""Aufzeichnung: 5-Minuten-Mittel müssen dem echten Mittelwert entsprechen."""
from types import SimpleNamespace as N

import pytest

from ems import recorder as rec_mod
from ems.db import Database
from ems.recorder import Recorder, history

T0 = 1_800_000_000 // 300 * 300


@pytest.fixture
def clock(monkeypatch):
    c = N(now=float(T0))
    monkeypatch.setattr(rec_mod, "time", N(time=lambda: c.now, monotonic=lambda: c.now))
    return c


def feed(rec, clock, start, end, watts, step=5):
    for s in range(start, end, step):
        clock.now = T0 + s
        rec.hook(N(site={"devices_online": 1, "grid_power": watts(s)}, devices=[]), step)


def rows(db):
    db._pool.submit(lambda: None).result()
    return {r["ts"] - T0: r for r in db.query("SELECT * FROM series WHERE key='site:grid'")}


@pytest.mark.parametrize("watts", [lambda s: 5000 if s >= 240 else 0, lambda s: 5000 if s < 60 else 0, lambda s: 10 * s])
def test_average_is_exact_despite_flushes(clock, watts):
    db = Database(":memory:")
    rec = Recorder(db)
    for m in range(5):
        feed(rec, clock, m * 60, m * 60 + 60, watts)
        rec.flush()                                  # z. B. geöffnete Energie-Seite
        assert 0 not in rows(db)                     # laufendes Intervall steht nur im Arbeitsspeicher
    exact = [watts(s) for s in range(0, 300, 5)]
    assert rec.current(["site:grid"])["site:grid"][1] == pytest.approx(sum(exact) / 60)
    feed(rec, clock, 300, 310, watts)
    r = rows(db)[0]
    assert r["avg"] == pytest.approx(sum(exact) / 60) and (r["min"], r["max"]) == (min(exact), max(exact))
    assert rec.totals()["site:grid_import"] == pytest.approx(sum(watts(s) for s in range(0, 310, 5)) * 5 / 3600)


def test_restart_within_interval_is_weighted_by_time(clock):
    db = Database(":memory:")
    a = Recorder(db)
    feed(a, clock, 0, 240, lambda s: 1000)
    clock.now = T0 + 240
    a.flush(series=True)                             # Beenden
    b = Recorder(db)
    feed(b, clock, 240, 305, lambda s: 6000)
    assert rows(db)[0]["avg"] == pytest.approx(2000)   # 4 min 1 kW, 1 min 6 kW
    assert list(history(db, ["site:grid"], T0, T0 + 300)["series"]["site:grid"]["avg"]) == [pytest.approx(2000)]
