"""Home-Assistant-Anbindung über MQTT: Discovery, Zustände, Befehle (ohne Broker, mit Ersatz-Client)."""
import asyncio
import json

import pytest

from ems.app import EmsApp
from ems.config import Config
from ems.mqtt import discovery, device_state, site_state

PORT = 5312


class FakeClient:
    def __init__(self):
        self.sent: list[tuple[str, str, bool]] = []

    async def publish(self, topic, payload, retain=False):
        self.sent.append((topic, payload, retain))


@pytest.fixture
async def ems(tmp_path):
    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3},
           "system": {"demo": True, "demo_port": PORT}, "external": {"timeout_s": 0.5}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    for _ in range(50):
        if all(d.state.online for d in app.devices) and len(app.devices) == 6:
            break
        await asyncio.sleep(0.2)
    await asyncio.sleep(1.0)
    yield app
    await app.stop()


async def test_discovery_entities(ems):
    cfgs = discovery(ems, "test")
    uids = [c["unique_id"] for c in cfgs.values()]
    assert len(uids) == len(set(uids))
    assert all(t.startswith("homeassistant/") and t.endswith("/config") for t in cfgs)
    by_uid = {c["unique_id"]: c for c in cfgs.values()}
    grid = by_uid["ems_test_site_grid_power"]
    assert grid["unit_of_measurement"] == "W" and grid["device_class"] == "power"
    imp = by_uid["ems_test_site_energy_grid_import"]
    assert imp["state_class"] == "total_increasing" and imp["unit_of_measurement"] == "kWh"
    wb = next(d for d in ems.devices if d.kind == "wallbox")
    sel = by_uid[f"ems_test_{wb.series_id}_mode"]
    assert sel["options"] == ["Aus", "PV", "Min+PV", "Sofort"]
    assert sel["command_topic"] == f"ems/ha/device/{wb.id}/mode"
    heater = next(d for d in ems.devices if d.kind == "heater")
    assert f"ems_test_{heater.series_id}_temperature" in by_uid          # Temperatur des Heizstabs
    assert by_uid[f"ems_test_{heater.series_id}_temperature"]["device_class"] == "temperature"
    # Zustände passen zu den Templates
    st = site_state(ems)
    assert st["modes"]["pv_mode"] in ("Aus", "Einspeisebegrenzung", "Feste Grenze", "Externe Vorgabe")
    assert set(st["energy"]) >= {"grid_import", "grid_export", "pv"}
    ds = device_state(ems, wb)
    assert ds["mode"] in ("Aus", "PV", "Min+PV", "Sofort") and "power" in ds["values"]
    json.dumps(st), json.dumps(ds)


async def test_commands_from_home_assistant(ems):
    br = ems.mqtt
    wb = next(d for d in ems.devices if d.kind == "wallbox")
    await br.handle(f"ems/ha/device/{wb.id}/mode", "Sofort")
    wb = next(d for d in ems.devices if d.kind == "wallbox")
    assert wb.cfg.loadpoint.mode == "now"
    assert ems.db.get_device(wb.id)["config"]["loadpoint"]["mode"] == "now"   # gespeichert

    await br.handle("ems/ha/set/mode/battery_mode", "Externe Vorgabe")
    await br.handle("ems/ha/set/battery_power_w", "1500")
    assert ems.cfg.battery_control.mode == "external"
    assert ems.db.get_settings()["battery_control"]["mode"] == "external"
    await asyncio.sleep(0.8)                         # länger als external.timeout_s
    assert ems.ctrl.external.get("battery_power_w", ems.cfg.external.timeout_s) == 1500   # aus HA: bleibt
    assert site_state(ems)["external"]["battery_power_w"] == 1500

    await br.handle("ems/set/pv_limit_w", "3000")    # klassisches Topic: verfällt
    await asyncio.sleep(0.8)
    assert ems.ctrl.external.get("pv_limit_w", ems.cfg.external.timeout_s) is None

    await br.handle("ems/ha/set/mode/pv_mode", "Quatsch")       # ungültig -> ignoriert
    assert ems.cfg.pv_control.mode != "Quatsch"
    await br.handle("ems/ha/set/mode/pv_fixed_limit_w", "6000")
    assert ems.cfg.pv_control.fixed_limit_w == 6000
    await br.handle("ems/ha/cmd/clear_external", "1")
    assert ems.ctrl.external.to_dict(0) == {}


async def test_discovery_removes_deleted_devices(ems):
    br, fc = ems.mqtt, FakeClient()
    await br._publish_discovery(fc)
    first = {t for t, p, r in fc.sent if p}
    assert first and all(r for _, _, r in fc.sent)
    heater = next(d for d in ems.devices if d.kind == "heater")
    fc.sent.clear()
    await br._publish_discovery(fc)
    assert fc.sent == []                             # unverändert: nichts senden
    await ems.delete_device(heater.id)
    await br._publish_discovery(fc)
    removed = {t for t, p, _ in fc.sent if p == ""}
    assert removed and all(heater.series_id in t for t in removed)
    assert set(json.loads(ems.db.get_meta("ha_topics"))) == first - removed
