"""Logik: frei verknüpfbare Bausteine (Vergleich, Zeit, Rechnen, Energie, Ausgänge auf Geräte)."""
import httpx
import pytest

from ems.api import create_app
from ems.app import EmsApp
from ems.config import Config, DeviceConfig
from ems.device import Device
from ems.drivers.base import Driver
from ems.logic import CATALOG

H = {"X-Requested-With": "ems"}


class FakeDriver(Driver):
    def __init__(self, kind, caps):
        super().__init__({})
        self.kind = kind
        self.capabilities = set(caps)
        self.writes = []

    async def read(self):
        return {}

    async def control(self, name, params):
        self.writes.append((name, params))


def fake_dev(id_, kind, active=True):
    caps = {"switch": ["switch"], "heater": ["power"], "heatpump": ["sg_ready"], "wallbox": ["charge"]}[kind]
    d = Device(DeviceConfig(id=id_, name=id_.capitalize(), driver="x", host="h", kind=kind,
                            control={"active": active}), FakeDriver(kind, caps))
    d.state.online = True
    d.state.values = {"power": 0}
    return d


@pytest.fixture
def app(tmp_path):
    raw = {"database": str(tmp_path / "ems.db")}
    a = EmsApp(Config.model_validate(raw), raw)
    a._snap = {}
    a.modbus_server.snapshot = lambda: dict(a._snap)
    return a


def run(app, blocks, steps):
    """steps: [(zeitpunkt, werte)] → Liste der Ausgabewerte/Steuerbefehle je Schritt."""
    app.logic.save({"blocks": blocks})
    out = []
    for t, snap in steps:
        app._snap = snap
        targets = app.logic.evaluate(now=t)
        out.append((dict(app.logic.values), dict(targets)))
    return out


def test_catalog_is_complete():
    groups = {v["group"] for v in CATALOG.values()}
    assert groups == {"Vergleich & Logik", "Zeit", "Rechnen", "Energie", "Ausgänge"}
    assert len(CATALOG) >= 34
    for k, v in CATALOG.items():
        assert v["name"] and v["help"], k


def test_threshold_delay_and_min_runtime(app):
    blocks = [
        {"id": "th", "type": "threshold", "inputs": {"x": "site:battery_soc"}, "params": {"on": 90, "off": 80}},
        {"id": "dl", "type": "delay_on", "inputs": {"in": "blk:th"}, "params": {"s": 10}},
        {"id": "mo", "type": "minonoff", "inputs": {"in": "blk:dl"}, "params": {"min_on_s": 30, "min_off_s": 0}},
    ]
    r = run(app, blocks, [(0, {"site:battery_soc": 91}), (5, {"site:battery_soc": 85}), (11, {"site:battery_soc": 85}),
                          (20, {"site:battery_soc": 70}), (45, {"site:battery_soc": 70})])
    th = [v["blk:th.out"] for v, _ in r]
    assert th == [True, True, True, False, False]        # Hysterese: hält bis unter 80
    assert [v["blk:dl.out"] for v, _ in r] == [False, False, True, False, False]
    assert [v["blk:mo.out"] for v, _ in r] == [False, False, True, True, False]   # Mindestlaufzeit 30 s


def test_calc_select_scale_stages_and_logic(app):
    blocks = [
        {"id": "c", "type": "calc", "inputs": {"a": "site:pv_power", "b": "site:load_power"}, "params": {"expr": "max(a - b, 0)"}},
        {"id": "s", "type": "select", "inputs": {"in1": "blk:c", "in2": 500}, "params": {"func": "min"}},
        {"id": "sc", "type": "scale", "inputs": {"in": "blk:c"}, "params": {"in_min": 0, "in_max": 4000, "out_min": 0, "out_max": 100}},
        {"id": "st", "type": "stages", "inputs": {"in": "blk:c"}, "params": {"steps": "1000, 2000", "binary": True, "delay_s": 0}},
        {"id": "a", "type": "and", "inputs": {"in1": "blk:st.s1", "in2": "blk:st.s2"}},
        {"id": "n", "type": "not", "inputs": {"in": "blk:a"}},
    ]
    (v, _), = run(app, blocks, [(0, {"site:pv_power": 5000, "site:load_power": 2000})])
    assert v["blk:c.out"] == 3000 and v["blk:s.out"] == 500 and v["blk:sc.out"] == 75
    assert v["blk:st.power"] == 3000 and v["blk:st.s1"] and v["blk:st.s2"]   # 1 kW + 2 kW
    assert v["blk:a.out"] is True and v["blk:n.out"] is False


def test_setreset_toggle_and_pid(app):
    blocks = [
        {"id": "sr", "type": "setreset", "inputs": {"set": "site:a", "reset": "site:b"}},
        {"id": "tg", "type": "toggle", "inputs": {"in": "site:a"}},
        {"id": "pi", "type": "pid", "inputs": {"actual": "site:grid_power", "setpoint": 0},
         "params": {"kp": 0.5, "ki": 0.1, "min": 0, "max": 3000, "invert": False}},
    ]
    r = run(app, blocks, [(0, {"site:a": 1, "site:b": 0, "site:grid_power": -2000}),
                          (1, {"site:a": 0, "site:b": 0, "site:grid_power": -1000}),
                          (2, {"site:a": 1, "site:b": 1, "site:grid_power": -500})])
    assert [v["blk:sr.out"] for v, _ in r] == [True, True, False]
    assert [v["blk:tg.out"] for v, _ in r] == [True, True, False]
    assert 0 < r[0][0]["blk:pi.out"] <= 3000


def test_shelly_on_pv_surplus(app):
    """Kernfall: ein Shelly-Relais (800 W) schaltet bei PV-Überschuss ein und erst bei echtem Mangel aus."""
    sh = fake_dev("shelly", "switch")
    app.devices.append(sh)
    blocks = [
        {"id": "ue", "type": "surplus", "inputs": {"surplus": "site:surplus_w"},
         "params": {"power_w": 800, "on_delay_s": 30, "off_delay_s": 60, "min_on_s": 300, "min_off_s": 60}},
        {"id": "sw", "type": "out_switch", "inputs": {"in": "blk:ue"}, "params": {"device": "shelly"}},
    ]
    r = run(app, blocks, [
        (0, {"site:surplus_w": 1200}),     # genug, aber Einschaltverzögerung läuft
        (31, {"site:surplus_w": 1200}),    # ein
        (60, {"site:surplus_w": 100}),     # Verbraucher läuft: 100 + 800 = 900 W verfügbar → bleibt ein
        (100, {"site:surplus_w": -400}),   # 400 W verfügbar < 80 % → Ausschaltverzögerung startet
        (170, {"site:surplus_w": -400}),   # Verzögerung vorbei, aber Mindestlaufzeit (300 s ab 31 s)
        (340, {"site:surplus_w": -400}),   # aus
    ])
    assert [t.get("shelly") for _, t in r] == [("switch", {"on": False}), ("switch", {"on": True}),
                                               ("switch", {"on": True}), ("switch", {"on": True}),
                                               ("switch", {"on": True}), ("switch", {"on": False})]
    assert app.logic.controlled == {"shelly": "sw"}
    assert "Mindestlaufzeit" in app.logic.notes["ue"] or app.logic.values["blk:ue.out"] is False


def test_output_needs_released_control(app):
    sh = fake_dev("relais", "switch", active=False)
    app.devices.append(sh)
    (_, t), = run(app, [{"id": "m", "type": "manualswitch", "params": {"on": True}},
                        {"id": "o", "type": "out_switch", "inputs": {"in": "blk:m"}, "params": {"device": "relais"}}],
                  [(0, {})])
    assert t == {} and "nicht freigegeben" in app.logic.notes["o"]


def test_out_power_heater_and_wallbox(app):
    app.devices += [fake_dev("hz", "heater"), fake_dev("wb", "wallbox")]
    (_, t), = run(app, [{"id": "w", "type": "manual", "params": {"value": 5000}},
                        {"id": "h", "type": "out_power", "inputs": {"in": "blk:w"}, "params": {"device": "hz"}},
                        {"id": "l", "type": "out_power", "inputs": {"in": 4140}, "params": {"device": "wb"}}],
                  [(0, {})])
    assert t["hz"] == ("power", {"watts": 3000, "stage": 0})            # auf Heizstab-Maximum begrenzt
    assert t["wb"] == ("charge", {"enabled": True, "amps": 6, "phases": 0})


def test_timeplan_over_midnight(app):
    from datetime import datetime
    app.logic._env = lambda: (setattr(app.logic, "_now_dt", datetime(2026, 12, 15, 1, 30)) or {})   # Dienstag 01:30
    app.logic.save({"blocks": [{"id": "tp", "type": "timeplan",
                                "params": {"entries": [{"days": [0], "from": "22:00", "to": "06:00", "value": 2000}]}}]})
    app.logic.evaluate(now=0)
    assert app.logic.values["blk:tp.out"] is True and app.logic.values["blk:tp.value"] == 2000


def test_validation(app):
    app.devices.append(fake_dev("s1", "switch"))
    with pytest.raises(ValueError, match="gelöscht"):
        app.logic.validate({"blocks": [{"id": "a", "type": "not", "inputs": {"in": "blk:zz"}}]})
    with pytest.raises(ValueError, match="nur ein Ausgang"):
        app.logic.validate({"blocks": [{"id": "a", "type": "out_switch", "params": {"device": "s1"}},
                                       {"id": "b", "type": "out_switch", "params": {"device": "s1"}}]})
    with pytest.raises(ValueError, match="Formel"):
        app.logic.validate({"blocks": [{"id": "a", "type": "calc", "params": {"expr": "__import__('os')"}}]})
    with pytest.raises(ValueError, match="unbekannter Typ"):
        app.logic.validate({"blocks": [{"id": "a", "type": "nope"}]})


async def test_controller_applies_and_excludes_from_flex(app):
    sh = fake_dev("shelly", "switch")
    sh.cfg.switch.mode = "on"                       # automatische Regelung würde dauernd einschalten
    app.devices.append(sh)
    app.logic.save({"blocks": [{"id": "m", "type": "manualswitch", "params": {"on": False}},
                               {"id": "o", "type": "out_switch", "inputs": {"in": "blk:m"}, "params": {"device": "shelly"}}]})
    await app.ctrl.cycle()
    assert sh.driver.writes == [("switch", {"on": False})]
    assert not any(p.device.id == "shelly" for p in app.ctrl.flex.plans)
    app.logic.set_param("m", "on", True)
    await app.ctrl.cycle()
    assert sh.driver.writes[-1] == ("switch", {"on": True})
    app.logic.save({"blocks": []})                  # Logik entfernt → Vorgabe freigeben
    await app.ctrl.cycle()
    assert ("switch", None) in sh.driver.writes


async def test_api(app):
    app.devices.append(fake_dev("sh", "switch"))
    api = create_app(app)
    app.auth.create_user("admin", "geheim123", "admin")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        await c.post("/api/auth/login", json={"username": "admin", "password": "geheim123"}, headers=H)
        cat = (await c.get("/api/logic/catalog")).json()
        assert any(x["type"] == "surplus" for x in cat)
        src = (await c.get("/api/logic/sources")).json()
        assert any(s["source"] == "site:surplus_w" for s in src) and any(s["source"] == "time:hour" for s in src)
        r = await c.put("/api/logic", json={"blocks": [{"id": "a", "type": "manual", "params": {"value": 3}},
                                                      {"id": "v", "type": "out_value", "inputs": {"in": "blk:a"}}]}, headers=H)
        assert r.status_code == 200 and len(r.json()["blocks"]) == 2
        assert any(s["source"] == "logic:v" for s in app.modbus_server.sources())
        r = await c.post("/api/logic/a/param", json={"name": "value", "value": 7}, headers=H)
        assert r.json()["blocks"][0]["params"]["value"] == 7
        r = await c.put("/api/logic", json={"blocks": [{"id": "x", "type": "nope"}]}, headers=H)
        assert r.status_code == 400


def test_surplus_switch_starts_at_feed_in_threshold(app):
    """„Einschalten ab“ 2500 W bei 2000 W Verbrauch: ein erst ab der Schwelle, aus nach der Leistung des Verbrauchers."""
    app.devices.append(fake_dev("shelly", "switch"))
    blocks = [{"id": "ue", "type": "surplus", "inputs": {"surplus": "site:feed_in_w"},
               "params": {"power_w": 2000, "on_w": 2500, "on_delay_s": 0, "off_delay_s": 0, "min_on_s": 0, "min_off_s": 0}}]
    r = run(app, blocks, [(0, {"site:feed_in_w": 2300}), (10, {"site:feed_in_w": 2500}), (20, {"site:feed_in_w": 500}),
                          (30, {"site:feed_in_w": -300}), (40, {"site:feed_in_w": -500})])
    assert [v["blk:ue.out"] for v, _ in r] == [False, True, True, True, False]
    del blocks[0]["params"]["on_w"]                     # ohne Angabe wie bisher: Leistung des Verbrauchers
    blocks[0]["id"] = "u2"
    assert run(app, blocks, [(50, {"site:feed_in_w": 2100})])[0][0]["blk:u2.out"] is True


def test_feed_in_source_has_opposite_sign(app, monkeypatch):
    monkeypatch.setattr(app.modbus_server, "snapshot", lambda: {"site:grid_power": 1500.0}, raising=False)
    assert app.logic._env()["site:feed_in_w"] == -1500
    monkeypatch.setattr(app.modbus_server, "snapshot", lambda: {"site:grid_power": None}, raising=False)
    assert "site:feed_in_w" not in app.logic._env()


async def test_mode_can_be_taken_over_from_logic_and_back(app):
    app.devices.append(fake_dev("sh", "switch"))
    app.ctrl.logic = app.logic

    async def no_db(dev_id, mode):
        app.devices[-1].cfg.switch.mode = mode
    app.set_device_mode = no_db
    app.logic.save({"blocks": [{"id": "a", "type": "manual", "params": {"value": 1}},
                               {"id": "o", "type": "out_switch", "name": "Schalten", "inputs": {"in": "blk:a"}, "params": {"device": "sh"}}]})
    dev = lambda: next(d for d in app.ctrl.status()["devices"] if d["id"] == "sh")      # noqa: E731
    api = create_app(app)
    app.auth.create_user("admin", "geheim123", "admin")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        await c.post("/api/auth/login", json={"username": "admin", "password": "geheim123"}, headers=H)
        assert dev()["logic"] == {"name": "Schalten", "active": True}
        put = lambda body: c.put("/api/devices/sh/mode", json=body, headers=H)          # noqa: E731
        await put({"mode": "on"})                                   # ohne Übernahme behält die Logik Vorrang
        assert dev()["mode"] == "on" and dev()["logic"]["active"] and "sh" in app.logic.controlled
        await put({"mode": "pv", "take_over": True})
        assert dev()["mode"] == "pv" and not dev()["logic"]["active"] and "sh" not in app.logic.controlled
        assert (await put({"mode": "logic"})).status_code == 200 and app.logic.controlled == {"sh": "o"}
        app.logic.save({"blocks": []})
        assert dev()["logic"] is None and (await put({"mode": "logic"})).status_code == 400


# ---------------------------------------------------------------- Lastmanagement für logikgesteuerte Geräte
def _keep(d):
    """Der Test-Treiber liefert die gesetzten Werte beim Lesen wieder."""
    async def read():
        return dict(d.vals)
    d.vals = dict(d.state.values)
    d.driver.read = read
    return d


def _switched(app, *devs, on=True):
    app.devices.extend(_keep(d) for d in devs)
    blocks = [{"id": "m", "type": "manualswitch", "params": {"on": on}}]
    blocks += [{"id": f"o{d.id}", "type": "out_switch", "inputs": {"in": "blk:m"}, "params": {"device": d.id}} for d in devs]
    app.logic.save({"blocks": blocks})


def _meter(power, limit, role="grid"):
    d = Device(DeviceConfig(id="g", name="Zähler", driver="x", host="h", kind="meter",
                            meter={"role": role, "limit_w": limit}), FakeDriver("meter", []))
    d.state.online = True
    d.state.values = {"power": power}
    return _keep(d)


async def test_load_management_covers_logic_devices(app):
    sh, wb, hz = fake_dev("shelly", "switch"), fake_dev("wb", "wallbox"), fake_dev("hz", "heater")
    sh.cfg.switch.power_w, wb.state.values["status"] = 2000, 2
    m = _meter(4000, 10000)
    app.devices.append(m)
    _switched(app, sh, wb, hz)
    await app.ctrl.cycle()          # 4000 + 2000 + 4140 + 3000 > 10 kW: Schalter (niedrigste Priorität) zuerst, dann Heizstab
    assert sh.driver.writes == [("switch", {"on": False})]
    assert hz.driver.writes[-1][1]["watts"] == 1860
    assert wb.driver.writes[-1][1]["enabled"] is True
    assert "Zähler" in app.logic.notes["oshelly"] and "Lastabschaltung" in sh.flex["note"]
    assert not app.ctrl.flex.plans                  # weiter nicht in der Überschussverteilung
    m.vals["power"] = 0                     # wieder Platz: Schalter bleibt für die Mindestpause aus
    await app.ctrl.cycle()
    assert sh.driver.writes[-1] == ("switch", {"on": False}) and "Sperrzeit" in app.logic.notes["oshelly"]
    app.ctrl.flex_ctl.st("shelly").shed_until = 0
    await app.ctrl.cycle()
    assert sh.driver.writes[-1] == ("switch", {"on": True})
    assert hz.driver.writes[-1][1]["watts"] == 3000


async def test_load_management_respects_protected_switch_and_missing_input(app):
    prot, ohne = fake_dev("prot", "switch"), fake_dev("ohne", "switch")
    prot.cfg.switch.sheddable = False
    ohne.state.values = {"enabled": 1, "power": 1500}
    app.devices.append(_meter(9000, 8000))
    _switched(app, prot, ohne)
    cfg = app.logic.config()
    cfg["blocks"][2]["inputs"] = {}                 # kein Eingang: Gerät bleibt, wird bei Überlast aber abgeschaltet
    app.logic.save(cfg)
    await app.ctrl.cycle()
    assert prot.driver.writes == [("switch", {"on": True})]
    assert ohne.driver.writes == [("switch", {"on": False})]


async def test_import_limit_covers_logic_devices(app):
    from ems.control.flex import FlexController
    from ems.config import SiteConfig
    hz = fake_dev("hz", "heater")
    r = FlexController().compute([hz], {"grid_power": 3000}, SiteConfig(control_point_w=0), now=0, exclude={"hz"},
                                 import_limit_w=5000, logic=lambda res: {"hz": ("power", {"watts": 3000, "stage": 0})})
    assert not r.plans and r.logic_plans[0].params["watts"] == 2000 and r.logic_plans[0].shed


def test_staged_heater_is_really_reduced():
    from ems.control.flex import FlexController, Plan
    hz = fake_dev("hz", "heater")
    hz.cfg.heater.stages_w = [1000, 1000, 1000]
    p = Plan(hz, "power", {"watts": 3000, "stage": 3}, 3000, 3000, 3)
    FlexController()._shed([p], 500, "Test", 0)
    assert p.params == {"watts": 2000, "stage": 2} and p.planned_w == 2000


# ---------------------------------------------------------------- Zustand über Neustarts
def test_state_survives_restart(app):
    from ems.logic import LogicEngine
    blocks = [
        {"id": "sr", "type": "setreset", "inputs": {"set": "site:s"}},
        {"id": "tg", "type": "toggle", "inputs": {"in": "site:t"}},
        {"id": "rt", "type": "runtime", "inputs": {"in": 1}},
        {"id": "ct", "type": "counter", "inputs": {"in": 1000}},
        {"id": "ap", "type": "appliance", "inputs": {"surplus": 5000},
         "params": {"start_delay_s": 0, "run_min": 60, "latest": "23:59"}},
        {"id": "le", "type": "legionella", "inputs": {"temp": 40}, "params": {"start": "00:00"}},
        {"id": "nt", "type": "out_notify", "inputs": {"in": "site:s"}, "params": {"text": "Probe"}},
    ]
    import time
    t0 = time.monotonic()
    run(app, blocks, [(t0 - 1800, {"site:s": 1, "site:t": 1}), (t0, {"site:s": 1, "site:t": 1})])
    app.logic.state["le"]["last_ok"] -= 8 * 86400
    app.logic.save_state(t0, force=True)

    new = app.logic = LogicEngine(app)
    app._snap = {}                                    # erster Zyklus: Geräte noch nicht gelesen
    new.evaluate(now=t0 + 5)
    app._snap = {"site:s": 0, "site:t": 1}            # Eingang steht noch an: kein neuer Impuls
    new.evaluate(now=t0 + 10)
    v = new.values
    assert v["blk:sr.out"] is True and v["blk:tg.out"] is True
    assert v["blk:rt.total_h"] == pytest.approx(0.5, abs=0.01) and v["blk:ct.total"] == pytest.approx(0.5, abs=0.01)
    assert v["blk:ap.out"] is True and "läuft noch" in new.notes["ap"] and "60" not in new.notes["ap"]
    assert v["blk:le.out"] is True and v["blk:le.days"] == pytest.approx(8, abs=0.1)
    app._snap = {"site:s": 1, "site:t": 1}
    new.save({"blocks": [{"id": "sr", "type": "runtime", "inputs": {"in": 0}}]})     # Kennung neu vergeben
    new.evaluate(now=t0 + 20)
    assert new.values["blk:sr.total_h"] == 0


def test_state_is_written_sparingly(app, monkeypatch):
    calls = []
    orig = app.db.set_meta
    monkeypatch.setattr(app.db, "set_meta", lambda k, v: (calls.append(k), orig(k, v)))
    run(app, [{"id": "ct", "type": "counter", "inputs": {"in": 1000}},
              {"id": "sr", "type": "setreset", "inputs": {"set": "site:s"}}],
        [(i * 2, {"site:s": int(i >= 40)}) for i in range(60)])
    assert calls.count("logic_state") == 3            # Start, nach 60 s, Umschalten bei 80 s


def test_damaged_state_is_ignored(app):
    from ems.logic import LogicEngine
    app.logic.save({"blocks": [{"id": "sr", "type": "setreset"}]})
    for bad in ("kaputt", "[]", '{"blocks": {"sr": 5}}', '{"blocks": 7}'):
        app.db.set_meta("logic_state", bad)
        assert LogicEngine(app).state.get("sr") is None
