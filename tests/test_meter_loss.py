"""Ausfall des Netzzählers (Wartezeit, halten, Ersatzwert) und Stromausfall mit Inselbetrieb."""
import pytest

from test_multi_inverter import Plant


def plant(pv=None, batt=None, export=6000, **kw):
    return Plant(soc_dc=50, soc_ac=50, site={"control_point_w": 0, "max_export_w": export},
                 pv_control={"mode": "export_limit", **(pv or {})},
                 battery_control={"mode": "self_consumption", **(batt or {})}, **kw)


def later(p, s):
    p.ctl.meter_loss["since"] -= s


async def lose(p):
    p.meter_ok = False
    return await p.run(5)


async def test_defaults_are_safe_at_once():
    p = await lose(await plant(load=3000).run(sun_s=0, sun_h=0))
    assert p.ctl.targets["battery_total_w"] == 0 and p.ctl.targets["pv_limit_total_w"] == 6000
    assert p.ctl.status()["meter_loss"]["pv"] == "sichere Grenze"


async def test_wait_then_replacement_value():
    p = await plant(pv={"meter_loss_wait_s": 60}, batt={"meter_loss_wait_s": 30, "meter_loss_power_w": 1000}, load=3000).run(
        sun_s=0, sun_h=0)
    pv, batt = p.ctl._hold_pv, p.ctl.targets["battery_total_w"]
    assert batt == pytest.approx(-3000, abs=60) and pv > 6000
    await lose(p)
    assert p.ctl.targets["battery_total_w"] == pytest.approx(batt)
    assert p.ctl.targets["pv_limit_total_w"] == pytest.approx(pv, abs=1)
    later(p, 40)
    await p.run(3)
    assert p.ctl.targets["battery_total_w"] == 1000 and p.ctl.targets["pv_limit_total_w"] == pytest.approx(pv, abs=1)
    later(p, 40)
    await p.run(3)
    assert p.ctl.targets["pv_limit_total_w"] == 6000
    p.meter_ok = True
    await p.run(sun_s=0, sun_h=0)
    assert p.ctl.meter_loss is None and abs(p.grid) < 100


async def test_hold_keeps_value_but_not_after_restart():
    p = await plant(batt={"meter_loss_action": "hold"}, pv={"meter_loss_action": "hold"}, load=3000).run(sun_s=0, sun_h=0)
    await lose(p)
    later(p, 5000)
    await p.run(5)
    assert p.ctl.targets["battery_total_w"] == pytest.approx(-3000, abs=60) and p.ctl.targets["pv_limit_total_w"] > 6000
    fresh = await lose(plant(batt={"meter_loss_action": "hold"}, pv={"meter_loss_action": "hold"}))
    assert fresh.ctl.targets["battery_total_w"] == 0 and fresh.ctl.targets["pv_limit_total_w"] == 6000


async def test_operator_limit_does_not_wait():
    p = await plant(batt={"meter_loss_action": "hold"}, pv={"meter_loss_action": "hold"}, load=3000).run(sun_s=0, sun_h=0)
    p.e.raw["kontakt"] = 1.0
    await lose(p)
    assert p.ctl.targets["pv_limit_total_w"] == 0 and p.ctl.targets["battery_total_w"] == 0


async def test_held_discharge_lowers_safe_pv_limit():
    p = await lose(await plant(batt={"meter_loss_power_w": -2000}).run())
    ac = p.ctl.devices[2].batt_sp.value                      # nur der AC-gekoppelte Speicher zählt
    assert ac < 0 and p.ctl.targets["pv_limit_total_w"] == pytest.approx(6000 + ac, abs=1)


@pytest.mark.parametrize("meter", [True, False])
@pytest.mark.parametrize("sign", ["frequency", "island"])
async def test_island_releases_inverter(meter, sign):
    p = await plant(export=0, load=1500).run()
    events = []
    p.ctl.on_island = events.append
    assert p.ctl.targets["pv_limit_total_w"] is not None
    orig = p.step

    def step(a, b):                                          # Netz weg: Zähler meldet 0 W oder gar nichts
        orig(a, b)
        p.m.values["power"] = 0.0 if meter else None
    p.step = step
    if sign == "frequency":
        p.h.values["frequency"] = 53.0
    else:
        p.h.raw["island"] = 1
    p.e.raw["kontakt"] = 1.0                                 # auch eine Einspeisegrenze 0 % sperrt die Insel nicht
    await p.run(10)
    by = {d.id: d for d in p.ctl.devices}
    assert by["h"].pv_sp.value is None and by["h"].batt_sp.value is None
    assert by["s"].pv_sp.value == 0 and p.ctl.targets["battery_total_w"] == 0       # nicht in der Insel: sicher
    assert p.ctl.status()["island"] == ["h"] and events == [["h"]] and p.ctl.flex.surplus_w is None
    p.h.values["frequency"], p.h.raw["island"], p.step = 50.0, 0, orig
    p.e.raw["kontakt"] = 0.0
    await p.run()
    assert events == [["h"], None] and by["h"].batt_sp.value is not None and p.grid > -150


async def test_island_flag_with_live_grid_keeps_limit_for_others():
    p = await plant(export=0, load=5000).run(sun_s=0, sun_h=0)
    p.h.raw["island"] = 1
    p.ctl.cfg.battery_control.mode = "off"
    await p.run(5, sun_s=0, sun_h=0)
    assert p.ctl.island is False and p.ctl.status()["island"] is None


async def test_generation_limit_still_applies_in_island():
    p = plant(export=0, grid_operator={"enabled": True, "target": "generation", "rated_w": 16000, "debounce_s": 0,
              "inputs": [{"source": "dev:e:kontakt"}], "stages": [{"label": "30 %", "when": ["on"], "power_pct": 30}]})
    p.e.raw["kontakt"] = 1.0
    p.h.raw["island"] = 1
    p.meter_ok = False
    await p.run(5)
    assert next(d for d in p.ctl.devices if d.id == "h").pv_sp.value is not None
    assert p.ctl.targets["pv_limit_total_w"] <= 4800


def _loads(p, wb="now", heater="on"):
    from ems.config import DeviceConfig
    from ems.device import Device
    from test_multi_inverter import Drv
    mk = lambda i, kind, cap, **k: Device(DeviceConfig(id=i, name=i, kind=kind, driver="x", host="x", **k),     # noqa: E731
                                          Drv({cap}, {"power": 0.0, "status": 1}))
    devs = [mk("wb", "wallbox", "charge", loadpoint={"mode": wb}), mk("hs", "heater", "power", heater={"mode": heater, "max_power_w": 3000}),
            mk("sw", "switch", "switch", switch={"mode": "on", "power_w": 100})]
    p.ctl.devices += devs
    return [lambda d=d, c=c: d.setpoint(c).params for d, c in zip(devs, ("charge", "power", "switch"))]


async def test_island_switches_off_wallbox_and_heater():
    p = plant()
    wb, hs, sw = _loads(p)
    await p.run(5)
    assert wb()["enabled"] and hs()["watts"] == 3000 and sw()["on"]
    p.h.raw["island"], p.meter_ok = 1, False
    await p.run(3)
    assert not wb()["enabled"] and hs()["watts"] == 0 and sw()["on"]
    assert p.ctl.status()["island_shed"] and "Inselbetrieb" in p.ctl.devices[-3].flex["note"]
    # Wechselrichter kurz nicht erreichbar: Insel gilt weiter
    h = next(d for d in p.ctl.devices if d.id == "h")
    read = p.h.read

    async def fail():
        raise OSError("weg")
    p.h.read = fail
    await p.run(5)
    assert not h.state.online and p.ctl.island and not wb()["enabled"]
    p.h.read, p.h.raw["island"], p.meter_ok = read, 0, True
    h._next_poll = h._next_setup = 0
    await p.run(5)
    assert not p.ctl.island and wb()["enabled"] and hs()["watts"] == 3000


async def test_island_shedding_can_be_switched_off():
    p = plant()
    p.ctl.cfg.site.island_shed_loads = False
    wb, hs, _ = _loads(p)
    p.h.raw["island"], p.meter_ok = 1, False
    await p.run(3)
    assert p.ctl.island and wb()["enabled"] and hs()["watts"] == 3000


async def test_island_message_names_only_the_supplier():
    p = await plant(load=1500).run()
    events = []
    p.ctl.on_island = events.append
    p.meter_ok = False
    p.a.values["frequency"] = 53.0                           # misst die Notstromfrequenz nur mit (0 W)
    orig, on = p.step, {"h": False}

    def step(a, b):
        orig(a, b)
        p.a.values["ac_power"] = p.a.values["battery_power"] = 0.0
        p.h.values["ac_power"] = 1500.0 if on["h"] else 0.0
    p.step = step
    await p.run(3)
    assert p.ctl.island and events == [] and p.ctl.status()["island"] == []
    p.h.values["frequency"], on["h"] = 53.0, True
    await p.run(3)
    assert events == [["h"]] and p.ctl.status()["island"] == ["h"]
    on["h"] = False                                          # kurz ohne Last: keine zweite Meldung
    await p.run(3)
    assert events == [["h"]]
    p.a.values["frequency"] = p.h.values["frequency"] = 50.0
    p.meter_ok, p.step = True, orig
    await p.run(3)
    assert events == [["h"], None]


async def test_island_without_known_supplier_is_reported_later():
    p = await plant().run(3)
    events = []
    p.ctl.on_island = events.append
    p.a.raw["island"], p.meter_ok = 1, False
    orig = p.step

    def step(a, b):
        orig(a, b)
        p.a.values["ac_power"] = 0.0
    p.step = step
    await p.run(2)
    assert events == []
    p.ctl._island_since -= 60
    await p.run(2)
    assert events == [[]]
