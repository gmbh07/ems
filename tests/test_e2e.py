"""End-to-End: Simulator + EMS-Regelung (Nulleinspeisung + Eigenverbrauch)."""
import asyncio
import socket

import pytest

from ems.config import Config
from ems.control import storage_loop
from ems.__main__ import build
from sim.simulator import Plant, serve

with socket.socket() as _s:                      # freier Port, damit Testläufe nebeneinander möglich sind
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]


@pytest.fixture(autouse=True)
def _zeitraffer(monkeypatch):
    """Die Regelung läuft hier mit 0,3 s statt 2 s Takt: Die Zeiten des Speicherreglers laufen ebenso schneller."""
    for name in ("WINDOW_S", "DAMP_S", "LEARN_S", "LEAD_S", "TREND_S"):
        monkeypatch.setattr(storage_loop, name, getattr(storage_loop, name) * 0.15)


def make_cfg(**over):
    data = {
        "site": {"control_interval_s": 0.3, "max_export_w": 0},
        "pv_control": {"mode": "export_limit", "gain": 0.7},
        "battery_control": {"mode": "self_consumption"},
        "devices": [
            {"id": "wr1", "driver": "sunspec", "host": "127.0.0.1", "port": PORT, "unit_id": 1},
            {"id": "hy", "driver": "sim_hybrid", "host": "127.0.0.1", "port": PORT, "unit_id": 2,
             "battery": {"min_soc": 5, "max_soc": 95}},
            {"id": "m", "driver": "eastron_sdm630", "host": "127.0.0.1", "port": PORT, "unit_id": 3,
             "grid_meter": True},
        ],
    }
    for k, v in over.items():
        data[k] = {**data.get(k, {}), **v}
    return Config.model_validate(data)


async def run_for(cfg, plant, seconds):
    srv, phys = await serve(PORT, plant, "127.0.0.1")
    pool, devices, ctrl = build(cfg)
    task = asyncio.create_task(ctrl.run())
    try:
        await asyncio.sleep(seconds)
    finally:
        await ctrl.stop()
        task.cancel()
        phys.cancel()
        srv.close()
        await pool.close_all()
    return ctrl, devices


async def test_zero_export_with_full_battery():
    # Batterie voll -> PV muss abgeregelt werden, damit nicht eingespeist wird
    plant = Plant(soc=96, car=False)
    ctrl, devices = await run_for(make_cfg(), plant, 8)
    assert all(d.state.online for d in devices)
    assert "pv_limit" in devices[0].driver.capabilities
    assert plant.grid > -400, f"Einspeisung zu hoch: {plant.grid:.0f} W"
    assert ctrl.targets["pv_limit_total_w"] is not None


async def test_self_consumption_charges_battery():
    # Überschuss (~2-3 kW) kleiner als max. Ladeleistung -> Batterie nimmt alles auf, Netz ~ 0
    plant = Plant(soc=40, pv1_peak=3000, pv2_peak=2500, car=False)
    ctrl, devices = await run_for(make_cfg(pv_control={"mode": "off"}), plant, 8)
    assert plant.hyb_batt > 1000, "Batterie sollte PV-Überschuss laden"
    assert abs(plant.grid) < 600, f"Netzleistung sollte ~0 sein: {plant.grid:.0f} W"


async def test_surplus_offset_keeps_minimum_export():
    # Regel-Offset 1000 W: der Speicher lädt nur den Überschuss über 1000 W, ins Netz gehen ~1000 W
    plant = Plant(soc=40, pv1_peak=3000, pv2_peak=2500, car=False)
    cfg = make_cfg(site={"max_export_w": None, "surplus_offset_w": 1000}, pv_control={"mode": "off"})
    ctrl, devices = await run_for(cfg, plant, 8)
    assert plant.hyb_batt > 300, "Batterie sollte den Rest laden"
    assert -1600 < plant.grid < -500, f"Netz sollte ~-1000 W sein: {plant.grid:.0f} W"


async def test_zero_export_and_self_consumption_combined():
    # PV-Überschuss > Ladeleistung: Batterie lädt mit Maximum, Rest wird abgeregelt, Netz ~ 0
    plant = Plant(soc=50, car=False)
    ctrl, devices = await run_for(make_cfg(pv_control={"ramp_up_w": 800}), plant, 12)
    assert plant.hyb_batt > 4000, f"Batterie sollte voll laden: {plant.hyb_batt:.0f} W"
    assert -400 < plant.grid < 600, f"Netz: {plant.grid:.0f} W"


async def test_external_setpoints_and_release():
    plant = Plant(soc=50, car=False)
    cfg = make_cfg(site={"max_export_w": None}, pv_control={"mode": "external"},
                   battery_control={"mode": "external"})
    srv, phys = await serve(PORT, plant, "127.0.0.1")
    pool, devices, ctrl = build(cfg)
    ctrl.external.set("pv_limit_w", 3000)
    ctrl.external.set("battery_power_w", -2000)
    task = asyncio.create_task(ctrl.run())
    await asyncio.sleep(5)
    assert ctrl.targets["pv_limit_total_w"] == 3000
    assert abs(plant.hyb_batt + 2000) < 300
    await ctrl.stop()
    task.cancel()
    # nach Stopp: Begrenzungen freigegeben
    assert plant.inv.hr[plant.m123 + 7] == 0
    assert plant.hyb.hr[11] == 0
    phys.cancel(); srv.close(); await pool.close_all()


async def test_charge_delay_keeps_export_until_time():
    # Netzdienliches Laden: vor der Uhrzeit (hier immer) lädt der Speicher nur, was über 1000 W Einspeisung liegt
    plant = Plant(soc=40, pv1_peak=3000, pv2_peak=2500, car=False)
    cfg = make_cfg(site={"max_export_w": None}, pv_control={"mode": "off"},
                   battery_control={"charge_delay_until": "24:00", "charge_delay_min_soc": 20,
                                    "charge_delay_export_w": 1000})
    ctrl, devices = await run_for(cfg, plant, 8)
    assert -1600 < plant.grid < -500, f"Netz sollte ~-1000 W sein: {plant.grid:.0f} W"
    assert ctrl.battery_note and "verzögert" in ctrl.battery_note


async def test_grid_charge_in_low_tariff():
    # Niedertarif rund um die Uhr, keine PV: Speicher lädt mit 2 kW aus dem Netz
    plant = Plant(soc=30, pv1_peak=0, pv2_peak=0, car=False)
    cfg = make_cfg(site={"max_export_w": None}, pv_control={"mode": "off"},
                   battery_control={"tariff": "manual", "tariff_manual": "00:00-12:00, 12:00-00:00",
                                    "grid_charge_target_soc": 50, "grid_charge_power_w": 2000})
    ctrl, devices = await run_for(cfg, plant, 6)
    assert plant.hyb_batt > 1500, f"Speicher sollte aus dem Netz laden: {plant.hyb_batt:.0f} W"
    assert ctrl.status()["tariff"]["low_tariff"] is True


async def test_peak_template_recharges_reserve_slowly():
    # Vorlage „Netzspitze“: unter 12 % lädt der Speicher aus dem Netz, Haus und Laden zusammen höchstens 2 kW
    plant = Plant(soc=11, pv1_peak=0, pv2_peak=0, load_base=900, car=False)
    cfg = make_cfg(site={"max_export_w": None}, pv_control={"mode": "off"}, peak={"enabled": True})
    ctrl, devices = await run_for(cfg, plant, 8)
    assert ctrl.peak_state == "recharge"
    assert 300 < plant.hyb_batt < 1500, f"Speicher: {plant.hyb_batt:.0f} W"
    assert 1700 < plant.grid < 2250, f"Netz: {plant.grid:.0f} W"
