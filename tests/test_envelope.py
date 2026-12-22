"""Hüllkurve: zeitabhängige Einspeisegrenze nach Tages- und Jahreszeit."""
from datetime import date, datetime

import pytest

from ems import envelope, nak
from ems.config import Config
from test_nak import _by_key, _plant, _pv

ENV = {"enabled": True, "seasons": {
    "summer": {"months": [4, 5, 6, 7, 8, 9], "a": "06:00", "b": "08:00", "c": "16:00", "d": "18:00", "day_pct": 0},
    "trans1": {"months": [3, 10], "a": "07:00", "b": "09:00", "c": "15:00", "d": "17:00", "day_pct": 33}}}


def _cfg(**kw):
    return Config.model_validate({"nak": {"contract_kva": 18}, "envelope": {**ENV, **kw}})


def test_curve_shape():
    c = _cfg()
    s = c.envelope.seasons["summer"]
    assert envelope.pct_at(s, 5 * 60) == 100
    assert envelope.pct_at(s, 7 * 60) == pytest.approx(50)            # halb zwischen a und b
    assert envelope.pct_at(s, 12 * 60) == 0
    assert envelope.pct_at(s, 17 * 60 + 30) == pytest.approx(75)
    assert envelope.pct_at(s, 18 * 60) == 100
    assert envelope.pct_at(c.envelope.seasons["winter"], 12 * 60) == 100   # Standard Winter: 100 %
    t1 = c.envelope.seasons["trans1"]
    assert envelope.pct_at(t1, 12 * 60) == 33 and envelope.pct_at(t1, 8 * 60) == pytest.approx(66.5)


def test_season_and_limit():
    c = _cfg()
    r = envelope.evaluate(c, datetime(2027, 7, 1, 12, 0))
    assert r["season"] == "summer" and r["pct"] == 0 and r["limit_w"] == 0
    r = envelope.evaluate(c, datetime(2027, 10, 5, 12, 0))
    assert r["season"] == "trans1" and r["limit_w"] == pytest.approx(18000 * 0.33, abs=1)
    r = envelope.evaluate(c, datetime(2027, 12, 5, 12, 0))
    assert r["season"] == "winter" and r["limit_w"] == 18000
    fixed = _cfg(season="summer")
    assert envelope.evaluate(fixed, datetime(2027, 12, 5, 12, 0))["season"] == "summer"
    # ohne Bezugsgröße: auf der sicheren Seite keine Einspeisung
    no_ref = Config.model_validate({"envelope": ENV})
    r = envelope.evaluate(no_ref, datetime(2027, 10, 5, 12, 0))
    assert r["limit_w"] == 0 and r["no_reference"]
    assert Config.model_validate({"envelope": {**ENV, "reference_w": 10000}}).envelope.seasons["winter"].day_pct == 100
    with pytest.raises(ValueError):
        Config.model_validate({"envelope": {"seasons": {"summer": {"a": "08:00", "b": "07:00", "c": "16:00", "d": "18:00"}}}})


async def test_controller_uses_envelope(monkeypatch):
    orig = envelope.evaluate
    when = {"t": datetime(2027, 7, 1, 12, 0)}
    monkeypatch.setattr(envelope, "evaluate", lambda cfg, now=None: orig(cfg, when["t"]))
    # Mittag im Sommer: 0 % → PV auf den Verbrauch begrenzt (15 kW Einspeisung bei 20 kW PV → 5 kW)
    ctl, inv = _plant(site={"max_export_w": None}, envelope=ENV, nak={"contract_kva": 18})
    await ctl.cycle()
    assert ctl.status()["envelope"]["pct"] == 0 and ctl.targets["envelope_w"] == 0
    assert _pv(inv)["watts"] == pytest.approx(5000)
    # Abend (17:30): 75 % von 18 kW = 13,5 kW
    when["t"] = datetime(2027, 7, 1, 17, 30)
    ctl, inv = _plant(site={"max_export_w": None}, envelope=ENV, nak={"contract_kva": 18})
    await ctl.cycle()
    assert _pv(inv)["watts"] == pytest.approx(20000 - 15000 + 13500)
    # feste Grenze bleibt zusätzlich wirksam (die strengere gilt)
    when["t"] = datetime(2027, 12, 1, 12, 0)
    ctl, inv = _plant(site={"max_export_w": 10000}, envelope=ENV, nak={"contract_kva": 18})
    await ctl.cycle()
    assert ctl.site_export_limit() == 10000


async def test_nak_check_envelope():
    ctl, _ = _plant(site={"max_export_w": None}, envelope=ENV,
                    nak={"enabled": True, "max_capacity_kva": 30, "contract_kva": 18})
    await ctl.cycle()
    r = _by_key(nak.check(ctl.cfg, ctl, today=date(2027, 7, 1)))
    assert r["envelope"]["state"] == "warn" and "Batteriespeicher" in r["envelope"]["text"]
    assert r["export"]["state"] != "err"           # Hüllkurve zählt als Einspeisebegrenzung
