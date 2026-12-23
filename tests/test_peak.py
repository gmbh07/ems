"""Vorlage „Netzspitze 2027“: Reserve halten, begrenzt nachladen, Spitzen aus dem Speicher decken."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ems import peakplan
from ems.config import Config, DeviceConfig, PeakConfig
from ems.control.controller import Controller
from ems.device import Device
from ems.drivers.base import Driver


class Drv(Driver):
    def __init__(self, caps, values):
        super().__init__({})
        self.capabilities, self.values, self.calls = set(caps), values, []

    async def read(self):
        return dict(self.values)

    async def control(self, name, params):
        self.calls.append((name, params))


class House:
    """Haus mit Zähler und Speicher, der die Vorgabe im nächsten Zyklus erfüllt."""

    def __init__(self, load, soc, pv=0, buffer=100, wallbox=None, **peak):
        self.load, self.pv, self.wb = load, pv, wallbox
        cfg = Config.model_validate({"site": {"control_point_w": 0, "buffer_soc": buffer}, "battery_control": {"mode": "self_consumption"},
                                     "peak": {"enabled": True, **peak}, "devices": []})
        self.b = Drv({"battery_power"}, {"battery_power": 0.0, "battery_soc": soc, "pv_power": pv, "ac_power": 0,
                                         "max_charge_w": 5000, "max_discharge_w": 5000})
        self.m = Drv(set(), {"power": 0.0})
        devs = [Device(DeviceConfig(id="b", kind="hybrid", driver="x", host="x", battery={"min_soc": 5, "capacity_wh": 10000}), self.b),
                Device(DeviceConfig(id="m", kind="meter", driver="x", host="x", grid_meter=True), self.m)]
        if wallbox is not None:
            self.w = Drv({"charge"}, {"status": 2, "power": wallbox, "max_current": 16, "phases": 3})
            devs.append(Device(DeviceConfig(id="w", kind="wallbox", driver="x", host="x",
                                            loadpoint={"mode": "now", "min_current": 6, "max_current": 16}), self.w))
        self.ctl = Controller(cfg, devs)
        self.now = 0.0
        self.ctl.quarter.allowed_w = lambda limit, now=None: limit      # Guthaben der Viertelstunde eigens geprüft

    async def run(self, n=25):
        for _ in range(n):
            wb = 0.0
            if self.wb is not None:
                wb = self.w.values["power"]
            self.m.values["power"] = self.load + wb - self.pv + self.b.values["battery_power"]
            self.b.values["pv_power"] = self.pv
            for d in self.ctl.devices:
                d.next_poll = 0
            await self.ctl.cycle()
            t = self.ctl.targets.get("battery_total_w")
            self.b.values["battery_power"] = t or 0.0
            if self.wb is not None:
                for name, p in self.w.calls:
                    if name == "charge":
                        self.w.values["power"] = (p.get("amps") or 0) * 690 if p.get("enabled") else 0
        self.grid = self.load + (self.w.values["power"] if self.wb is not None else 0) - self.pv + self.b.values["battery_power"]
        return self


async def test_above_reserve_normal_self_consumption():
    h = await House(900, 40).run()
    assert h.ctl.peak_state == "normal" and abs(h.grid) < 60 and h.b.values["battery_power"] == pytest.approx(-900, abs=60)


async def test_reserve_feeds_house_from_grid_and_only_shaves_peaks():
    h = await House(900, 14).run()
    assert h.ctl.peak_state == "hold" and h.b.values["battery_power"] == 0 and h.grid == pytest.approx(900)
    h.load = 3500                                   # Spitze: nur der Teil über 2 kW kommt aus dem Speicher
    await h.run()
    assert h.grid == pytest.approx(2000, abs=30) and h.b.values["battery_power"] == pytest.approx(-1500, abs=30)
    assert h.ctl.status()["peak"]["shaving_w"] == pytest.approx(1500, abs=30)
    h.load, h.pv = 500, 2500                        # PV-Überschuss lädt auch in der Reserve
    await h.run()
    assert h.b.values["battery_power"] == pytest.approx(2000, abs=60)


async def test_recharge_with_limit_minus_consumption_and_hysteresis():
    h = await House(900, 12).run()
    assert h.ctl.peak_state == "recharge"
    assert h.b.values["battery_power"] == pytest.approx(1100, abs=20) and h.grid == pytest.approx(2000, abs=20)
    h.load = 1700
    await h.run()
    assert h.b.values["battery_power"] == pytest.approx(300, abs=20)
    h.load = 3000                                   # Spitze während des Nachladens
    await h.run()
    assert h.b.values["battery_power"] == pytest.approx(-1000, abs=30) and h.grid == pytest.approx(2000, abs=30)
    h.load, h.b.values["battery_soc"] = 900, 14.0   # lädt weiter bis zur Reserve
    await h.run()
    assert h.ctl.peak_state == "recharge"
    h.b.values["battery_soc"] = 15.0
    await h.run()
    assert h.ctl.peak_state == "hold" and h.b.values["battery_power"] == 0


async def test_floor_blocks_discharge():
    h = await House(3500, 10).run()
    assert h.b.values["battery_power"] == 0 and h.grid == pytest.approx(3500)


async def test_wallbox_is_reduced_before_battery():
    """Laden im Modus „Sofort“: Die Wallbox weicht, der Speicher deckt nur die Spitze des Hauses."""
    h = await House(3000, 50, wallbox=11000).run()
    assert h.w.values["power"] == 0
    assert h.grid <= 2050


async def test_disabled_or_other_mode_changes_nothing():
    h = await House(900, 12, enabled=False).run()
    assert h.ctl.peak_state is None and h.b.values["battery_power"] < -800
    assert h.ctl.import_limit_w is None and h.ctl.status()["peak"] is None


def test_order_of_soc_values():
    with pytest.raises(ValueError):
        PeakConfig(reserve_soc=12, recharge_soc=15)
    assert PeakConfig().model_dump() == {"enabled": False, "limit_w": 2000, "reserve_soc": 15, "recharge_soc": 12,
                                         "floor_soc": 10, "auto_raise": False}


def test_simulation_reserve_and_saving():
    tz = "Europe/Vienna"
    t0 = int(datetime(2028, 1, 10, tzinfo=ZoneInfo(tz)).timestamp())
    # 10 kWh Speicher, Reserve 0,5 kWh: eine Viertelstunde mit 4 kW (0,5 kWh über 2 kW) geht, die zweite nicht mehr
    rows = [(t0, 1.0), (t0 + 900, 4.0), (t0 + 1800, 4.0), (t0 + 2700, 1.0)]
    m = peakplan.simulate(rows, tz, 2.0, PeakConfig(), 10.0, 5.0)["2028-01"]
    assert m == {"peak_kw": 4.0, "with_kw": 4.0, "over": 2, "short": 1}
    m = peakplan.simulate(rows, tz, 2.0, PeakConfig(), 20.0, 5.0)["2028-01"]
    assert m["short"] == 0 and m["with_kw"] == 2.0
    # Leistungspreis 300 ct/kW: 4 → 2 kW spart 6 € netto, 7,20 € brutto
    out = peakplan.compare(rows, tz, PeakConfig(), 20.0, 5.0, {"vat_pct": 20}, lambda t, kw: (max(2.0, kw) * 300, kw))
    assert next(c for c in out if c["limit_kw"] == 2.0)["saving_eur_month"] == 7.2


async def test_mode_only_battery_holds_reserve():
    """Speicher, die nur Betriebsarten kennen: Entladen sperren, bei einer Spitze freigeben."""
    h = House(900, 14)
    h.b.capabilities = {"battery_mode"}
    h.b.battery_modes = {1, 2, 3}
    await h.run(3)
    assert h.ctl._battery_mode_targets() == {"b": 2}
    h.load = 3500
    await h.run(2)
    assert h.ctl._battery_mode_targets() == {"b": None}
    h.b.values["battery_soc"] = 10                  # Entladegrenze der Vorlage gilt auch hier
    await h.run(2)
    assert h.ctl._battery_mode_targets() == {"b": 2}


def test_quarter_average_allows_short_peaks():
    from ems.control.peak import QuarterMeter
    h = House(900, 14)
    q = h.ctl.quarter = QuarterMeter(tz="Europe/Vienna")
    t0 = 1_800_000_000 // 900 * 900
    for t in range(0, 601, 10):                     # 10 Minuten mit 0,9 kW
        q.update(900, 900, t0 + t)
    assert q.allowed_w(2000, t0 + 600) == pytest.approx(4200, abs=20)


def test_saving_uses_future_tariff_even_if_not_active_yet():
    from datetime import date
    from ems.gridfees import GridFeeService
    from types import SimpleNamespace
    cfg = Config.model_validate({"grid_fees": {"enabled": True, "area": "graz"}, "devices": []})
    db = SimpleNamespace(get_meta=lambda k: None)
    svc = GridFeeService(db, lambda: cfg.grid_fees, lambda: "Europe/Vienna")
    fees = peakplan.future_fees(cfg)
    nf = svc.new_from(fees)
    assert nf and nf > date(2027, 1, 1) and svc.tariff(nf, fees)["system"] == "new"
