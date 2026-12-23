"""Pflichtangaben: ohne sie wird die Regelung eines Geräts nicht freigegeben."""
import pytest

from ems import required
from ems.config import DeviceConfig
from ems.drivers import catalog, create_driver
from ems.modbus import ConnectionPool
from tests.test_app import H, client, ems, login_admin  # noqa: F401


def lack(values=None, **cfg):
    dc = DeviceConfig.model_validate({"id": "a", "host": "192.0.2.1", **cfg})
    return [m["path"] for m in required.missing(dc, create_driver(dc, ConnectionPool()), values)]


@pytest.mark.parametrize("driver", ["solinteg_gen2", "solinteg_gen3", "solinteg_hybrid"])
def test_solinteg_needs_charge_and_discharge_power(driver):
    assert lack(driver=driver) == ["battery.max_charge_w", "battery.max_discharge_w"]
    assert lack(driver=driver, battery={"max_charge_w": 5000}) == ["battery.max_discharge_w"]
    assert lack(driver=driver, battery={"max_charge_w": 5000, "max_discharge_w": 0}) == ["battery.max_discharge_w"]
    assert lack(driver=driver, battery={"max_charge_w": 5000, "max_discharge_w": 5000}) == []
    # die Nennleistung des Wechselrichters ersetzt die Speicherleistung nicht
    assert lack(driver=driver, rated_power_w=10000) == ["battery.max_charge_w", "battery.max_discharge_w"]
    assert lack(driver=driver, control={"battery": False}) == []


def test_values_from_device_profile_or_option():
    assert lack(driver="sigenergy") == ["battery.max_charge_w", "battery.max_discharge_w"]      # noch nie gelesen
    assert lack({"max_charge_w": 8000, "max_discharge_w": 8000}, driver="sigenergy") == []
    assert lack(driver="marstek_venus_e") == []                                                  # fest im Profil
    assert lack(driver="ferroamp_energyhub") == ["options.max_charge_power_w", "options.max_discharge_power_w"]
    assert lack(driver="ferroamp_energyhub", options={"max_charge_power_w": 6000, "max_discharge_power_w": 6000}) == []
    assert lack(driver="sungrow_inverter") == ["rated_power_w"]
    assert lack(driver="sungrow_inverter", rated_power_w=10000) == []
    assert lack(driver="eastron_sdm630") == []


def test_catalog_names_what_the_device_supplies():
    c = {e["id"]: e for e in catalog()}
    assert c["solinteg_gen2"]["supplies"] == [] and c["solinteg_hybrid"]["supplies"] == []
    assert c["sigenergy"]["supplies"] == ["rated_power", "max_charge_w", "max_discharge_w"]
    assert all(isinstance(e.get("supplies", []), list) for e in c.values())
    assert c["ferroamp_energyhub"]["params"]["max_charge_power_w"]["required"] is True


async def test_control_blocked_until_complete(client, ems):  # noqa: F811
    await login_admin(client)
    cfg = {"name": "Hybrid", "driver": "solinteg_hybrid", "host": "127.0.0.9", "kind": "hybrid"}
    dev = (await client.post("/api/devices", json={"config": cfg}, headers=H)).json()["id"]
    url = f"/api/devices/{dev}"

    def conf():
        return ems.db.get_device(dev)["config"]
    r = await client.put(f"{url}/control", json={"active": True}, headers=H)
    assert r.status_code == 400 and "Max. Ladeleistung, Max. Entladeleistung" in r.json()["detail"]
    assert conf()["control"]["active"] is False
    # auch über „Bearbeiten“ nicht zu umgehen; ohne Freigabe bleibt es speicherbar und zählt im Energiefluss
    assert (await client.put(url, json={"config": {**conf(), "control": {"active": True}}}, headers=H)).status_code == 400
    assert (await client.put(f"{url}/function", json={"function": "flow"}, headers=H)).status_code == 200
    view = (await client.get(url)).json()
    assert [m["path"] for m in view["live"]["missing"]] == ["battery.max_charge_w", "battery.max_discharge_w"]

    full = {**conf(), "battery": {**conf()["battery"], "max_charge_w": 5000, "max_discharge_w": 4000}}
    assert (await client.put(url, json={"config": full}, headers=H)).status_code == 200
    assert (await client.put(f"{url}/control", json={"active": True}, headers=H)).status_code == 200
    assert conf()["control"]["active"] is True
    # bei freigegebener Regelung lässt sich die Angabe nicht wieder löschen
    gone = {**conf(), "battery": {**conf()["battery"], "max_charge_w": None}}
    assert (await client.put(url, json={"config": gone}, headers=H)).status_code == 400


async def test_existing_active_device_keeps_running(client, ems):  # noqa: F811
    """Vor dieser Prüfung freigegebene Geräte: weiter geregelt und bearbeitbar, aber mit Hinweis."""
    await login_admin(client)
    cfg = {"name": "Alt", "driver": "solinteg_hybrid", "host": "127.0.0.9", "kind": "hybrid"}
    dev = (await client.post("/api/devices", json={"config": cfg}, headers=H)).json()["id"]
    old = {**ems.db.get_device(dev)["config"], "function": "flow", "control": {"active": True}}
    ems.db.update_device(dev, old)
    r = await client.put(f"/api/devices/{dev}", json={"config": {**old, "name": "Neu"}}, headers=H)
    assert r.status_code == 200 and ems.db.get_device(dev)["config"]["control"]["active"] is True
    # freigegeben, aber bisher nur Monitoring: im Energiefluss ohne Regelung, bis die Angaben da sind
    ems.db.update_device(dev, {**old, "function": "monitor"})
    assert (await client.put(f"/api/devices/{dev}/function", json={"function": "flow"}, headers=H)).status_code == 200
    now = ems.db.get_device(dev)["config"]
    assert now["function"] == "flow" and now["control"]["active"] is False


async def test_heater_power_is_not_assumed(client, ems):  # noqa: F811
    await login_admin(client)
    cfg = {"name": "Heizstab", "driver": "mypv_acthor", "host": "127.0.0.9", "kind": "heater", "heater": {"mode": "pv"}}
    dev = (await client.post("/api/devices", json={"config": cfg}, headers=H)).json()["id"]
    assert ems.db.get_device(dev)["config"]["heater"]["max_power_w"] == 0
    r = await client.put(f"/api/devices/{dev}/control", json={"active": True}, headers=H)
    assert r.status_code == 400 and "Maximale Leistung" in r.json()["detail"]
    # Relaisstufen: Summe der Stufen
    c = ems.db.get_device(dev)["config"]
    c["heater"] = {**c["heater"], "max_power_w": None, "stages_w": [1000, 2000]}
    assert (await client.put(f"/api/devices/{dev}", json={"config": c}, headers=H)).status_code == 200
    assert ems.db.get_device(dev)["config"]["heater"]["max_power_w"] == 3000
    assert (await client.put(f"/api/devices/{dev}/control", json={"active": True}, headers=H)).status_code == 200
