"""Netzanschlusskonzept: Einspeisegrenze als Scheinleistung, sichere Grenze beim Beenden, Rückfallzeit und NAK-Prüfung."""
from datetime import date

import pytest

from ems import nak
from ems.config import Config, DeviceConfig
from ems.control.controller import Controller
from ems.device import Device
from ems.drivers.base import Driver
from ems.drivers.sunspec import SunSpecDriver


class Drv(Driver):
    def __init__(self, caps, values, revert=None):
        super().__init__({})
        self.capabilities = set(caps)
        self.values = values
        self.calls = []
        self.revert = revert

    async def read(self):
        return dict(self.values)

    async def control(self, name, params):
        self.calls.append((name, params))

    def limit_revert_s(self):
        return self.revert


def _plant(grid=-15000, pv=20000, q=None, revert=None, **cfg):
    c = Config.model_validate({"site": {"control_point_w": 0, "max_export_w": 18000, **cfg.pop("site", {})},
                               "pv_control": {"mode": "export_limit", "gain": 1.0, "ramp_up_w": 0,
                                              **cfg.pop("pv_control", {})}, **cfg})
    inv = Device(DeviceConfig(id="wr", name="WR", driver="x", host="h", kind="inverter", rated_power_w=30000),
                 Drv({"pv_limit"}, {"ac_power": pv, "pv_power": pv}, revert))
    mv = {"power": grid, **({"reactive_power": q} if q is not None else {})}
    meter = Device(DeviceConfig(id="nz", driver="x", host="h", kind="meter", grid_meter=True), Drv(set(), mv))
    return Controller(c, [inv, meter]), inv


def _pv(dev):
    return [p for n, p in dev.driver.calls if n == "pv_limit"][-1]


async def test_export_limit_as_apparent_power():
    # Wirkleistung: 15 kW Einspeisung bei 20 kW PV → Grenze 18 kW erlaubt 3 kW mehr
    ctl, inv = _plant()
    await ctl.cycle()
    assert _pv(inv)["watts"] == pytest.approx(23000)
    # Scheinleistung mit gemessener Blindleistung 7,8 kvar: P ≤ √(18² − 7,8²) ≈ 16,22 kW
    ctl, inv = _plant(q=-7800, site={"export_limit_va": True})
    await ctl.cycle()
    assert ctl.site["grid_reactive_power"] == -7800
    assert ctl.export_p_limit(18000) == pytest.approx((18000 ** 2 - 7800 ** 2) ** 0.5)
    assert _pv(inv)["watts"] == pytest.approx(20000 + (16222.2 - 15000), abs=2)
    # ohne Blindleistungsmessung: cos φ 0,9 → 16,2 kW
    ctl, inv = _plant(site={"export_limit_va": True})
    await ctl.cycle()
    assert ctl.export_p_limit(18000) == pytest.approx(16200)


async def test_stop_sets_failsafe_limit_instead_of_release():
    ctl, inv = _plant(pv_control={"stop_action": "failsafe"}, site={"export_limit_va": True})
    await ctl.cycle()
    await ctl.stop()
    assert _pv(inv)["watts"] == pytest.approx(16200)          # Einspeisegrenze (kVA · cos φ) als Erzeugungsgrenze
    ctl, inv = _plant()
    await ctl.cycle()
    await ctl.stop()
    assert _pv(inv) is None                                   # Standard: freigeben


def test_sunspec_revert_zero_means_hold():
    assert SunSpecDriver(None, 1, {}).limit_revert_s() == 300
    assert SunSpecDriver(None, 1, {"revert_timeout_s": 0}).limit_revert_s() == 0
    assert SunSpecDriver(None, 1, {"revert_timeout_s": "120"}).limit_revert_s() == 120


def _by_key(res):
    return {i["key"]: i for i in res["items"]}


async def test_nak_check():
    base = {"nak": {"enabled": True, "valid_until": "2027-08-13", "max_capacity_kva": 30, "contract_kva": 18}}
    # nichts eingerichtet
    c = Config.model_validate({"site": {"max_export_w": None}, **base})
    ctl, _ = _plant(site={"max_export_w": None}, pv_control={"mode": "off"}, **base)
    r = _by_key(nak.check(ctl.cfg, ctl, today=date(2027, 7, 1)))
    assert r["valid"]["state"] == "warn" and r["export"]["state"] == "err" and r["export"]["fix"] == "export"
    assert r["gridop"]["state"] == "err" and r["inverter"]["state"] == "todo" and r["docs"]["state"] == "todo"
    assert c.nak.contract_unit == "kVA"
    # Einspeisegrenze übernehmen → Scheinleistung, sichere Grenze beim Beenden
    new = nak.apply_export(ctl.cfg, ctl.cfg.nak)
    assert new["site"]["max_export_w"] == 18000 and new["site"]["export_limit_va"]
    assert new["pv_control"]["mode"] == "export_limit" and new["pv_control"]["stop_action"] == "failsafe"
    # eingerichtet, Wechselrichter hebt Grenze nach 300 s auf
    ctl, _ = _plant(revert=300, site={"export_limit_va": True}, pv_control={"stop_action": "failsafe"},
                    grid_operator={"enabled": True, "inputs": [{"source": "dev:nz:relay"}],
                                   "stages": [{"label": "0 %", "when": ["on"], "power_pct": 0}]}, **base)
    await ctl.cycle()
    r = _by_key(nak.check(ctl.cfg, ctl, today=date(2026, 12, 22)))
    assert r["valid"]["state"] == "ok" and r["capacity"]["state"] == "ok" and r["export"]["state"] == "ok"
    assert "cos φ" in r["export"]["text"]
    assert r["failsafe"]["state"] == "warn" and "nach 300 s" in r["failsafe"]["text"]
    assert r["gridop"]["state"] == "ok" and "netzneutral" in r["gridop"]["text"]
    assert r["meter"]["state"] == "ok"
    # Begrenzung im Wechselrichter bestätigt → Ausfall des EMS abgedeckt
    ctl.cfg.nak.inverter_limit = True
    assert _by_key(nak.check(ctl.cfg, ctl))["failsafe"]["state"] == "ok"
    # Wechselrichter größer als die Maximalkapazität
    ctl.cfg.nak.max_capacity_kva = 20
    assert _by_key(nak.check(ctl.cfg, ctl))["capacity"]["state"] == "err"
    # Altanlage: Maximalkapazität = netzwirksame Leistung, kein Kontakt verlangt
    ctl.cfg.nak.max_capacity_kva, ctl.cfg.nak.contract_kva, ctl.cfg.nak.relay_required = 30, 30, False
    ctl.cfg.grid_operator.enabled = False
    r = _by_key(nak.check(ctl.cfg, ctl))
    assert r["export"]["state"] == "ok" and "keine Einspeisebegrenzung" in r["export"]["text"]
    assert r["gridop"]["state"] == "info" and "failsafe" not in r


async def test_nak_api(tmp_path):
    import httpx

    from ems.api import create_app
    from ems.app import EmsApp

    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}, "system": {"demo_port": 5333}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(app)), base_url="http://t",
                                 headers={"X-Requested-With": "ems"}) as c:
        assert (await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"})).status_code == 200
        body = {"enabled": True, "contract_kva": 18, "max_capacity_kva": 30, "docs": {"schema": True, "x": True},
                "curves": {"qu_ua": 92, "foo": 1}}
        r = await c.put("/api/settings/nak", json=body)
        assert r.status_code == 200 and r.json()["docs"] == {"schema": True} and r.json()["curves"] == {"qu_ua": 92.0}
        st = (await c.get("/api/nak")).json()
        assert st["check"]["state"] == "err" and "schema" in st["docs"]
        r = await c.post("/api/nak/apply", json={"what": "export"})
        assert r.status_code == 200, r.text
        assert app.cfg.site.max_export_w == 18000 and app.cfg.pv_control.mode == "export_limit"
        assert app.cfg.site.export_limit_va and app.cfg.pv_control.stop_action == "failsafe"
        assert (await c.post("/api/nak/apply", json={"what": "?"})).status_code == 400
        assert (await c.post("/api/nak/apply", json={"what": "failsafe"})).status_code == 200
    await app.stop()


async def test_nak_check_flags_meter_loss_settings():
    from ems import nak as nakmod
    base = {"nak": {"enabled": True, "max_capacity_kva": 30, "contract_kva": 18}}

    def meter(**pv):
        ctl, _ = _plant(site={"export_limit_va": True}, pv_control=pv, **base)
        return next(i for i in nakmod.check(ctl.cfg, ctl)["items"] if i["key"] == "meter")
    assert meter()["state"] == "ok"
    assert meter(meter_loss_action="hold")["state"] == "warn" and meter(meter_loss_wait_s=30)["state"] == "warn"
    ctl, _ = _plant(pv_control={"meter_loss_action": "hold", "meter_loss_wait_s": 30}, **base)
    new = nakmod.apply_export(ctl.cfg, ctl.cfg.nak)["pv_control"]
    assert new["meter_loss_action"] == "limit" and new["meter_loss_wait_s"] == 0
