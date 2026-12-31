"""Mehrere Wechselrichter: DC- und AC-gekoppelter Speicher, Netzbetreiberkontakt über ein fremdes EMS, Ausfälle."""
import pytest

from ems.config import Config, DeviceConfig
from ems.control import controller
from ems.control.controller import Controller
from ems.device import Device
from ems.drivers.base import Driver


class Drv(Driver):
    def __init__(self, caps, values, ac=False):
        super().__init__({})
        self.capabilities, self.values, self.limit_is_ac, self.raw = set(caps), values, ac, {}

    async def read(self):
        self.last = {**self.values, **self.raw}
        return dict(self.values)

    async def control(self, name, params):
        pass


class Plant:
    """String-WR (6 kW), Hybrid mit DC-Speicher (10 kW, Grenze wirkt auf AC), AC-Speicher ohne PV, Fremd-EMS mit Eingang."""

    def __init__(self, soc_dc=50, soc_ac=100, ac_power=8000, load=500, other_pv=0.0, **cfg):
        self.load, self.other = load, other_pv
        c = Config.model_validate({
            "site": {"control_point_w": 0, "max_export_w": 9000}, "battery_control": {"mode": "self_consumption"},
            "pv_control": {"mode": "export_limit", "failsafe_limit_w": 9000},
            "grid_operator": {"enabled": True, "target": "feed_in", "rated_w": 16000, "debounce_s": 0,
                              "inputs": [{"source": "dev:e:kontakt"}], "stages": [{"label": "0 %", "when": ["on"], "power_pct": 0}]},
            "devices": [], **cfg})
        self.s = Drv({"pv_limit"}, {"ac_power": 0.0, "rated_power": 6000})
        self.h = Drv({"pv_limit", "battery_power"}, {"ac_power": 0.0, "pv_power": 0.0, "battery_power": 0.0, "battery_soc": soc_dc,
                                                     "rated_power": 10000, "max_charge_w": 5000, "max_discharge_w": 5000}, ac=True)
        self.a = Drv({"battery_power"}, {"ac_power": 0.0, "pv_power": 0, "battery_power": 0.0, "battery_soc": soc_ac})
        self.o = Drv(set(), {"ac_power": other_pv, "rated_power": 2000})
        self.e = Drv(set(), {"power": 0.0})
        self.e.raw = {"kontakt": 0.0}
        self.m = Drv(set(), {"power": 0.0})
        dev = lambda i, kind, drv, **k: Device(DeviceConfig(id=i, name=i, kind=kind, driver="x", host="x", **k), drv)   # noqa: E731
        batt = {"max_charge_w": ac_power, "max_discharge_w": ac_power} if ac_power else {}
        self.ctl = Controller(c, [dev("s", "inverter", self.s), dev("h", "hybrid", self.h), dev("a", "hybrid", self.a, battery=batt),
                                  dev("o", "inverter", self.o, control={"active": False}),
                                  dev("e", "ems", self.e, function="monitor", control={"active": False}),
                                  dev("m", "meter", self.m, grid_meter=True)])
        self.meter_ok = True

    def does(self, i, by):
        """Was der Speicher aus der Vorgabe macht (überschreibbar: Grenze, keine Reaktion)."""
        return by[i].batt_sp.value or 0.0

    def step(self, sun_s, sun_h):
        by = {d.id: d for d in self.ctl.devices}
        lim = lambda i, r: r if by[i].pv_sp.value is None else min(r, by[i].pv_sp.value)     # noqa: E731
        s, h, a = self.s.values, self.h.values, self.a.values
        s["ac_power"] = min(sun_s, lim("s", 6000))
        b = min(self.does("h", by), sun_h)
        h["pv_power"] = min(sun_h, max(0.0, lim("h", 10000) + b))
        h["battery_power"], h["ac_power"] = b, h["pv_power"] - b
        a["battery_power"] = self.does("a", by)
        a["ac_power"] = -a["battery_power"]
        self.grid = self.load - s["ac_power"] - h["ac_power"] - a["ac_power"] - self.other
        self.m.values["power"] = self.grid if self.meter_ok else None

    async def run(self, n=40, sun_s=5000, sun_h=9000):
        for _ in range(n):
            self.step(sun_s, sun_h)
            for d in self.ctl.devices:
                d.next_poll = 0
                for sp in d.sp.values():
                    sp.written_at = sp.tried_at = -1e9      # Mindestabstand eigens geprüft
            await self.ctl.cycle()
        self.step(sun_s, sun_h)
        return self


async def test_operator_contact_from_raw_point_of_monitored_ems():
    p = await Plant(soc_dc=100).run()
    assert p.grid < -8000 and p.ctl.gridop.inputs[0]["on"] is False
    p.e.raw["kontakt"] = 1.0
    await p.run()
    assert p.ctl.gridop.active["label"] == "0 %" and p.grid > -100


async def test_zero_feed_in_while_dc_battery_charges():
    p = Plant(soc_dc=50)
    p.e.raw["kontakt"] = 1.0
    await p.run()
    assert p.grid > -100                                        # AC-Abgabe begrenzt …
    assert p.h.values["battery_power"] == pytest.approx(5000)   # … und der DC-Speicher lädt weiter


async def test_surplus_goes_to_both_batteries():
    p = await Plant(soc_dc=50, soc_ac=50).run(sun_h=7000)
    assert abs(p.grid) < 100 and p.h.values["battery_power"] > 1000 and p.a.values["battery_power"] > 1000


async def test_battery_without_power_rating_is_reported():
    p = await Plant(soc_ac=50, ac_power=None).run(3)
    assert p.a.values["battery_power"] == 0 and any("wird nicht geregelt" in w and "Speicher a " in w for w in p.ctl.flow_warnings())
    p = await Plant(soc_ac=50).run(3)
    assert not any("wird nicht geregelt" in w for w in p.ctl.flow_warnings())


async def test_meter_loss_counts_uncontrolled_generation():
    p = Plant(soc_dc=100, other_pv=1500)
    p.meter_ok = False
    await p.run()
    assert p.ctl.targets["pv_limit_total_w"] == pytest.approx(7500)
    assert p.s.values["ac_power"] + p.h.values["ac_power"] + p.other <= 9001


async def test_braked_only_when_pv_is_at_its_limit(monkeypatch):
    """Die Einspeisegrenze ergibt immer eine rechnerische PV-Obergrenze; „begrenzt“ heißt es erst, wenn sie bremst."""
    monkeypatch.setattr(controller, "PV_BRAKED_S", 0)
    monkeypatch.setattr(controller, "PV_FREE_S", 0)
    def state(p):
        st = p.ctl.status()
        return st["pv_braked"], st["targets"]["pv_limit_total_w"]
    p = await Plant(soc_dc=100, load=1200).run(sun_s=60, sun_h=50)             # Morgen: kaum Sonne
    assert state(p)[0] is False and state(p)[1] > 5000
    await p.run(sun_s=0, sun_h=0)                                              # Nacht
    assert state(p)[0] is False
    await p.run(sun_s=3000, sun_h=4500)                                        # 7,5 kW von erlaubten 9 kW
    assert state(p)[0] is False
    await p.run(sun_s=6000, sun_h=10000)                                       # mehr Sonne als erlaubt
    assert state(p)[0] is True and p.grid > -9100
    await p.run(sun_s=3000, sun_h=4500)
    assert state(p)[0] is False
    p.e.raw["kontakt"] = 1.0                                                   # Netzbetreiber: 0 %, auch ohne Verbrauch
    p.load = 0
    await p.run()
    assert state(p)[0] is True


async def test_no_false_brake_at_night_without_feed_in(monkeypatch):
    monkeypatch.setattr(controller, "PV_BRAKED_S", 0)
    p = await Plant(soc_dc=5, soc_ac=5, load=40, site={"control_point_w": 0, "max_export_w": 0}).run(sun_s=0, sun_h=0)
    assert p.ctl.status()["pv_braked"] is False


async def test_brake_notice_does_not_flicker(monkeypatch):
    p, t = Plant(), [1000.0]
    monkeypatch.setattr(controller.time, "monotonic", lambda: t[0])
    def after(s, at_limit):
        t[0] += s
        p.ctl._pv_at_limit = lambda: at_limit
        p.ctl._watch_pv_limit()
        return p.ctl.pv_braked
    assert [after(s, x) for s, x in ((2, True), (2, False), (10, False), (2, False))] == [False] * 4       # nur kurz angelegen
    assert [after(2, i % 2 == 0) for i in range(7)] == [False] * 5 + [True] * 2             # jeder zweite Zyklus: zählt
    assert after(10, False) and after(2, True) and after(29, False)                         # kurze Lücken ändern nichts
    assert after(1, False) is False and after(2, True) is False


@pytest.mark.parametrize("sun_s,sun_h,export", [(1500, 10000, 9000), (6000, 2500, 6000), (4000, 5500, 9000), (6000, 10000, 9000)])
async def test_no_yield_lost_with_uneven_sun(sun_s, sun_h, export):
    """Verschattung oder verschiedene Dachrichtungen: eingespeist wird, was möglich und erlaubt ist – nicht mehr und kaum weniger."""
    p = await Plant(soc_dc=100, load=1000, site={"control_point_w": 0, "max_export_w": export}).run(60, sun_s, sun_h)
    reach = min(export, sun_s + sun_h - 1000)
    for _ in range(20):
        await p.run(1, sun_s, sun_h)
        assert reach - 100 <= -p.grid <= export + 1


async def test_fixed_limit_is_never_exceeded_by_the_sum_of_limits():
    p = await Plant(soc_dc=100, pv_control={"mode": "fixed", "fixed_limit_w": 5000}).run(40, 1000, 10000)
    assert sum(d.pv_sp.value for d in p.ctl.devices if d.pv_sp.value is not None) == pytest.approx(5000)


@pytest.mark.parametrize("load", [40, 300, 1500])
async def test_no_surplus_at_night_without_feed_in(load):
    """Nulleinspeisung, nachts: die kleine PV-Grenze bremst nichts, Verbraucher dürfen nicht mit „abgeregelter“ PV starten."""
    p = await Plant(soc_dc=5, soc_ac=5, load=load, site={"control_point_w": 0, "max_export_w": 0}).run(sun_s=0, sun_h=0)
    assert p.ctl._curtailed() == 0 and p.ctl.flex.surplus_w <= 0
    p = await Plant(soc_dc=100, load=load, site={"control_point_w": 0, "max_export_w": 0}).run(sun_s=6000, sun_h=10000)
    assert p.ctl._curtailed() > 14000                           # mittags, Speicher voll: wirklich abgeregelt


async def test_surplus_counts_only_pv_that_more_load_would_release():
    """Eine Einspeisegrenze steigt mit dem Verbrauch, eine Grenze der Erzeugung nicht: dort käme der Strom aus dem Netz."""
    full = {"soc_dc": 100, "load": 1000}
    async def surplus(**kw):
        ext = kw.pop("ext", None)
        p = Plant(**full, **kw)
        if ext:
            p.ctl.external.set("pv_limit_w", ext)
        await p.run(sun_s=6000, sun_h=10000)
        return round(-p.grid), round(p.ctl.flex.surplus_w)
    feed_in = {"site": {"control_point_w": 0, "max_export_w": 2000}}
    assert await surplus(**feed_in) == (2000, 15000)                                # 16 kW Nennleistung − 1 kW Verbrauch
    assert await surplus(pv_control={"mode": "fixed", "fixed_limit_w": 3000}) == (2000, 2000)
    assert await surplus(pv_control={"mode": "external"}, ext=3000) == (2000, 2000)
    assert await surplus(**feed_in, ext=5000) == (2000, 4000)                       # beides: frei werden nur 5 − 3 kW


@pytest.mark.parametrize("target,more", [("feed_in", True), ("generation", False)])
async def test_surplus_with_grid_operator_limit(target, more):
    go = {"enabled": True, "target": target, "rated_w": 16000, "debounce_s": 0, "inputs": [{"source": "dev:e:kontakt"}],
          "stages": [{"label": "20 %", "when": ["on"], "power_pct": 20}]}
    p = Plant(soc_dc=100, load=1000, grid_operator=go)
    p.e.raw["kontakt"] = 1.0
    await p.run(sun_s=6000, sun_h=10000)
    assert (p.ctl.flex.surplus_w > 10000) is more and p.ctl.flex.surplus_w >= -p.grid - 1
