"""Regelbefehle: Änderungen kommen an, Mindestabstand wird eingehalten, Schutz geht vor."""
import pytest

from ems import device as device_mod
from ems.config import DeviceConfig
from ems.control.flex import FlexController, Plan
from ems.device import Device
from ems.drivers.base import Driver


class Drv(Driver):
    def __init__(self, caps):
        super().__init__({})
        self.capabilities, self.calls = set(caps), []

    async def read(self):
        return {}

    async def control(self, name, params):
        self.calls.append(params)


@pytest.fixture
def clock(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(device_mod.time, "monotonic", lambda: t[0])
    return t


def make(kind, cap, **kw):
    drv = Drv({cap})
    return Device(DeviceConfig(id="d", kind=kind, driver="x", host="x", **kw), drv), drv


def ch(amps, on=True):
    return {"enabled": on, "amps": amps, "phases": 3}


async def test_every_change_of_state_is_sent_despite_deadband(clock):
    d, drv = make("switch", "switch")
    for on in (True, False, True):
        await d.apply("switch", {"on": on}, 50.0)
    assert [c["on"] for c in drv.calls] == [True, False, True]
    d, drv = make("heatpump", "sg_ready")
    for s in (2, 3, 3, 1):
        await d.apply("sg_ready", {"state": s}, 50.0)
    assert [c["state"] for c in drv.calls] == [2, 3, 1]
    d, drv = make("heater", "power")                # Leistungen: Totband bleibt
    for w in (1000, 1030, 1060):
        await d.apply("power", {"watts": w}, 50.0)
    assert [c["watts"] for c in drv.calls] == [1000, 1060]


async def test_charge_current_waits_for_gap_and_sends_latest(clock):
    d, drv = make("wallbox", "charge")
    await d.apply("charge", ch(10), 50.0)
    for a in (9, 12, 14):                           # innerhalb von 5 s: nichts, danach der aktuelle Wert
        clock[0] += 1.6
        await d.apply("charge", ch(a), 50.0)
    assert [c["amps"] for c in drv.calls] == [10]
    clock[0] += 1
    await d.apply("charge", ch(13), 50.0)
    assert [c["amps"] for c in drv.calls] == [10, 13]


async def test_protection_and_stop_do_not_wait(clock):
    d, drv = make("wallbox", "charge")
    await d.apply("charge", ch(16), 50.0)
    await d.apply("charge", ch(8), 50.0, urgent=True)
    await d.apply("charge", ch(12), 50.0, urgent=True)          # Erhöhen ist nie eilig
    assert [c["amps"] for c in drv.calls] == [16, 8]
    await d.apply("charge", {"enabled": True, "amps": 13, "phases": 1}, 50.0, urgent=True)      # weniger Leistung
    assert drv.calls[-1]["phases"] == 1
    await d.apply("charge", ch(6, False), 50.0)
    assert drv.calls[-1]["enabled"] is False
    await d.apply("charge", None)
    assert drv.calls[-1] is None


async def test_gap_per_device_and_watchdog(clock):
    d, drv = make("hybrid", "battery_power", min_write_s=10)
    await d.apply_battery(1000, 50, 30)
    await d.apply_battery(1500, 50, 30)
    assert len(drv.calls) == 1
    await d.apply_battery(500, 50, 30)                          # Absenken sofort
    assert [c["watts"] for c in drv.calls] == [1000, 500]
    drv.control_refresh_s = lambda name: 5.0                    # Zeitüberwachung kürzer als der Mindestabstand
    assert d.min_write_s("battery_power") == 5.0
    d, _ = make("wallbox", "charge", min_write_s=0)
    assert d.min_write_s("charge") == 0
    assert make("inverter", "pv_limit")[0].min_write_s("pv_limit") == 0


def test_keba_p40_profile_gap():
    from ems.drivers.profile_driver import ProfileDriver, find_profile, load_profile
    drv = ProfileDriver(None, 255, {}, load_profile(find_profile("keba_p40")))
    assert drv.control_min_write_s("charge") == 5.5


async def test_load_management_hysteresis_keeps_current(clock):
    """Das Auto lädt mit etwas weniger als vorgegeben: Der Strom darf dadurch nicht Schritt für Schritt sinken."""
    d, _ = make("wallbox", "charge", loadpoint={"mode": "now", "min_current": 6, "max_current": 16})
    await d.apply("charge", ch(11), 50.0)
    p = Plan(d, "charge", ch(16), 16 * 690, 10.7 * 690, 5)
    fc = FlexController()
    fc._cap(p, fc._hold_w(p))
    assert p.params["amps"] == 11 and p.shed


async def test_cycle_changes_charge_current():
    """Ganzer Regelzyklus: Ein neuer Ladestrom kommt an der Wallbox an."""
    from test_peak import House
    h = House(500, 50, wallbox=11000, enabled=False)
    h.ctl.cfg.battery_control.mode = "off"
    w = h.ctl.devices[2]
    w.cfg.min_write_s = 0
    for amps in (16, 10, 13):
        w.cfg.loadpoint.max_current = amps
        await h.run(3)
        assert h.w.calls[-1][1]["amps"] == amps


async def test_sunspec_limit_uses_current_scale_factor():
    """Der Skalierungsfaktor der PV-Grenze kann sich ändern (Firmware-Update): vor jedem Schreiben neu lesen."""
    from ems.drivers.sunspec import SunSpecDriver

    class Conn:
        sf, writes = 0xFFFE, []                      # −2: Prozent × 100

        async def read(self, addr, count, unit, *a):
            assert (addr, count) == (1021, 1)
            return [self.sf]

        async def write(self, addr, regs, unit):
            self.writes.append((addr, list(regs)))

    c = Conn()
    d = SunSpecDriver(c, 1, {})
    d.models[123] = (1000, 24)
    await d._pv_limit(5000, 10000)
    c.sf = 0xFFFF                                    # −1: Prozent × 10
    await d._pv_limit(5000, 10000)
    assert [r[0] for a, r in c.writes if a == 1003] == [5000, 500]
