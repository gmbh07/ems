"""Laden mit Notstromspeicher zuerst; Speicher, die ihre Vorgabe nicht erreichen, geben den Rest weiter."""
import pytest

from ems.control import controller
from test_multi_inverter import Plant


class Lazy(Plant):
    """Wie Plant, aber die Speicher leisten höchstens max_h / max_a, egal was vorgegeben ist."""
    max_h = max_a = 1e9

    def does(self, i, by):
        top = {"h": self.max_h, "a": self.max_a}[i]
        self.asked[i] = super().does(i, by)
        return max(-top, min(top, self.asked[i]))


def lazy(h=1e9, a=1e9, share=100, **kw):
    p = Lazy(**{"soc_dc": 60, "soc_ac": 20, "pv_control": {"mode": "off"}, "grid_operator": {"enabled": False}, **kw})
    p.ctl.cfg.battery_control.backup_charge_pct = share
    p.asked, p.max_h, p.max_a = {}, h, a
    next(d for d in p.ctl.devices if d.id == "h").cfg.battery.backup = True
    return p


async def test_backup_storage_charges_first_rest_goes_to_the_other():
    p = await lazy().run(sun_s=0, sun_h=4500)               # 4 kW Überschuss passen in den Notstromspeicher (5 kW)
    assert p.h.values["battery_power"] == pytest.approx(4000, abs=60) and p.a.values["battery_power"] == pytest.approx(0, abs=60)
    await p.run(sun_s=4000, sun_h=4500)                     # 8 kW: 5 kW und der Rest
    assert p.h.values["battery_power"] == pytest.approx(4500, abs=600) and p.a.values["battery_power"] > 2500 and abs(p.grid) < 100


async def test_charge_share_above_reserve():
    p = await lazy(share=70).run(sun_s=0, sun_h=4500)       # 70 % von 5 kW, der Rest in den anderen
    assert p.h.values["battery_power"] == pytest.approx(3500, abs=20) and p.a.values["battery_power"] == pytest.approx(500, abs=60)
    p.h.values["battery_soc"] = 92                          # ab 90 % dynamisch: der leere bekommt fast alles
    await p.run(sun_s=0, sun_h=4500)
    assert p.a.values["battery_power"] > 3500 and abs(p.grid) < 100


async def test_rest_is_passed_on_when_first_storage_takes_less_than_rated(monkeypatch):
    p = await lazy(h=2000).run(sun_s=0, sun_h=4500)
    assert p.grid < -1000 and p.a.values["battery_power"] < 600         # ohne Erkennung ginge der Rest ins Netz
    monkeypatch.setattr(controller, "BATT_LAG_S", 0)
    await p.run(sun_s=0, sun_h=4500)
    assert abs(p.grid) < 100 and p.h.values["battery_power"] == 2000 and p.a.values["battery_power"] == pytest.approx(2000, abs=100)
    assert p.ctl.battery_note is None                       # nur etwas weniger: keine Meldung
    p.max_h = 1e9                                           # nimmt wieder mehr: die Grenze wächst mit
    await p.run(60, sun_s=0, sun_h=4500)
    assert p.h.values["battery_power"] > 3800 and abs(p.grid) < 100


async def test_storage_without_reaction_is_reported_and_retried(monkeypatch):
    monkeypatch.setattr(controller, "BATT_LAG_S", 0)
    p = await lazy(h=0).run(sun_s=0, sun_h=4500)
    assert abs(p.grid) < 100 and p.a.values["battery_power"] == pytest.approx(4000, abs=100)
    assert "h lädt nur mit 0 W statt" in p.ctl.battery_note and "anderen Speicher" in p.ctl.battery_note
    p.max_h = 100                                           # Versuch erst nach der Wartezeit
    await p.run(5, sun_s=0, sun_h=4500)
    assert p.asked["h"] <= 260
    p.ctl._batt_lag["h"]["at"] -= controller.BATT_RETRY_S
    p.max_h = 1e9
    await p.run(sun_s=0, sun_h=4500)
    assert p.h.values["battery_power"] > 3800 and p.ctl.battery_note is None


async def test_discharge_rest_is_taken_by_the_other(monkeypatch):
    monkeypatch.setattr(controller, "BATT_LAG_S", 0)
    p = await lazy(a=500, soc_ac=80, load=4000).run(sun_s=0, sun_h=0)
    assert abs(p.grid) < 100 and p.a.values["battery_power"] == -500 and p.h.values["battery_power"] == pytest.approx(-3500, abs=100)


async def test_slow_storages_settle(monkeypatch):
    """Träge Speicher werden zeitweise als zu schwach erkannt; die Regelung muss sich trotzdem einpendeln."""
    monkeypatch.setattr(controller, "BATT_LAG_S", 0)

    class Slow(Lazy):
        def does(self, i, by):
            old = {"h": self.h, "a": self.a}[i].values["battery_power"]
            return old + 0.15 * (super().does(i, by) - old)

    monkeypatch.setitem(globals(), "Lazy", Slow)
    p = await lazy(h=2000).run(150, sun_s=0, sun_h=4500)
    for _ in range(20):
        await p.run(1, sun_s=0, sun_h=4500)
        assert abs(p.grid) < 150
