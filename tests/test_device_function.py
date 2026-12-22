"""Funktion im EMS: Nur-Monitoring-Geräte zählen nicht im Energiefluss und werden nicht geregelt."""
import pytest

from ems.config import Config, DeviceConfig
from ems.control.controller import Controller
from ems.device import Device
from tests.test_nak import Drv


def _dev(id, kind, values, caps=(), **cfg):
    return Device(DeviceConfig(id=id, name=id.upper(), driver="x", host="h", kind=kind, **cfg), Drv(set(caps), values))


def _plant(**inv_cfg):
    cfg = Config.model_validate({"site": {"control_point_w": 0, "max_export_w": 3000},
                                 "pv_control": {"mode": "export_limit", "gain": 1.0, "ramp_up_w": 0}})
    ext = _dev("s1", "ems", {"pv_power": 9000, "ac_power": 9000, "battery_power": 1000, "battery_soc": 50})
    inv1 = _dev("wr1", "inverter", {"ac_power": 5000, "pv_power": 5000}, ("pv_limit",), **inv_cfg)
    inv2 = _dev("wr2", "inverter", {"ac_power": 4000, "pv_power": 4000}, ("pv_limit",), **inv_cfg)
    meter = _dev("nz", "meter", {"power": -5000}, grid_meter=True)
    return Controller(cfg, [ext, inv1, inv2, meter]), ext, inv1, inv2


async def test_double_counting_warning_and_monitor():
    ctl, ext, inv1, _ = _plant()
    await ctl.cycle()
    assert ctl.site["pv_power"] == 18000                       # doppelt: Fremd-EMS + Wechselrichter
    assert "doppelt" in ctl.status()["flow_warnings"][0]
    # Wechselrichter nur zum Monitoring: Erzeugung nur aus dem Fremd-EMS, keine Regelung der Wechselrichter
    ctl, ext, inv1, inv2 = _plant(function="monitor")
    await ctl.cycle()
    assert ctl.site["pv_power"] == 9000 and ctl.site["load_power"] == -5000 + 9000
    assert ctl.status()["flow_warnings"] == []
    assert not inv1.can_limit_pv and not [c for c in inv1.driver.calls if c[0] == "pv_limit"]
    assert ctl.site["devices_online"] == 4                     # gelesen werden weiterhin alle
    assert {d["id"]: d["function"] for d in ctl.status()["devices"]}["wr1"] == "monitor"


async def test_exclude_pv_of_external_ems_keeps_battery():
    ctl, ext, inv1, _ = _plant()
    ext.cfg.flow_pv = False
    await ctl.cycle()
    assert ctl.site["pv_power"] == 9000 and ctl.site["battery_power"] == 1000 and ctl.site["battery_soc"] == 50
    assert ctl.status()["flow_warnings"] == []
    assert [c for c in inv1.driver.calls if c[0] == "pv_limit"]   # Wechselrichter werden geregelt
    ext.cfg.flow_battery = False
    await ctl.cycle()
    assert ctl.site["battery_power"] is None


async def test_monitor_meter_is_not_grid_meter():
    cfg = Config()
    a = _dev("nz", "meter", {"power": 1200}, grid_meter=True)
    b = _dev("nz2", "meter", {"power": 900}, grid_meter=True, function="monitor")
    ctl = Controller(cfg, [a, b])
    await ctl.cycle()
    assert ctl.site["grid_power"] == pytest.approx(1200)


async def test_api_device_function(tmp_path):
    import httpx

    from ems.api import create_app
    from ems.app import EmsApp
    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}, "system": {"demo_port": 5335}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(app)), base_url="http://t",
                                 headers={"X-Requested-With": "ems"}) as c:
        await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"})
        r = await c.post("/api/devices", json={"config": {"id": "wr", "driver": "sunspec", "host": "192.0.2.1", "kind": "inverter"}})
        did = r.json()["id"]
        assert (await c.put(f"/api/devices/{did}/function", json={"function": "monitor"})).status_code == 200
        d = (await c.get(f"/api/devices/{did}")).json()
        assert d["config"]["function"] == "monitor"
        assert (await c.put(f"/api/devices/{did}/function", json={"function": "xyz"})).status_code == 422
    await app.stop()


async def test_energy_balance_warning():
    """Fehlende Erzeugung: Speicher lädt mehr als PV bei Einspeisung → Hinweis statt stiller 0-W-Anzeige."""
    cfg = Config()
    ext = _dev("s1", "ems", {"pv_power": 12000, "ac_power": -1500, "battery_power": 13500, "battery_soc": 30})
    meter = _dev("nz", "meter", {"power": -200}, grid_meter=True)
    ctl = Controller(cfg, [ext, meter])
    await ctl.cycle()
    assert ctl.site["load_power"] < 0
    assert any("Energiebilanz" in w for w in ctl.status()["flow_warnings"])


async def test_inverter_missing_in_external_pv_sum(tmp_path):
    """Wechselrichter, der in der PV-Summe des Fremd-EMS fehlt: zählt zusätzlich, keine Doppelzählungs-Warnung."""
    ctl, ext, inv1, inv2 = _plant()
    inv2.cfg.function = "monitor"
    ext.cfg.pv_excludes = ["wr1"]
    await ctl.cycle()
    assert ctl.site["pv_power"] == 9000 + 5000 and ctl.status()["flow_warnings"] == []
    inv2.cfg.function = "flow"                                  # nicht angekreuzt: weiterhin Warnung, nur für WR2
    w = ctl.flow_warnings()
    assert len(w) == 1 and "WR2" in w[0] and "WR1" not in w[0]
    inv1.cfg.function = inv2.cfg.function = "monitor"
    w = ctl.flow_warnings()
    assert any("fehlt im Energiefluss" in x and "WR1" in x for x in w) and not any("doppelt" in x for x in w)


async def test_pv_excludes_follow_replace_and_delete(tmp_path):
    from ems.app import EmsApp
    raw = {"database": str(tmp_path / "ems.db"), "system": {"demo_port": 5338}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    try:
        inv = {"driver": "sunspec", "host": "192.0.2.1", "kind": "inverter"}
        a = await app.add_device(inv)
        s1 = await app.add_device({"driver": "smart1_local", "host": "192.0.2.2", "pv_excludes": [a]})
        b = await app.add_device(inv, replace_id=a)
        assert app.db.get_device(s1)["config"]["pv_excludes"] == [b] == app._runtime(s1).cfg.pv_excludes
        await app.delete_device(b)
        assert app.db.get_device(s1)["config"]["pv_excludes"] == [] == app._runtime(s1).cfg.pv_excludes
    finally:
        await app.stop()
