"""Wallbox-, Heizstab- und Schalter-Logik sowie Lastmanagement (ohne Hardware)."""
from ems.config import DeviceConfig, SiteConfig
from ems.control.flex import FlexController
from ems.device import Device
from ems.drivers.base import Driver


class FakeDriver(Driver):
    def __init__(self, kind, caps, phase_switch=False):
        super().__init__({})
        self.kind = kind
        self.capabilities = set(caps)
        self.supports_phase_switch = phase_switch

    async def read(self):
        return {}


def dev(id_, kind, values, **cfg):
    caps = {"wallbox": ["charge"], "heater": ["power"], "switch": ["switch"], "meter": [],
            "heatpump": ["sg_ready"]}[kind]
    d = Device(DeviceConfig(id=id_, driver="x", host="h", kind=kind, **cfg),
               FakeDriver(kind, caps, phase_switch=cfg.get("loadpoint", {}).get("phase_switching", False)))
    d.state.online = True
    d.state.values = values
    return d


SITE = SiteConfig(control_point_w=0)   # Regelpunkt in Einzeltests separat


def plan_of(res, dev_id):
    return next(p for p in res.plans if p.device.id == dev_id)


def test_wallbox_pv_starts_after_delay_and_stops():
    wb = dev("wb", "wallbox", {"status": 1, "power": 0}, loadpoint={"mode": "pv", "enable_delay_s": 60,
                                                                     "disable_delay_s": 120})
    fc = FlexController()
    site = {"grid_power": -6000, "battery_power": 0, "battery_soc": 50}
    assert plan_of(fc.compute([wb], site, SITE, now=0), "wb").params["enabled"] is False
    assert plan_of(fc.compute([wb], site, SITE, now=30), "wb").params["enabled"] is False
    p = plan_of(fc.compute([wb], site, SITE, now=61), "wb")
    assert p.params["enabled"] is True and p.params["amps"] == 8      # 6000 W / 690 V = 8,7 A
    # Überschuss bricht ein -> erst nach disable_delay aus
    wb.state.values = {"status": 2, "power": 5520}
    site = {"grid_power": 4000, "battery_power": 0, "battery_soc": 50}
    assert plan_of(fc.compute([wb], site, SITE, now=100), "wb").params["enabled"] is True
    assert plan_of(fc.compute([wb], site, SITE, now=221), "wb").params["enabled"] is False


def test_wallbox_modes_now_minpv_and_no_car():
    fc = FlexController()
    site = {"grid_power": 500, "battery_power": 0, "battery_soc": 50}
    now = dev("a", "wallbox", {"status": 1}, loadpoint={"mode": "now", "max_current": 16})
    minpv = dev("b", "wallbox", {"status": 1}, loadpoint={"mode": "minpv", "min_current": 6})
    nocar = dev("c", "wallbox", {"status": 0}, loadpoint={"mode": "now"})
    res = fc.compute([now, minpv, nocar], site, SITE, now=0)
    assert plan_of(res, "a").params == {"enabled": True, "amps": 16, "phases": 0}
    assert plan_of(res, "b").params["amps"] == 6 and plan_of(res, "b").params["enabled"]
    assert plan_of(res, "c").params["enabled"] is False
    assert res.block_battery_discharge     # buffer_soc 100: Hausspeicher nicht ins Auto entladen


def test_phase_switching_to_one_phase_with_small_surplus():
    wb = dev("wb", "wallbox", {"status": 1, "power": 0},
             loadpoint={"mode": "pv", "phase_switching": True, "enable_delay_s": 0})
    fc = FlexController()
    site = {"grid_power": -2000, "battery_power": 0, "battery_soc": 50}   # 2 kW < 3 x 6 A, aber > 1 x 6 A
    p = None
    for t in (0, 1, 2):
        p = plan_of(fc.compute([wb], site, SITE, now=t), "wb")
    assert p.params["phases"] == 1 and p.params["enabled"]
    assert 8 <= p.params["amps"] <= 9


def test_priority_and_battery_priority_soc():
    wb = dev("wb", "wallbox", {"status": 1, "power": 0}, loadpoint={"mode": "pv", "priority": 5, "enable_delay_s": 0})
    heat = dev("h", "heater", {"power": 0, "temperature": 50}, heater={"mode": "pv", "max_power_w": 3000, "priority": 3})
    fc = FlexController()
    # 2 kW Einspeisung + Speicher lädt 3 kW: ab priority_soc darf die Ladeleistung umgeleitet werden
    site = {"grid_power": -2000, "battery_power": 3000, "battery_soc": 60}
    res = fc.compute([wb, heat], site, SiteConfig(priority_soc=50, control_point_w=0), now=0)
    assert res.surplus_w == 5000
    assert plan_of(res, "wb").params["enabled"]
    # unter priority_soc bekommt der Speicher Vorrang: nur die Einspeisung ist Überschuss
    res = FlexController().compute([wb, heat], {**site, "battery_soc": 40}, SiteConfig(priority_soc=50, control_point_w=0), now=0)
    assert res.surplus_w == 2000
    assert plan_of(res, "h").params["watts"] == 2000


def test_heater_temperature_limit_and_stages():
    heat = dev("h", "heater", {"power": 0, "temperature": 80}, heater={"mode": "on", "max_temp_c": 75})
    fc = FlexController()
    assert plan_of(fc.compute([heat], {"grid_power": 0}, SITE, now=0), "h").params["watts"] == 0
    heat.state.values = {"power": 0, "temperature": 74}       # Hysterese 2 K
    assert plan_of(fc.compute([heat], {"grid_power": 0}, SITE, now=1), "h").params["watts"] == 0
    heat.state.values = {"power": 0, "temperature": 70}
    assert plan_of(fc.compute([heat], {"grid_power": 0}, SITE, now=2), "h").params["watts"] == 3000

    relay = dev("r", "heater", {"power": 0}, heater={"mode": "pv", "stages_w": [1000, 1000, 1000],
                                                     "enable_delay_s": 0, "disable_delay_s": 0})
    fc = FlexController()
    p = plan_of(fc.compute([relay], {"grid_power": -2500}, SITE, now=0), "r")
    assert p.params == {"watts": 2000, "stage": 2}


def test_load_management_sheds_lowest_priority_first():
    meter = dev("m", "meter", {"power": 20000, "current_l1": 30, "current_l2": 28, "current_l3": 28},
                meter={"role": "sub", "limit_a": 32})
    wb = dev("wb", "wallbox", {"status": 2, "power": 11040}, parent_meter="m",
             loadpoint={"mode": "now", "priority": 5})
    heat = dev("h", "heater", {"power": 0}, parent_meter="m", heater={"mode": "on", "max_power_w": 3000, "priority": 3})
    sw = dev("s", "switch", {"enabled": 1}, parent_meter="m", switch={"mode": "on", "power_w": 2000, "priority": 1})
    fc = FlexController()
    res = fc.compute([meter, wb, heat, sw], {"grid_power": 15000}, SITE, now=0)
    # Heizstab würde L1 um 13 A erhöhen -> zuerst der Schalter (Prio 1) aus, dann der Heizstab gedrosselt
    assert plan_of(res, "s").params == {"on": False}
    assert plan_of(res, "h").planned_w < 3000
    assert plan_of(res, "wb").params["amps"] == 16
    assert res.limits["m"]["limiting"] is True
    # abgeschalteter Schalter bleibt für min_off_s gesperrt
    res = fc.compute([meter, wb, heat, sw], {"grid_power": 0}, SITE, now=10)
    assert plan_of(res, "s").params == {"on": False}


def test_grid_limit_throttles_wallbox_to_minimum():
    grid = dev("g", "meter", {"power": 20000}, meter={"role": "grid", "limit_w": 22000})
    wb = dev("wb", "wallbox", {"status": 2, "power": 4140, "current_l1": 6, "current_l2": 6, "current_l3": 6},
             loadpoint={"mode": "now", "max_current": 16})
    fc = FlexController()
    p = plan_of(fc.compute([grid, wb], {"grid_power": 20000}, SITE, now=0), "wb")
    # 2 kW Reserve bis zur Grenze -> 4140 + 2000 W = 8,9 A
    assert p.params["enabled"] and p.params["amps"] == 8


def test_heater_export_offset_and_fine_regulation():
    # 2500 W Überschuss, 1000 W sollen ins Netz -> Heizstab bekommt 1500 W
    heat = dev("h", "heater", {"power": 0}, heater={"mode": "pv", "max_power_w": 3000, "export_offset_w": 1000})
    fc = FlexController()
    p = plan_of(fc.compute([heat], {"grid_power": -2500}, SITE, now=0), "h")
    assert p.params["watts"] == 1500 and "Offset" in p.note
    # Heizstab läuft mit 1500 W, Netz bei -1000 W -> bleibt stabil bei 1500 W (kein Aufschaukeln)
    heat.state.values = {"power": 1500}
    assert plan_of(fc.compute([heat], {"grid_power": -1000}, SITE, now=1), "h").params["watts"] == 1500

    # globaler Offset in den Standort-Einstellungen
    site = SITE.model_copy(update={"surplus_offset_w": 800})
    heat2 = dev("h2", "heater", {"power": 0}, heater={"mode": "pv", "max_power_w": 3000})
    assert plan_of(FlexController().compute([heat2], {"grid_power": -2000}, site, now=0), "h2").params["watts"] == 1200

    # Schrittweite und Regelgeschwindigkeit
    fine = dev("f", "heater", {"power": 1000}, heater={"mode": "pv", "max_power_w": 3000, "step_w": 10, "gain": 0.5})
    # Überschuss = 1000 + 1234 = 2234 W -> halber Weg: 1617 W -> auf 10 W gerundet 1620 W
    assert plan_of(FlexController().compute([fine], {"grid_power": -1234}, SITE, now=0), "f").params["watts"] == 1620


def test_battery_first_then_offset_and_consumers():
    cfg = SiteConfig(priority_soc=80, surplus_offset_w=1000, control_point_w=20)
    wb = dev("wb", "wallbox", {"status": 1, "power": 0}, loadpoint={"mode": "pv", "priority": 5, "enable_delay_s": 0})
    heat = dev("h", "heater", {"power": 0}, heater={"mode": "pv", "max_power_w": 3000, "priority": 3})
    fc = FlexController()
    # Phase 1 (SOC 50 < 80): Speicher lädt 2 kW und könnte noch 3 kW mehr -> Verbraucher bekommen nichts
    site = {"grid_power": -500, "battery_power": 2000, "battery_soc": 50}
    res = fc.compute([wb, heat], site, cfg, now=0, battery_headroom_w=3000)
    assert res.battery_first and res.surplus_w < 0
    assert plan_of(res, "h").params["watts"] == 0 and not plan_of(res, "wb").params["enabled"]
    # Speicher am Ladelimit (kein Spielraum): Einspeisung über dem Regelpunkt darf zum Heizstab
    res = fc.compute([wb, heat], {**site, "grid_power": -1020}, cfg, now=1, battery_headroom_w=0)
    assert res.surplus_w == 1000 and plan_of(res, "h").params["watts"] == 1000
    # Phase 2 (SOC 80): Ladeleistung + Einspeisung - Regelpunkt - Offset; Wallbox (Prio 5) zuerst
    site2 = {"grid_power": -3000, "battery_power": 5000, "battery_soc": 80}
    res = fc.compute([wb, heat], site2, cfg, now=2, battery_headroom_w=0)
    assert not res.battery_first and res.surplus_w == 8000 - 20 - 1000
    assert plan_of(res, "wb").params["enabled"] and plan_of(res, "wb").planned_w > 0
    # Hysterese: bei 79 % bleibt Phase 2, unter 78 % zurück in Phase 1
    assert not fc.compute([wb, heat], {**site2, "battery_soc": 79}, cfg, now=3).battery_first
    assert fc.compute([wb, heat], {**site2, "battery_soc": 77.5}, cfg, now=4).battery_first


def test_heatpump_sg_ready_states_and_dwell_time():
    hp = dev("hp", "heatpump", {"power": 0, "sg_state": 2},
             heatpump={"mode": "pv", "recommend_w": 1500, "force_w": 3000, "power_w": 2000, "min_state_s": 600})
    fc = FlexController()
    site = {"grid_power": -500, "battery_power": 0, "battery_soc": 90}
    assert plan_of(fc.compute([hp], site, SITE, now=0), "hp").params["state"] == 2
    # 3,5 kW Überschuss -> Anlaufbefehl erst nach der Mindestdauer im Normalbetrieb
    site = {"grid_power": -3500, "battery_power": 0, "battery_soc": 90}
    assert plan_of(fc.compute([hp], site, SITE, now=100), "hp").params["state"] == 2
    p = plan_of(fc.compute([hp], site, SITE, now=601), "hp")
    assert p.params["state"] == 4 and p.planned_w >= 2000
    # Überschuss bricht ein: Zustand bleibt bis zur Mindestdauer, dann zurück
    hp.state.values = {"power": 2000, "sg_state": 4}
    site = {"grid_power": 1500, "battery_power": 0, "battery_soc": 90}
    assert plan_of(fc.compute([hp], site, SITE, now=700), "hp").params["state"] == 4
    assert plan_of(fc.compute([hp], site, SITE, now=1300), "hp").params["state"] == 2
    # Sperre
    hp.cfg.heatpump.mode = "lock"
    assert plan_of(fc.compute([hp], site, SITE, now=2000), "hp").params["state"] == 1


def test_switch_threshold_on_battery_soc():
    sw = dev("sw", "switch", {"on": False, "power": 0},
             switch={"mode": "threshold", "threshold_source": "battery_soc", "on_above": 90, "off_below": 80,
                     "power_w": 500, "min_on_s": 0, "min_off_s": 0})
    fc = FlexController()
    site = {"grid_power": 0, "battery_power": 0, "battery_soc": 85}
    assert plan_of(fc.compute([sw], site, SITE, now=0), "sw").params["on"] is False
    assert plan_of(fc.compute([sw], {**site, "battery_soc": 92}, SITE, now=10), "sw").params["on"] is True
    sw.state.values = {"on": True, "power": 500}
    assert plan_of(fc.compute([sw], {**site, "battery_soc": 85}, SITE, now=20), "sw").params["on"] is True
    assert plan_of(fc.compute([sw], {**site, "battery_soc": 79}, SITE, now=30), "sw").params["on"] is False


def _amps(res, dev_id):
    p = plan_of(res, dev_id)
    return p.params["amps"] if p.params["enabled"] else 0


def test_wallboxes_same_priority_share_equally():
    lp = {"mode": "pv", "enable_delay_s": 0, "disable_delay_s": 0, "priority": 5}
    a = dev("a", "wallbox", {"status": 1, "power": 0}, loadpoint=lp)
    b = dev("b", "wallbox", {"status": 1, "power": 0}, loadpoint=lp)
    fc = FlexController()
    site = {"grid_power": -11040, "battery_power": 0, "battery_soc": 50}     # 11 kW = 2 × 8 A × 3 × 230 V
    res = fc.compute([a, b], site, SITE, now=0)
    res = fc.compute([a, b], site, SITE, now=1)
    assert _amps(res, "a") == 8 and _amps(res, "b") == 8
    assert "geteilt" in plan_of(res, "a").note


def test_wallboxes_share_only_as_many_as_surplus_allows():
    lp = {"mode": "pv", "enable_delay_s": 0, "disable_delay_s": 0, "priority": 5}
    a = dev("a", "wallbox", {"status": 1, "power": 0}, loadpoint=lp)
    b = dev("b", "wallbox", {"status": 1, "power": 0}, loadpoint=lp)
    fc = FlexController()
    site = {"grid_power": -6000, "battery_power": 0, "battery_soc": 50}      # reicht nur für eine (min 4,1 kW)
    for t in range(3):
        res = fc.compute([a, b], site, SITE, now=t)
    assert _amps(res, "a") == 8 and _amps(res, "b") == 0                     # die zuerst angelegte lädt


def test_higher_priority_first_then_equal_share():
    hi = dev("hi", "wallbox", {"status": 1, "power": 0},
             loadpoint={"mode": "pv", "enable_delay_s": 0, "priority": 7, "max_current": 10})
    lp = {"mode": "pv", "enable_delay_s": 0, "priority": 5}
    a = dev("a", "wallbox", {"status": 1, "power": 0}, loadpoint=lp)
    b = dev("b", "wallbox", {"status": 1, "power": 0}, loadpoint=lp)
    fc = FlexController()
    site = {"grid_power": -(6900 + 8280), "battery_power": 0, "battery_soc": 50}   # 10 A für hi, Rest 2 × 6 A
    for t in range(3):
        res = fc.compute([a, hi, b], site, SITE, now=t)
    assert _amps(res, "hi") == 10 and _amps(res, "a") == 6 and _amps(res, "b") == 6


def test_shared_wallbox_capped_gives_rest_to_other():
    a = dev("a", "wallbox", {"status": 1, "power": 0}, loadpoint={"mode": "pv", "enable_delay_s": 0, "max_current": 6})
    b = dev("b", "wallbox", {"status": 1, "power": 0}, loadpoint={"mode": "pv", "enable_delay_s": 0})
    fc = FlexController()
    site = {"grid_power": -11040, "battery_power": 0, "battery_soc": 50}
    for t in range(3):
        res = fc.compute([a, b], site, SITE, now=t)
    assert _amps(res, "a") == 6 and _amps(res, "b") == 10                    # a hat nur 6 A, Rest an b


def test_minpv_and_pv_share():
    a = dev("a", "wallbox", {"status": 1, "power": 0}, loadpoint={"mode": "minpv", "priority": 5})
    b = dev("b", "wallbox", {"status": 1, "power": 0}, loadpoint={"mode": "pv", "enable_delay_s": 0, "priority": 5})
    fc = FlexController()
    site = {"grid_power": -8280, "battery_power": 0, "battery_soc": 50}      # 8,3 kW: a hat 4,1 kW Pflicht
    for t in range(3):
        res = fc.compute([a, b], site, SITE, now=t)
    assert _amps(res, "a") == 6 and _amps(res, "b") == 6
