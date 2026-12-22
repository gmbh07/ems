"""Ausgefallene Geräte: Die Regelung läuft weiter, der Ausfall wird erkannt, die Rückkehr auch."""
import asyncio
import time

import pytest

from ems import device as device_mod
from ems.config import Config, DeviceConfig
from ems.control import controller as controller_mod
from ems.control.controller import Controller
from ems.device import Device
from ems.drivers import create_driver
from ems.drivers.base import Driver
from ems.drivers.profile_driver import PROFILE_DIR, ProfileDriver
from ems.modbus import ConnectionPool, ModbusConnection, ModbusError, ModbusUnreachable


class Fake(Driver):
    kind = "inverter"

    def __init__(self, delay=0.0, fail=None, caps=()):
        super().__init__({})
        self.delay, self.fail, self.capabilities = delay, fail, set(caps)
        self.reads, self.writes, self.last = 0, [], {}

    async def read(self):
        self.reads += 1
        await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        return {"ac_power": 1000.0, "rated_power": 5000.0}

    async def control(self, name, params):
        self.writes.append((name, params))
        if self.fail:
            raise self.fail


def dev(dev_id, drv, **kw):
    return Device(DeviceConfig(id=dev_id, driver="x", host="h", **kw), drv)


async def test_dead_device_does_not_slow_the_cycle():
    good, dead = dev("a", Fake()), dev("b", Fake())
    ctl = Controller(Config.model_validate({}), [good, dead])
    await ctl.cycle()
    assert good.state.online and dead.state.online
    dead.driver.fail = ModbusUnreachable("weg")
    for _ in range(3):
        await ctl.cycle()
    assert not dead.state.online and dead.state.offline_since
    dead.driver.delay = 30                         # hängt jetzt – die Abfrage läuft im Hintergrund weiter
    dead._next_poll = 0
    t, n = time.monotonic(), good.driver.reads
    for _ in range(5):
        await ctl.cycle()
    assert time.monotonic() - t < 1 and good.driver.reads == n + 5
    assert dead._task and not dead._task.done()
    await dead.close()
    assert dead._task.done()


async def test_hanging_read_is_reported_offline_and_recovers(monkeypatch):
    monkeypatch.setattr(controller_mod, "POLL_WAIT_S", 0.05)
    d = dev("a", Fake(), timeout_s=0.5)
    ctl = Controller(Config.model_validate({}), [d])
    await ctl.cycle()
    d.driver.delay = 0.4
    monkeypatch.setattr(device_mod, "OFFLINE_AFTER", 0.1)            # 0,1 × (0,5 + 1) = 0,15 s
    await ctl.cycle()
    assert d.state.online                                            # noch keine Entscheidung nach 0,05 s
    for _ in range(3):
        await ctl.cycle()
        await asyncio.sleep(0.05)
    assert not d.state.online and "keine vollständige Antwort" in d.state.error
    d.driver.delay = 0.0
    await asyncio.sleep(0.4)                                         # die langsame Antwort kommt doch noch
    assert d.state.online and d.state.error is None and d.state.fail_count == 0


async def test_retry_pause_grows_and_is_capped():
    d = dev("a", Fake(fail=ModbusUnreachable("weg")))
    for n in range(12):
        await d.poll()
    assert d.start_poll() is None and d._task is None                # Pause läuft
    assert 0 < d._next_poll - time.monotonic() <= device_mod.RETRY_MAX_S
    d._next_poll = 0
    assert d.start_poll() is None and d._task is not None            # neuer Versuch, aber niemand wartet darauf
    d.driver.fail = None
    await d._task
    assert d.state.online and d.start_poll() is d._task
    await d.close()


async def test_setpoint_is_written_again_after_return():
    d = dev("a", Fake(caps={"pv_limit"}), control={"active": True, "pv_limit": True})
    await d.poll()
    await d.apply("pv_limit", {"watts": 2000})
    await d.apply("pv_limit", {"watts": 2000})
    assert len(d.driver.writes) == 1
    d.driver.fail = ModbusError("weg")
    for _ in range(3):
        await d.poll()
    d.driver.fail = None
    await d.poll()
    await d.apply("pv_limit", {"watts": 2000})                       # Gerät könnte neu gestartet sein
    await d.apply("pv_limit", {"watts": 2000})
    assert len(d.driver.writes) == 2


async def test_offline_device_gets_no_writes_and_failed_writes_pause():
    d = dev("a", Fake(caps={"pv_limit"}), control={"active": True, "pv_limit": True})
    cfg = Config.model_validate({"pv_control": {"mode": "fixed", "fixed_limit_w": 1000}})
    ctl = Controller(cfg, [d])
    await ctl.cycle()
    assert len(d.driver.writes) == 1
    d.state.online, d.state.fail_count = False, 5
    d._next_poll = time.monotonic() + 60
    cfg.pv_control.mode = "off"
    await ctl.cycle()
    assert len(d.driver.writes) == 1                                 # Freigabe erst nach der Rückkehr
    d._next_poll = 0
    await ctl.cycle()
    await d._task
    await ctl.cycle()
    assert d.driver.writes[-1] == ("pv_limit", None)
    d.driver.fail = ModbusError("abgelehnt")
    n = len(d.driver.writes)
    for i in range(8):
        await d.apply("pv_limit", {"watts": 100 + 500 * i})
    assert len(d.driver.writes) == n + 3
    d.setpoint("pv_limit").retry_at = 0
    await d.apply("pv_limit", {"watts": 9})
    assert len(d.driver.writes) == n + 4


# ----------------------------------------------------------------------------- Profiltreiber
class Conn:
    """Registerspeicher; `bad` lehnt Adressen ab (Fehlermeldung), `gap` beantwortet Lücken nicht, `down` = keine Verbindung."""

    def __init__(self, bad=(), limit=125, down=False, mute=()):
        self.bad, self.limit, self.down, self.mute, self.calls = set(bad), limit, down, set(mute), []

    async def read(self, start, count, unit, fc="holding"):
        self.calls.append((start, count))
        area = set(range(start, start + count))
        if self.down or area & self.mute:
            raise ModbusUnreachable("keine Antwort")
        if count > self.limit or area & self.bad:
            raise ModbusError("illegal address")
        return [7] * count


def profile(**points):
    return {"kind": "meter", "points": points, "values": {"power": "a"}}


A, B = {"addr": 0, "type": "u16"}, {"addr": 5, "type": "u16"}


async def test_dead_multi_register_device_raises():
    d = ProfileDriver(Conn(down=True), 1, {}, profile(a=A, b=B, c={"addr": 9, "type": "u16"}))
    with pytest.raises(ModbusUnreachable):
        await d.read()
    assert len(d.conn.calls) == 2                                    # Block und ein Punkt, nicht jeder einzeln
    d.conn.down = False
    await d.read()
    d.conn.down, d.conn.calls = True, []
    with pytest.raises(ModbusUnreachable):
        await d.read()
    assert len(d.conn.calls) == 1                                    # hat schon funktioniert: sofort Ausfall


async def test_rejected_block_is_split_and_missing_register_tolerated():
    d = ProfileDriver(Conn(bad={5}), 1, {}, profile(a=A, b=B))
    for _ in range(3):
        assert await d.read() == {"power": 7.0}
    d.conn.calls = []
    for _ in range(3):
        assert await d.read() == {"power": 7.0}
        assert d.last["b"] is None
    assert d.conn.calls == [(0, 1), (5, 1), (0, 1), (0, 1)]          # kein vergeblicher Block, Fehlendes nur einmal
    d.conn.bad = {0, 5}
    with pytest.raises(ModbusError):
        await d.read()                                               # gar nichts lesbar


async def test_silent_optional_blocks_cost_one_timeout_per_pass():
    opt = {f"o{i}": {"addr": 100 * i, "type": "u16", "optional": True} for i in (1, 2, 3)}
    d = ProfileDriver(Conn(mute={100, 200}), 1, {}, profile(a=A, **opt))
    for expected in ([0, 100], [0, 200], [0, 300], [0, 300]):
        d.conn.calls = []
        assert (await d.read())["power"] == 7
        assert [c[0] for c in d.conn.calls] == expected
    assert d.last["o1"] is None and d.last["o3"] == 7
    d.conn.mute = {300}                                              # hat schon geliefert: Ausfall, nicht „fehlt“
    with pytest.raises(ModbusUnreachable):
        await d.read()


async def test_every_profile_detects_a_dead_device(monkeypatch):
    async def down(self):
        raise ModbusUnreachable("aus")
    monkeypatch.setattr(ModbusConnection, "_ensure", down)
    seen = 0
    for name in (f.stem for f in PROFILE_DIR.glob("*.yaml")):
        cfg = DeviceConfig(id="x", driver=name, host="127.0.0.1", port=9)
        d = Device(cfg, create_driver(cfg, ConnectionPool(), []))
        d._ready = d.state.online = True
        for _ in range(3):
            await d.poll()
        assert not d.state.online, name
        seen += 1
    assert seen > 100
