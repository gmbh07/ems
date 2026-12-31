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


async def test_self_charging_storage_counts_as_load(monkeypatch):
    """Speicher a lädt an seiner Untergrenze mit 6 kW aus dem Netz, egal was das EMS vorgibt."""
    monkeypatch.setattr(controller, "SELF_CHARGE_S", 0)

    class Own(Lazy):
        own = 6000.0

        def does(self, i, by):
            return max(super().does(i, by), self.own) if i == "a" else super().does(i, by)

    monkeypatch.setitem(globals(), "Lazy", Own)
    told = []
    p = lazy(soc_ac=10, load=1000)
    p.ctl.on_self_charge = lambda d, w: told.append((d.id, w))
    await p.run(sun_s=0, sun_h=6000)                        # 6 kW PV: 1 kW fehlt, den liefert der andere Speicher
    assert p.h.values["battery_power"] == pytest.approx(-1000, abs=60) and abs(p.grid) < 100
    assert told == [("a", 6000.0)] and "a lädt von selbst mit 6,0 kW" in p.ctl.battery_note
    assert p.ctl.flex.pv_surplus_w == pytest.approx(5000, abs=60)
    p.h.values["battery_soc"] = 0                           # leer: nicht tiefer entladen
    await p.run(sun_s=0, sun_h=0)
    assert p.h.values["battery_power"] == 0 and p.grid == pytest.approx(7000, abs=60) and p.ctl.flex.pv_surplus_w == 0
    p.h.values["battery_soc"] = 60
    await p.run(sun_s=6000, sun_h=9000)                     # viel Sonne: wieder normal regeln, der Rest lädt den anderen
    assert not p.ctl._batt_self.get("a", {}).get("on") and p.h.values["battery_power"] > 1500
    p.own = 0.0
    await p.run(sun_s=0, sun_h=0)
    assert not p.ctl._batt_self and abs(p.grid) < 100 and p.ctl.battery_note is None and len(told) == 1


async def test_ordered_grid_charging_is_not_self_charging(monkeypatch):
    monkeypatch.setattr(controller, "SELF_CHARGE_S", 0)
    p = lazy(battery_control={"mode": "fixed", "fixed_power_w": 6000})
    await p.run(sun_s=0, sun_h=5000)
    assert p.grid > 300 and not p.ctl._batt_self


async def test_nearly_empty_storage_is_charged_first():
    p = lazy(share=70, soc_ac=11)
    p.ctl.devices[2].cfg.battery.min_soc = 10
    await p.run(sun_s=0, sun_h=4500)
    assert p.a.values["battery_power"] == pytest.approx(4000, abs=60) and p.h.values["battery_power"] == pytest.approx(0, abs=60)
    for soc, first in ((14.9, "a"), (15, "h"), (13, "h"), (12, "a"), (14, "a")):    # bis 5 % darüber, wieder ab der halben Höhe
        p.a.values["battery_soc"] = soc
        await p.run(sun_s=0, sun_h=4500)
        assert (p.a.values["battery_power"] > 3900) == (first == "a") and (p.h.values["battery_power"] > 3400) == (first == "h"), soc
    p.ctl.cfg.battery_control.low_first_pct = 0             # abgeschaltet
    await p.run(sun_s=0, sun_h=4500)
    assert p.h.values["battery_power"] == pytest.approx(3500, abs=20)


async def test_shown_surplus_is_pv_above_consumption():
    p = await lazy(soc_ac=20, site={"priority_soc": 90, "control_point_w": 0, "max_export_w": 9000}).run(sun_s=0, sun_h=4500)
    f = p.ctl.status()["flex"]
    assert f["battery_first"] and f["pv_surplus_w"] == pytest.approx(4000, abs=60) and f["surplus_w"] < -5000
    await p.run(sun_s=0, sun_h=0)                           # Nacht: 500 W aus dem Speicher
    f = p.ctl.status()["flex"]
    assert f["pv_surplus_w"] == 0 and f["surplus_w"] == pytest.approx(-13500, abs=60)      # 13 kW frei, die Entladung nur einmal gezählt


async def test_no_old_note_after_a_short_demand_peak(monkeypatch):
    monkeypatch.setattr(controller, "BATT_LAG_S", 0)
    p = await lazy(h=2000, a=0, load=8000).run(sun_s=0, sun_h=0)
    p.load = 300                                            # die alte Spitze darf nicht mehr als „nur 300 W statt …“ dastehen
    p.a.values["battery_soc"] = 0
    await p.run(sun_s=0, sun_h=0)
    assert p.h.values["battery_power"] == pytest.approx(-300, abs=60) and p.ctl.battery_note is None


def test_self_charge_event_is_limited():
    from types import SimpleNamespace as NS

    from ems.app import EmsApp
    got = []
    app = NS(_self_charge_at={}, alerts=NS(event=lambda *a: got.append(a)))
    d = NS(id="a", name="a", cfg=NS(battery=NS(min_soc=10)), v=lambda k: 10.0)
    EmsApp._battery_self_charge(app, d, 6000)
    EmsApp._battery_self_charge(app, d, 6000)
    assert len(got) == 1 and got[0][0] == "warning" and "6,0 kW bei 10 %" in got[0][2] and "z. B. auf 15 %" in got[0][2]
