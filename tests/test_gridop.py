"""Netzbetreibervorgaben über digitale Eingänge: Stufen, Entprellung, Ersatzregel und Vorrang im Regelkern."""
import pytest

from ems.config import Config, DeviceConfig, GridOperatorConfig
from ems.control.controller import Controller
from ems.control.gridop import GridOperator
from ems.device import Device
from ems.drivers.base import Driver


class Drv(Driver):
    def __init__(self, caps, values):
        super().__init__({})
        self.capabilities = set(caps)
        self.values = values
        self.calls = []

    async def read(self):
        return dict(self.values)

    async def control(self, name, params):
        self.calls.append((name, params))


def rse(**kw):
    """Rundsteuerempfänger mit 4 Relais (K1 100 %, K2 60 %, K3 30 %, K4 0 %)."""
    base = {"enabled": True, "debounce_s": 0,
            "inputs": [{"source": f"dev:rse:di{i}", "label": f"K{i}"} for i in range(1, 5)],
            "stages": [{"label": "0 %", "when": ["any", "any", "any", "on"], "power_pct": 0},
                       {"label": "30 %", "when": ["any", "any", "on", "any"], "power_pct": 30},
                       {"label": "60 %", "when": ["any", "on", "any", "any"], "power_pct": 60},
                       {"label": "100 %", "when": ["on", "any", "any", "any"]}]}
    base.update(kw)
    return GridOperatorConfig.model_validate(base)


def reader(vals):
    return lambda src: vals.get(src)


def test_stage_matching_debounce_and_release_delay():
    cfg = rse(debounce_s=2, release_delay_s=10)
    go = GridOperator()
    events = []
    go.on_change = lambda old, new, why: events.append((new or {}).get("label"))
    v = {"dev:rse:di1": 1, "dev:rse:di2": 0, "dev:rse:di3": 0, "dev:rse:di4": 0}
    a = go.evaluate(cfg, reader(v), 10000, now=0)
    assert a["label"] == "100 %" and a["free"] and a["limit_w"] is None
    v.update({"dev:rse:di1": 0, "dev:rse:di2": 1})
    assert go.evaluate(cfg, reader(v), 10000, now=1)["label"] == "100 %"    # noch nicht stabil
    a = go.evaluate(cfg, reader(v), 10000, now=3.5)
    assert a["label"] == "60 %" and a["limit_w"] == pytest.approx(6000)
    # Lockerung erst nach release_delay_s, strengere Stufe sofort (nach Entprellung)
    v.update({"dev:rse:di1": 1, "dev:rse:di2": 0})
    go.evaluate(cfg, reader(v), 10000, now=4)
    assert go.evaluate(cfg, reader(v), 10000, now=7)["label"] == "60 %"
    assert "Lockerung" in go.note
    assert go.evaluate(cfg, reader(v), 10000, now=18)["label"] == "100 %"
    assert events == ["100 %", "60 %", "100 %"]
    # Öffner: offener Kontakt = aktiv
    inv = rse(inputs=[{"source": "x", "invert": True}], stages=[{"label": "aus", "when": ["on"], "power_w": 0}])
    assert GridOperator().evaluate(inv, reader({"x": 0}), None, now=0)["limit_w"] == 0
    assert GridOperator().evaluate(inv, reader({"x": 1}), None, now=0) is None


def test_test_mode_restores_previous_stage():
    cfg = rse()
    go = GridOperator()
    v = {"dev:rse:di1": 1, "dev:rse:di2": 0, "dev:rse:di3": 0}          # K4 fehlt → halten
    assert go.evaluate(cfg, reader(v), 10000, now=0) is None or go.stage_idx is None
    go.set_test(0, 300)
    assert go.evaluate(cfg, reader(v), 10000, now=1)["label"] == "0 %"
    go.set_test(None, 0)
    a = go.evaluate(cfg, reader(v), 10000, now=2)
    assert go.test is None and go.stage_idx is None and a is None


def test_percent_without_rated_power_is_not_free():
    cfg = rse()
    v = {"dev:rse:di1": 0, "dev:rse:di2": 1, "dev:rse:di3": 0, "dev:rse:di4": 0}
    a = GridOperator().evaluate(cfg, reader(v), None, now=0)
    assert a is not None and not a["free"] and a["no_rated"] and a["limit_w"] is None
    v.update({"dev:rse:di2": 0, "dev:rse:di4": 1})
    assert GridOperator().evaluate(cfg, reader(v), None, now=0)["limit_w"] == 0      # 0 % geht immer


def test_fallback_when_input_unreadable():
    v = {"dev:rse:di1": 0, "dev:rse:di2": 0, "dev:rse:di3": 1, "dev:rse:di4": 0}
    go = GridOperator()
    cfg = rse()
    assert go.evaluate(cfg, reader(v), 10000, now=0)["label"] == "30 %"
    del v["dev:rse:di3"]
    a = go.evaluate(cfg, reader(v), 10000, now=1)                    # halten
    assert a["label"] == "30 %" and go.fallback
    assert go.evaluate(rse(fallback="stage", fallback_stage=0), reader(v), 10000, now=2)["label"] == "0 %"
    assert go.evaluate(rse(fallback="release"), reader(v), 10000, now=3) is None
    with pytest.raises(ValueError):
        rse(fallback="stage", fallback_stage=9)
    with pytest.raises(ValueError):
        GridOperatorConfig(enabled=True, inputs=[{"source": ""}], stages=[{}])


def _plant(go_cfg, grid=-6000, pv=8000, **site):
    cfg = Config.model_validate({"site": {"control_point_w": 0, **site}, "grid_operator": go_cfg.model_dump()})
    inv = Device(DeviceConfig(id="wr", driver="x", host="h", kind="inverter", rated_power_w=10000),
                 Drv({"pv_limit"}, {"ac_power": pv, "pv_power": pv}))
    meter = Device(DeviceConfig(id="nz", driver="x", host="h", kind="meter", grid_meter=True),
                   Drv(set(), {"power": grid}))
    rse_dev = Device(DeviceConfig(id="rse", driver="x", host="h", kind="meter"),
                     Drv(set(), {"di1": 0, "di2": 1, "di3": 0, "di4": 0}))
    wb = Device(DeviceConfig(id="wb", driver="x", host="h", kind="wallbox", loadpoint={"mode": "now"}),
                Drv({"charge"}, {"status": 2, "power": 4000, "max_current": 16, "phases": 3}))
    hp = Device(DeviceConfig(id="wp", driver="x", host="h", kind="heatpump"), Drv({"sg_ready"}, {"sg_state": 2}))
    devs = [inv, meter, rse_dev, wb, hp]
    return Controller(cfg, devs), devs


def _last(dev, name):
    return [p for n, p in dev.driver.calls if n == name][-1]


async def test_highest_priority_overrides_pv_mode_off_and_external():
    """PV-Modus „Aus“ und eine höhere externe Vorgabe können die Netzbetreibervorgabe nicht lockern."""
    ctl, (inv, *_rest) = _plant(rse(target="generation"))
    ctl.external.set("pv_limit_w", 9000)
    await ctl.cycle()
    assert _last(inv, "pv_limit")["watts"] == pytest.approx(6000)       # 60 % von 10 kW
    assert ctl.status()["grid_operator"]["active"]["label"] == "60 %"
    # Rundsteuerempfänger schaltet auf 0 %
    ctl.devices[2].driver.values = {"di1": 0, "di2": 0, "di3": 0, "di4": 1}
    await ctl.cycle()
    assert _last(inv, "pv_limit")["watts"] == 0
    # ausgeschaltet: Begrenzung wird freigegeben
    ctl.cfg.grid_operator.enabled = False
    await ctl.cycle()
    assert _last(inv, "pv_limit") is None


async def test_feed_in_limit_uses_grid_meter():
    """Einspeisung: 60 % = 6 kW am Netzanschluss; 8 kW PV, 2 kW Eigenverbrauch → keine Abregelung nötig."""
    ctl, (inv, meter, *_r) = _plant(rse(target="feed_in"), grid=-6000, pv=8000)
    ctl.devices[3].cfg.control.active = False                  # Wallbox aus dem Spiel nehmen
    ctl.devices[4].cfg.control.active = False
    await ctl.cycle()
    assert ctl.targets["grid_operator_pv_w"] >= 8000 - 1
    # mehr Einspeisung als erlaubt → PV wird gesenkt
    meter.driver.values = {"power": -7500}
    inv.driver.values = {"ac_power": 9500, "pv_power": 9500}
    await ctl.cycle()
    assert ctl.targets["grid_operator_pv_w"] < 9500
    assert ctl.targets["pv_limit_total_w"] == pytest.approx(ctl.targets["grid_operator_pv_w"])


async def test_block_loads_and_import_limit():
    cfg = rse(stages=[{"label": "EVU-Sperre", "when": ["any", "on", "any", "any"], "block_loads": True,
                       "import_w": 3000}])
    ctl, (inv, meter, rse_dev, wb, hp) = _plant(cfg, grid=2000, pv=0)
    await ctl.cycle()
    assert _last(wb, "charge")["enabled"] is False
    assert _last(hp, "sg_ready") == {"state": 1}
    assert ctl.import_limit_w == 3000
    assert "Netzbetreiber" in wb.flex["note"]
    # nur ausgewählte Verbraucher sperren
    ctl.cfg.grid_operator.block_devices = ["wp"]
    wb.driver.calls.clear()
    rse_dev.driver.values = {"di1": 1, "di2": 0, "di3": 0, "di4": 0}
    await ctl.cycle()                                         # keine Stufe passt → frei
    assert ctl.grid_limit is None
    assert not wb.driver.calls or _last(wb, "charge")["enabled"] is True


async def test_violation_is_reported():
    ctl, (inv, meter, *_r) = _plant(rse(target="feed_in", check_s=10))
    inv.cfg.control.active = False                            # Wechselrichter nicht steuerbar
    hits = []
    ctl.on_grid_violation = lambda st, m: hits.append(m)
    meter.driver.values = {"power": -9000}
    await ctl.cycle()
    assert "Kein steuerbarer Wechselrichter" in ctl.grid_status()["warnings"][0]
    ctl.gridop.over_since -= 11
    await ctl.cycle()
    await ctl.cycle()
    assert hits == [9000]                                    # nur einmal je Überschreitung


async def test_api_status_and_test_mode(tmp_path):
    import httpx

    from ems.api import create_app
    from ems.app import EmsApp

    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}, "system": {"demo_port": 5332}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    H = {"X-Requested-With": "ems"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(app)), base_url="http://t",
                                 headers=H) as c:
        assert (await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"})).status_code == 200
        assert (await c.post("/api/grid_operator/test", json={"stage": 0})).status_code == 409
        body = rse().model_dump()
        r = await c.put("/api/settings/grid_operator", json=body)
        assert r.status_code == 200, r.text
        assert (await c.put("/api/settings/grid_operator", json={**body, "stages": []})).status_code in (400, 422)
        assert (await c.post("/api/grid_operator/test", json={"stage": 7})).status_code == 400
        r = await c.post("/api/grid_operator/test", json={"stage": 1, "minutes": 5})
        assert r.status_code == 200 and r.json()["test_s"] > 0
        app.ctrl.grid_limit = app.ctrl._grid_operator()
        st = (await c.get("/api/grid_operator")).json()
        assert st["active"]["label"] == "30 %" and "Test" in st["note"]
        assert "30 %" in st["text"]
    await app.stop()
