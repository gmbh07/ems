"""Speicherregler mit Totzeit und verschieden alten Messwerten: nicht pendeln, trotzdem schnell ausregeln."""
from collections import deque

import pytest

from ems.control import controller
from test_multi_inverter import Plant


class Late(Plant):
    """Speicher a führt Vorgaben erst nach `dead` Zyklen aus; Zähler- und Speicherwert sind `old_m` bzw. `old_a` Zyklen alt."""

    def __init__(self, dead=1, old_m=0, old_a=0, gain=0.9, eff=1.0, **kw):
        super().__init__(**{"soc_dc": 100, "soc_ac": 50, "ac_power": 12000, "load": 1500,
                            "pv_control": {"mode": "off"}, "grid_operator": {"enabled": False}, **kw})
        self.ctl.cfg.battery_control.gain = gain
        self.h.capabilities.discard("battery_power")          # nur Speicher a wird geregelt
        self.eff, self.trace = eff, []
        self.q, self.qm, self.qa = (deque([0.0] * (n + 1), maxlen=n + 1) for n in (dead, old_m, old_a))

    def step(self, sun_s, sun_h):
        by = {d.id: d for d in self.ctl.devices}
        self.q.append((by["a"].batt_sp.value or 0.0) * self.eff)
        power = self.q[0]
        self.s.values["ac_power"] = sun_s
        self.h.values.update(pv_power=sun_h, ac_power=sun_h)
        self.grid = self.load - sun_s - sun_h + power
        self.qm.append(self.grid)
        self.qa.append(power)
        self.m.values["power"] = self.qm[0]
        self.a.values.update(battery_power=self.qa[0], ac_power=-self.qa[0])
        self.trace.append(self.grid)


@pytest.mark.parametrize("gain", [0.5, 0.7, 0.9, 1.0])
@pytest.mark.parametrize("dead,old_m,old_a", [(0, 0, 0), (1, 0, 0), (2, 0, 0), (1, 1, 0), (2, 1, 0), (1, 0, 1), (2, 0, 1), (2, 1, 1)])
async def test_delayed_storage_does_not_oscillate(dead, old_m, old_a, gain):
    p = Late(dead, old_m, old_a, gain)
    await p.run(60, sun_s=5000, sun_h=6000)
    last = p.trace[-20:]
    assert max(last) - min(last) < 50 and abs(p.grid) < 60, last
    p.load, p.trace = 4500, []                          # Kochfeld: höchstens einmal überschwingen, dann ruhig
    await p.run(25, sun_s=5000, sun_h=6000)
    assert min(p.trace) > -1500 and max(map(abs, p.trace[dead + old_m + 12:])) < 300, p.trace
    if old_m == old_a:                                  # gleich alte Messwerte: gar kein Überschwingen
        assert min(p.trace) > -60 and p.trace[dead + old_m + 4] < 500, p.trace


async def test_big_step_uses_full_gain():
    p = Late(0, gain=0.9)
    await p.run(40, sun_s=0, sun_h=3000)
    p.load, p.trace = 6500, []                          # aus der Ruhe: im ersten Zyklus 90 % der Änderung
    await p.run(2, sun_s=0, sun_h=3000)
    assert p.trace[0] == pytest.approx(5000, abs=60) and p.trace[1] == pytest.approx(500, abs=60)


async def test_import_limit_with_old_storage_value_does_not_oscillate():
    p = Late(1, 0, 1, load=9000, site={"max_import_w": 4000, "peak_quarter": False, "control_point_w": 0, "max_export_w": 9000},
             battery_control={"mode": "fixed", "fixed_power_w": 5000})
    await p.run(50, sun_s=0, sun_h=0)
    assert max(p.trace[-20:]) - min(p.trace[-20:]) < 50 and p.grid == pytest.approx(4000, abs=60)


@pytest.mark.parametrize("eff", [0.95, 0.85])
async def test_storage_with_loss_is_not_throttled(monkeypatch, eff):
    """Misst der Speicher immer etwas weniger als vorgegeben, ist das keine Leistungsgrenze."""
    monkeypatch.setattr(controller, "BATT_LAG_S", 0)
    p = await Late(0, eff=eff).run(120, sun_s=3000, sun_h=6000)
    assert abs(p.grid) < 60 and p.a.values["battery_power"] == pytest.approx(7500, abs=60)
    p.load = 7500                                       # weniger Überschuss: der Ausgleich geht mit zurück
    await p.run(12, sun_s=3000, sun_h=6000)
    assert abs(p.grid) < 100


async def test_storage_follows_pv_that_is_released_again():
    """Nulleinspeisung: Fährt die PV-Regelung hoch, damit der Speicher laden kann, geht das nicht ins Netz."""
    p = Plant(soc_dc=100, soc_ac=50, load=1000, site={"max_export_w": 0, "control_point_w": 0}, grid_operator={"enabled": False},
              pv_control={"mode": "export_limit", "ramp_up_w": 300})
    seen = []
    for _ in range(60):
        await p.run(1, sun_s=6000, sun_h=0)
        seen.append(p.grid)
    assert p.a.values["battery_power"] > 4800 and min(seen[5:]) > -300 and abs(p.grid) < 20, seen
