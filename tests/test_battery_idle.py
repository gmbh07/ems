"""Hinweis: Speicher freigegeben, die Speicher-Regelung steht aber auf „Aus“."""
from test_meter_loss import plant


def hybrid(p):
    return next(d for d in p.ctl.devices if d.driver is p.h)


async def test_hint_only_for_released_storage_with_control_off():
    p = await plant(batt={"mode": "off"}, load=3000).run(5, sun_s=0, sun_h=0)
    h = hybrid(p)
    names = p.ctl.status()["battery_idle"]
    assert h.name in names and all(isinstance(n, str) for n in names)
    h.cfg.control.battery = False                         # soll sich selbst regeln
    assert h.name not in p.ctl.battery_idle()
    h.cfg.control.battery, h.cfg.control.active = True, False   # gar nicht freigegeben
    assert h.name not in p.ctl.battery_idle()
    h.cfg.control.active, h.cfg.function = True, "monitor"
    assert h.name not in p.ctl.battery_idle()
    h.cfg.function = "flow"
    assert h.name in p.ctl.battery_idle()
    for mode in ("self_consumption", "fixed", "external"):
        p.ctl.cfg.battery_control.mode = mode
        assert p.ctl.status()["battery_idle"] == []


async def test_no_hint_in_island():
    p = await plant(batt={"mode": "off"}, load=3000).run(5, sun_s=0, sun_h=0)
    p.h.raw["island"] = 1
    await p.run(5, sun_s=0, sun_h=0)
    assert hybrid(p).name not in p.ctl.battery_idle()
