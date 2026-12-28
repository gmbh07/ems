"""Stromausfall, Absturz, defekte Datenbank, voller Datenträger, falsche Uhr und Verbraucher, die nicht folgen."""
import os
import sqlite3
import time

import pytest

from ems import dbguard, recorder as rec
from ems.app import EmsApp
from ems.config import Config, DeviceConfig, GridOperatorConfig
from ems.control.controller import ExternalSetpoints
from ems.control.flex import FlexController, Plan
from ems.control.gridop import GridOperator
from ems.db import Database
from ems.device import Device
from ems.recorder import Recorder
from ems.watchdog import STUCK_S, Watchdog


class Driver:
    kind, verified, limit_is_ac, supports_phase_switch = "hybrid", True, False, True
    capabilities: set = set()

    def __init__(self, fail=False):
        self.calls, self.fail, self.last = [], fail, {}

    async def setup(self):
        self.capabilities = {"pv_limit", "battery_power"}      # wie SunSpec: erst nach dem Verbinden bekannt

    async def read(self):
        return {"ac_power": 1000.0}

    async def control(self, name, params):
        if self.fail:
            raise OSError("weg")
        self.calls.append((name, params))

    def control_refresh_s(self, name):
        return 0.0

    def control_min_write_s(self, name):
        return None


def make(driver=None):
    cfg = DeviceConfig.model_validate({"id": "d1", "driver": "sim_hybrid", "host": "192.0.2.1", "control": {"active": True}})
    return Device(cfg, driver or Driver())


# ---------------------------------------------------------------------------- Vorgaben eines früheren Laufs
async def test_setpoints_of_a_crashed_run_are_released(monkeypatch):
    d = make()
    d.adopt_setpoints(["battery_power", "pv_limit"])
    assert d.active_setpoints == ["battery_power", "pv_limit"]
    await d.apply("pv_limit", None)                            # noch nicht verbunden: bleibt vorgemerkt
    assert d.active_setpoints == ["battery_power", "pv_limit"]
    await d.poll()
    await d.apply("pv_limit", None)                            # Regelung gibt frei, obwohl sie nie etwas geschrieben hat
    assert d.driver.calls == [("pv_limit", None)] and d.active_setpoints == ["battery_power"]
    await d.release_orphans()                                  # erst warten, ob eine Funktion übernimmt
    assert len(d.driver.calls) == 1
    d.state.online_since -= 60
    await d.release_orphans()
    await d.release_orphans()
    assert d.driver.calls == [("pv_limit", None), ("battery_power", None)] and d.active_setpoints == []


async def test_new_setpoint_replaces_the_old_run():
    d = make()
    d.adopt_setpoints(["battery_power"])
    await d.poll()
    await d.apply("battery_power", {"watts": 500})
    d.state.online_since -= 60
    await d.release_orphans()
    assert d.driver.calls == [("battery_power", {"watts": 500})] and d.active_setpoints == ["battery_power"]


async def test_active_setpoints_survive_a_crash(tmp_path):
    raw = {"database": str(tmp_path / "ems.db"), "devices": [{"id": "wr", "driver": "sim_hybrid", "host": "192.0.2.1"}]}
    app = EmsApp(Config.model_validate(raw), raw)
    app._first_start_import()
    dev = app._spawn(app.db.get_device("wr"))
    sp = dev.setpoint("battery_power")
    sp.active, sp.params = True, {"watts": 4000}
    app._remember_hook(app.ctrl, 1.0)
    app.db.close()                                             # kein geordnetes Beenden
    again = EmsApp(Config.model_validate(raw), raw)
    try:
        assert again._spawn(again.db.get_device("wr")).active_setpoints == ["battery_power"]
    finally:
        again.db.close()


# ---------------------------------------------------------------------------- Netzbetreiber-Stufe
def test_grid_operator_stage_is_held_after_restart():
    cfg = GridOperatorConfig(enabled=True, rated_w=10000, inputs=[{"source": "dev:x:in"}],
                             stages=[{"label": "30 %", "when": ["on"], "power_pct": 30}], debounce_s=2)
    new = GridOperator()
    assert new.evaluate(cfg, lambda s: None, 10000, 0.0) is None and "noch keine Stufe bekannt" in new.note
    go = GridOperator()
    go.restore(0)
    assert go.evaluate(cfg, lambda s: None, 10000, 0.0)["limit_w"] == 3000          # Eingang noch nicht lesbar
    assert go.evaluate(cfg, lambda s: 1, 10000, 1.0)["limit_w"] == 3000
    go.evaluate(cfg, lambda s: 0, 10000, 2.0)
    assert go.evaluate(cfg, lambda s: 0, 10000, 5.0) is None and go.saved_stage is None    # Kontakt offen: wieder frei


def test_grid_operator_test_mode_is_not_remembered():
    cfg = GridOperatorConfig(enabled=True, rated_w=10000, inputs=[{"source": "dev:x:in"}],
                             stages=[{"when": ["on"], "power_pct": 0}], debounce_s=0)
    go = GridOperator()
    go.evaluate(cfg, lambda s: 0, None, 0.0)
    go.set_test(0, 60)
    go.evaluate(cfg, lambda s: 0, None)
    assert go.stage_idx == 0 and go.saved_stage is None


# ---------------------------------------------------------------------------- Verbraucher folgt der Vorgabe nicht
class Load:
    def __init__(self, id="wb"):
        self.id = id


def test_only_a_fresh_drop_is_anticipated():
    fc = FlexController()
    up = Plan(Load(), "charge", {}, 11040, 0, 5)
    assert fc.expected_delta([up], 0.0) == 0                   # volles oder wartendes Auto: nichts vorwegnehmen
    down = Plan(Load(), "charge", {}, 0, 11040, 5)
    assert fc.expected_delta([down], 1.0) == -11040            # Last fällt weg: PV gleich mit absenken
    assert fc.expected_delta([down], 30.0) == 0                # Gerät folgt nicht: Messung zählt
    a, b = Plan(Load("a"), "power", {}, 0, 3000, 5), Plan(Load("b"), "power", {}, 3000, 0, 5)
    assert fc.expected_delta([a, b], 40.0) == 0                # Leistung wandert nur von einem zum anderen


def test_unused_surplus_goes_to_the_next_load():
    fc = FlexController()
    p = Plan(Load(), "charge", {}, 11040, 0, 5)
    assert fc._accepted(p, 11040, 0.0)[1] == 11040
    assert fc._accepted(p, 11040, 30.0)[1] == 11040            # Auto braucht zum Starten
    assert fc._accepted(p, 11040, 61.0)[1] == 0                # voll: Überschuss für den Heizstab
    half = Plan(Load(), "charge", {}, 11040, 7400, 5)
    assert fc._accepted(half, 11040, 62.0)[1] == 7400
    assert fc._accepted(Plan(Load(), "charge", {}, 11040, 10900, 5), 11040, 63.0)[1] == 11040


# ---------------------------------------------------------------------------- Uhr
def test_external_setpoint_expires_despite_clock_jump(monkeypatch):
    ext, t = ExternalSetpoints(), [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: t[0])
    ext.set("battery_power_w", 3000)
    monkeypatch.setattr(time, "time", lambda: 0.0)             # Uhr springt weit zurück
    t[0] += 60
    assert ext.get("battery_power_w", 120) == 3000
    t[0] += 61
    assert ext.get("battery_power_w", 120) is None


def test_recording_waits_for_a_plausible_clock(monkeypatch):
    db, base = Database(":memory:"), 1_800_000_000
    db.execute("INSERT INTO series VALUES('site:pv', ?, 1, 1, 1)", (base,))
    r, t = Recorder(db), [0.0]
    monkeypatch.setattr(rec.time, "monotonic", lambda: t[0])
    assert not r._clock_ok(base - 3000)                        # Start ohne Uhrenbaustein, noch kein NTP
    assert r._clock_ok(base + 100)
    assert not r._clock_ok(100_000.0)
    t[0] += 4000
    assert not r._clock_ok(100_000.0)                          # 1970 bleibt falsch
    assert not r._clock_ok(base - 3000) or r._floor == rec.CLOCK_MIN
    assert r._clock_ok(base - 3000)                            # der gespeicherte Wert war falsch datiert


def test_wrong_clock_does_not_delete_the_history(monkeypatch):
    db, now = Database(":memory:"), time.time()
    db.executemany("INSERT INTO series VALUES('site:pv',?,1,1,1)", [(int(now) - d * 86400,) for d in range(400)])
    r = Recorder(db)
    monkeypatch.setattr(rec.time, "time", lambda: now + 3650 * 86400)
    r._cleanup()
    assert db.one("SELECT COUNT(*) n FROM series")["n"] >= 392


# ---------------------------------------------------------------------------- Datenträger voll
def test_failed_write_is_repeated_without_double_counting(monkeypatch):
    db = Database(":memory:")
    r, real, full, ts = Recorder(db), db.executemany, [True], int(time.time()) // 300 * 300

    def write(sql, rows):
        if full[0] and "series" in sql:
            raise sqlite3.OperationalError("database or disk is full")
        real(sql, rows)
    monkeypatch.setattr(db, "executemany", write)
    r._energy[("site:pv", 3600)] = 100.0
    r._safe_write(r._take(False)[0], [("site:pv", ts, 5.0, 4.0, 6.0, 1.0)])
    full[0] = False
    r._energy[("site:pv", 3600)] = 10.0
    r._safe_write(*r._take(False))
    assert db.rows("SELECT wh FROM energy") == [(110.0,)] and db.rows("SELECT ts, avg FROM series") == [(ts, 5.0)]
    monkeypatch.setattr(db, "executemany", lambda s, x: (_ for _ in ()).throw(sqlite3.OperationalError("full")))
    r._energy[("site:pv", 3600)] = 7.0
    r._safe_write(*r._take(False))
    monkeypatch.setattr(db, "executemany", real)
    r._safe_write(*r._take(False))
    assert db.rows("SELECT wh FROM energy") == [(117.0,)]


async def test_settings_stay_when_saving_fails(tmp_path, monkeypatch):
    raw = {"database": str(tmp_path / "ems.db")}
    app = EmsApp(Config.model_validate(raw), raw)
    try:
        def full(*a):
            raise sqlite3.OperationalError("database or disk is full")
        monkeypatch.setattr(app.db, "set_setting", full)
        with pytest.raises(sqlite3.OperationalError):
            await app.set_settings("site", {**app.cfg.site.model_dump(), "max_export_w": 1234})
        assert app.cfg.site.max_export_w is None
    finally:
        app.db.close()


# ---------------------------------------------------------------------------- Datenbank beschädigt
def filled(path):
    db = Database(path)
    db.execute("INSERT INTO users(username,pw_hash,role) VALUES('admin','x','admin')")
    db.set_setting("site", {"name": "Musteranlage"})
    db.executemany("INSERT INTO energy VALUES('site:pv',?,1)", [(i * 3600,) for i in range(20000)])
    db.close()


def test_backup_is_restored_after_damage(tmp_path):
    p = tmp_path / "ems.db"
    filled(p)
    assert dbguard.repair(p) is None and dbguard.daily_backup(p) == "ok" and dbguard.daily_backup(p) == "fresh"
    p.write_bytes(os.urandom(300) + p.read_bytes()[300:])      # Kopf der Datei zerstört
    text = dbguard.repair(p)
    assert "Wiederhergestellt aus der Sicherung" in text and len(list(tmp_path.glob("ems.db.defekt-*"))) == 1
    db = Database(p)
    assert db.get_settings()["site"]["name"] == "Musteranlage" and db.count_users() == 1
    db.close()
    assert dbguard.repair(p) is None


def test_readable_data_is_salvaged_without_backup(tmp_path):
    p = tmp_path / "ems.db"
    filled(p)
    con = sqlite3.connect(p)                                   # Seite der Tabelle „meta“ zerstören
    page, size = con.execute("SELECT rootpage FROM sqlite_master WHERE name='meta'").fetchone()[0], 4096
    assert con.execute("PRAGMA page_size").fetchone()[0] == size
    con.close()
    with open(p, "r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\x55" * size)
    text = dbguard.repair(p)
    assert "gerettet" in text and "20000 Energiewerte" in text
    db = Database(p)
    assert db.get_settings()["site"]["name"] == "Musteranlage"
    db.close()


def test_unreadable_database_without_backup_is_left_alone(tmp_path):
    p = tmp_path / "ems.db"
    p.write_bytes(os.urandom(50000))
    before = p.read_bytes()
    with pytest.raises(RuntimeError, match="keine brauchbare Sicherung"):
        dbguard.repair(p)
    assert p.read_bytes() == before                            # nie stillschweigend leer beginnen


def test_damaged_database_does_not_replace_good_backups(tmp_path):
    p = tmp_path / "ems.db"
    filled(p)
    now = time.time()
    assert dbguard.daily_backup(p) == "ok"
    data = bytearray(p.read_bytes())
    data[len(data) // 2:len(data) // 2 + 8192] = os.urandom(8192)          # Schaden in den Messwerten
    p.write_bytes(data)
    assert dbguard.daily_backup(p, now + 90000) not in ("ok", "fresh", "space")
    assert len(list((tmp_path / dbguard.AUTO_DIR).glob("*"))) == 1


def test_only_some_backups_are_kept(tmp_path):
    p, now = tmp_path / "ems.db", time.time() - 10 * 86400
    filled(p)
    for day in range(5):
        assert dbguard.daily_backup(p, now + day * 86400) == "ok"
        new = max((tmp_path / dbguard.AUTO_DIR).glob("*.db"), key=lambda f: f.stat().st_mtime)
        os.utime(new, (now + day * 86400,) * 2)
    assert len(list((tmp_path / dbguard.AUTO_DIR).glob("*.db"))) == dbguard.KEEP


# ---------------------------------------------------------------------------- Überwachung
def test_watchdog_reports_a_stuck_controller():
    class Ctrl:
        alive_at, stopping = 1000.0, False
    w = Watchdog()
    assert w.alive(1e9)                                        # Start (auch lange Rettung) zählt als lebendig
    w.ctrl = Ctrl()
    assert w.alive(1000 + STUCK_S - 1) and not w.alive(1000 + STUCK_S + 1)
    w.ctrl.stopping = True
    assert w.alive(1000 + STUCK_S + 1)


def test_truncated_database_is_restored(tmp_path):
    p = tmp_path / "ems.db"
    p.touch()
    assert dbguard.repair(p) is None                           # neue Installation
    filled(p)
    dbguard.daily_backup(p)
    p.write_bytes(b"")
    assert "Datei ist leer" in dbguard.repair(p) and dbguard.damage(p) is None


def test_incomplete_settings_do_not_stop_the_start(tmp_path):
    raw = {"database": str(tmp_path / "ems.db")}
    db = Database(raw["database"])
    db.set_setting("pv_control", {"mode": "export_limit"})     # die zugehörige Grenze („site“) ist verloren
    db.set_setting("battery_control", {"mode": "self_consumption"})
    db.close()
    app = EmsApp(Config.model_validate(raw), raw)
    try:
        assert app.lost_settings == ["pv_control"] and app.cfg.pv_control.mode == "off"
        assert app.cfg.battery_control.mode == "self_consumption"
    finally:
        app.db.close()


# ---------------------------------------------------------------------------- unmögliche Messwerte
@pytest.mark.parametrize("bad", [9e9, -5e6])
async def test_impossible_power_counts_as_read_error(bad):
    drv = Driver()
    d = make(drv)
    await d.poll()

    async def read():
        return {"ac_power": 1000.0, "grid_power": bad}
    drv.read = read
    await d.poll()
    assert d.state.online and d.v("ac_power") == 1000.0 and d.v("grid_power") is None      # ein Ausreißer: alter Wert
    await d.poll()
    await d.poll()
    assert not d.state.online and "unmöglicher Messwert" in d.state.error


async def test_not_a_number_is_no_value():
    drv = Driver()
    d = make(drv)

    async def read():
        drv.last = {"x": float("inf"), "y": 1.0}
        return {"ac_power": float("nan"), "pv_power": 5.0}
    drv.read = read
    await d.poll()
    assert d.state.online and d.v("ac_power") is None and d.v("pv_power") == 5.0 and drv.last == {"x": None, "y": 1.0}


async def test_inverter_power_is_checked_against_its_rating():
    drv = Driver()
    d = make(drv)
    d.cfg.rated_power_w = 8000

    async def read():
        return {"ac_power": 65535.0, "grid_power": 65535.0}
    drv.read = read
    await d.poll()
    assert "ac_power" in d.state.error


async def test_sunspec_scale_factor_out_of_range_is_no_value():
    from ems.drivers.sunspec import _scaled
    assert _scaled([1000, 1], 0, 1) == 10000 and _scaled([1000, 0xFFFF], 0, 1) == 100
    assert _scaled([1000, 0x7F80], 0, 1) is None and _scaled([1000, 0x8000], 0, 1) is None
    drv = Driver()
    d = make(drv)

    async def read():
        return {"ac_power": 5.0, "energy_total_wh": 10 ** 400}
    drv.read = read
    await d.poll()
    assert d.v("energy_total_wh") is None and d.v("ac_power") == 5.0


async def test_stop_does_not_wait_for_a_hanging_device(monkeypatch):
    import asyncio

    from ems.control import controller as con
    monkeypatch.setattr(con, "STOP_S", 0.2)
    good, bad = make(), make()

    async def hang(name, params):
        await asyncio.sleep(60)
    for d in (bad, good):
        await d.poll()
        await d.apply("battery_power", {"watts": 500})
    bad.driver.control = hang
    c = con.Controller(Config(), [bad, good])
    t0 = time.monotonic()
    await c.stop()
    assert time.monotonic() - t0 < 2 and good.driver.calls[-1] == ("battery_power", None)
    assert bad.active_setpoints == ["battery_power"]           # wird beim nächsten Start nachgeholt
