"""Anwendung + REST-API: Anmeldung, Rollen, Geräteverwaltung mit Archiv, Einstellungen, Demo, Statistik."""
import asyncio
import time

import httpx
import pytest

from ems.api import create_app
from ems.app import EmsApp
from ems.config import Config
from ems.discovery import Discovery
from ems.recorder import energy_report
from sim.simulator import Plant, serve

PORT = 5311
H = {"X-Requested-With": "ems"}


@pytest.fixture
async def ems(tmp_path):
    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}, "system": {"demo_port": PORT}}
    app = EmsApp(Config.model_validate(raw), raw)    # erster Start: Werte aus der Datei übernehmen
    await app.start()
    yield app
    await app.stop()


@pytest.fixture
async def client(ems):
    transport = httpx.ASGITransport(app=create_app(ems))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def login_admin(c):
    r = await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"}, headers=H)
    assert r.status_code == 200, r.text


async def test_auth_roles_and_csrf(client):
    assert (await client.get("/api/auth/state")).json()["setup_required"] is True
    assert (await client.get("/api/status")).status_code == 401
    await login_admin(client)
    assert (await client.post("/api/auth/setup", json={"username": "x", "password": "geheim123"}, headers=H)).status_code == 409
    # schreibende Anfrage ohne CSRF-Header wird abgelehnt
    assert (await client.post("/api/users", json={"username": "gast", "password": "nurlesen1"})).status_code == 403
    assert (await client.post("/api/users", json={"username": "gast", "password": "nurlesen1", "role": "viewer"},
                              headers=H)).status_code == 200
    await client.post("/api/auth/logout", headers=H)
    assert (await client.post("/api/auth/login", json={"username": "gast", "password": "falsch"}, headers=H)).status_code == 401
    assert (await client.post("/api/auth/login", json={"username": "gast", "password": "nurlesen1"}, headers=H)).status_code == 200
    assert (await client.get("/api/status")).status_code == 200
    assert (await client.get("/api/energy")).status_code == 200
    # Betrachter darf nichts ändern
    assert not {"notify", "system", "mqtt", "forecast"} & set((await client.get("/api/settings")).json())
    assert (await client.put("/api/settings/site", json={"name": "x"}, headers=H)).status_code == 403
    assert (await client.post("/api/devices", json={"config": {}}, headers=H)).status_code == 403


async def test_api_key_for_setpoints(client, ems):
    await login_admin(client)
    key = (await client.post("/api/system/api_keys", json={"name": "Vermarkter"}, headers=H)).json()["key"]
    async with httpx.AsyncClient(transport=client._transport, base_url="http://test") as ext:
        assert (await ext.post("/api/setpoints", json={"pv_limit_w": 1000})).status_code == 401
        r = await ext.post("/api/setpoints", json={"pv_limit_w": 1000}, headers={"X-API-Key": key})
        assert r.status_code == 200 and r.json()["pv_limit_w"]["value"] == 1000
        assert (await ext.get("/api/settings", headers={"X-API-Key": key})).status_code == 403
        assert (await ext.post("/api/setpoints", json={}, headers={"X-API-Key": "falsch"})).status_code == 401


async def test_settings_validation_and_persistence(client, ems, tmp_path):
    await login_admin(client)
    r = await client.put("/api/settings/pv_control", json={"mode": "export_limit"}, headers=H)
    assert r.status_code == 422          # Einspeisebegrenzung braucht eine Grenze
    site = (await client.get("/api/settings")).json()["site"]
    assert (await client.put("/api/settings/site", json={**site, "max_export_w": 0, "name": "Hof"}, headers=H)).status_code == 200
    assert (await client.put("/api/settings/pv_control", json={"mode": "export_limit"}, headers=H)).status_code == 200
    assert ems.ctrl.cfg.pv_control.mode == "export_limit"     # Regelung sieht die Änderung sofort
    assert ems.db.get_settings()["site"]["name"] == "Hof"


async def test_device_lifecycle_keeps_archive(client, ems):
    plant = Plant(car=False)
    srv, phys = await serve(PORT, plant, "127.0.0.1", quiet=True)
    try:
        await login_admin(client)
        cfg = {"name": "Zähler alt", "driver": "eastron_sdm630", "host": "127.0.0.1", "port": PORT, "unit_id": 3,
               "meter": {"role": "grid"}}
        r = await client.post("/api/devices/test", json={"config": cfg}, headers=H)
        assert r.json()["ok"] is True and "grid_power" in r.json()["values"]
        old = (await client.post("/api/devices", json={"config": cfg}, headers=H)).json()["id"]
        assert (await client.post("/api/devices", json={"config": {**cfg, "driver": "gibtsnicht"}}, headers=H)).status_code == 400
        await asyncio.sleep(1.5)
        assert ems.ctrl.site["grid_power"] is None            # neu: nur Monitoring, zählt noch nicht
        assert (await client.put(f"/api/devices/{old}/function", json={"function": "flow"}, headers=H)).status_code == 200
        await asyncio.sleep(1.5)
        assert ems.ctrl.site["grid_power"] is not None
        series_old = ems.db.get_device(old)["series_id"]
        # Ersetzen: neues Gerät übernimmt die Messreihe, altes ist archiviert
        new = (await client.post("/api/devices", json={"config": {**cfg, "name": "Zähler neu"}, "replace_id": old},
                                 headers=H)).json()["id"]
        assert ems.db.get_device(new)["series_id"] == series_old
        assert ems.db.get_device(old)["deleted_at"] is not None
        assert [d.id for d in ems.devices] == [new]
        # Nur Regelparameter ändern: Gerät läuft ohne Neuaufbau weiter
        rt = ems.devices[0]
        await client.put(f"/api/devices/{new}", json={"config": {**cfg, "name": "Zähler neu",
                                                                  "meter": {"role": "grid", "limit_w": 30000}}}, headers=H)
        assert ems.devices[0] is rt and rt.cfg.meter.limit_w == 30000
        await asyncio.sleep(1)
        ems.recorder.flush(series=True)
        # Löschen: Messdaten bleiben erhalten
        assert (await client.delete(f"/api/devices/{new}", headers=H)).status_code == 200
        assert ems.devices == []
        n = ems.db.one("SELECT COUNT(*) n FROM series WHERE key LIKE ?", (f"dev:{series_old}:%",))["n"]
        assert n > 0
        hist = (await client.get("/api/series")).json()
        assert any(s["deleted"] and s["key"].startswith(f"dev:{series_old}") for s in hist)
        arch = (await client.get("/api/devices?include_deleted=true")).json()
        assert len([d for d in arch if d["deleted_at"]]) == 2
    finally:
        phys.cancel()
        srv.close()


async def test_demo_mode_controls_wallbox_and_cleans_up(client, ems):
    await login_admin(client)
    sysset = (await client.get("/api/settings")).json()["system"]
    assert (await client.put("/api/settings/system", json={**sysset, "demo": True}, headers=H)).status_code == 200
    assert len(ems.devices) == 6
    plant = ems.demo_plant
    await asyncio.sleep(12)
    st = (await client.get("/api/status")).json()
    assert st["site"]["grid_power"] is not None
    assert all(d["online"] for d in st["devices"]), [d for d in st["devices"] if not d["online"]]
    # Heizstab bekommt PV-Überschuss, Unterverteilung hält ihre 25-A-Grenze
    assert plant.heater_power > 500
    garage = next(d for d in ems.devices if d.id == "demo_garage")
    assert max(garage.v(f"current_l{i}") for i in (1, 2, 3)) <= 25.5
    assert abs(plant.grid) < 1500
    # Modus per API umschalten
    assert (await client.put("/api/devices/demo_wallbox/mode", json={"mode": "now"}, headers=H)).status_code == 200
    await asyncio.sleep(3)
    assert plant.wb_power > 10000
    ems.recorder.flush()
    assert (await client.get("/api/energy")).json()["site"]["pv"] > 0
    # Demo aus: Geräte und Demo-Werte weg
    assert (await client.put("/api/settings/system", json={**sysset, "demo": False}, headers=H)).status_code == 200
    assert ems.devices == [] and ems.db.list_devices(include_deleted=True) == []
    assert ems.db.one("SELECT COUNT(*) n FROM energy")["n"] == 0


async def test_energy_report_groups_by_local_day(tmp_path):
    from ems.db import Database
    db = Database(tmp_path / "e.db")
    # 22:00 UTC am 1.7. = 00:00 am 2.7. in Berlin (Sommerzeit)
    t = int(time.mktime(time.strptime("2026-07-01 22:00", "%Y-%m-%d %H:%M"))) - time.timezone
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", [
        ("site:pv", t - 3600, 1000), ("site:pv", t, 2000), ("site:home", t, 1500), ("site:grid_import", t, 500),
        ("site:grid_export", t, 1000), ("dev:s1:pv", t, 2000)])
    db.add_device({"id": "d1", "driver": "sunspec", "name": "WR"}, series_id="s1")
    db.delete_device("d1")
    r = energy_report(db, t - 7200, t + 7200, "day", "Europe/Berlin")
    assert [b["t"] for b in r["buckets"]] == ["2026-07-01", "2026-07-02"]
    assert r["buckets"][1]["pv"] == 2000
    assert r["kpi"]["self_sufficiency"] == pytest.approx(66.7, abs=0.1)
    assert r["devices"][0]["deleted"] is True and r["devices"][0]["energy"]["pv"] == 2000
    db.close()


async def test_self_sufficiency_never_negative(tmp_path):
    from ems.db import Database
    db = Database(tmp_path / "e.db")
    t = 1_700_000_000 // 3600 * 3600
    # Nacht: Speicher lädt aus dem Netz – Bezug größer als der Hausverbrauch
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", [
        ("site:home", t, 4000), ("site:grid_import", t, 4500), ("site:battery_charge", t, 500)])
    r = energy_report(db, t - 3600, t + 3600, "day", "Europe/Vienna")
    assert r["kpi"]["self_sufficiency"] == 0
    db.close()


async def test_discovery_finds_simulated_sunspec():
    plant = Plant(car=False)
    srv, phys = await serve(PORT + 1, plant, "127.0.0.1", quiet=True)
    try:
        d = Discovery()
        d.start("127.0.0.1/32", [PORT + 1])
        for _ in range(100):
            await asyncio.sleep(0.1)
            if not d.running:
                break
        hits = [r for r in d.results if r["driver"] == "sunspec"]
        assert hits and hits[0]["unit_id"] == 1 and "EMS-Sim" in hits[0]["name"]
    finally:
        phys.cancel()
        srv.close()


def test_discovery_targets_multiple_vlans():
    from ems.discovery import _hosts
    h = _hosts("192.168.1.0/30, 192.168.20.10-12; 10.0.5.7")
    assert h == ["192.168.1.1", "192.168.1.2", "192.168.20.10", "192.168.20.11", "192.168.20.12", "10.0.5.7"]
    assert len(_hosts("192.168.1.0/24 192.168.2.0/24")) == 508
    with pytest.raises(ValueError):
        _hosts("10.0.0.0/16")
    with pytest.raises(ValueError):
        _hosts("192.168.1.0/23, 192.168.4.0/23, 192.168.8.0/24")
    with pytest.raises(ValueError):
        _hosts("")


async def test_discovery_remembers_targets(ems):
    ems.discovery.start("127.0.0.1/32")
    for _ in range(50):
        await asyncio.sleep(0.1)
        if not ems.discovery.running:
            break
    assert ems.discovery.status()["recent"][0] == "127.0.0.1/32"


async def test_confirm_unverified_profile(client, ems):
    await login_admin(client)
    r = await client.post("/api/devices", json={"config": {"id": "x", "name": "Wallbox", "driver": "keba_p30",
                                                           "host": "127.0.0.1", "port": 1, "values_confirmed": True}},
                          headers=H)
    assert r.status_code == 200, r.text
    dev = next(d for d in (await client.get("/api/devices")).json() if d["name"] == "Wallbox")
    assert dev["config"].get("values_confirmed") in (None, False)       # neu: noch nicht bestätigt
    cfg = {**dev["config"], "values_confirmed": True}
    assert (await client.put(f"/api/devices/{dev['id']}", json={"config": cfg}, headers=H)).status_code == 200
    dev = next(d for d in (await client.get("/api/devices")).json() if d["id"] == dev["id"])
    assert dev["config"]["values_confirmed"] is True
    cfg = {**dev["config"], "driver": "alfen"}                           # anderes Profil: Bestätigung verfällt
    assert (await client.put(f"/api/devices/{dev['id']}", json={"config": cfg}, headers=H)).status_code == 200
    dev = next(d for d in (await client.get("/api/devices")).json() if d["id"] == dev["id"])
    assert not dev["config"].get("values_confirmed")


async def test_discovery_start_via_api_with_several_networks(client):
    """Start über die API (Event-Loop) – früher blieb die Suche bei 0 % hängen."""
    await login_admin(client)
    r = await client.post("/api/discovery", json={"target": "127.0.0.1/32, 127.0.0.2-3"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["running"] is True
    for _ in range(50):
        await asyncio.sleep(0.2)
        s = (await client.get("/api/discovery")).json()
        if not s["running"]:
            break
    assert s["running"] is False and s["progress"] == 1.0 and s["error"] is None
    # ungültige Eingabe: Fehlermeldung, Suche bleibt startbar
    assert (await client.post("/api/discovery", json={"target": "192.168.1.0/16"}, headers=H)).status_code == 400
    assert (await client.get("/api/discovery")).json()["running"] is False


async def test_discovery_cancel_and_stale_state(client, ems, monkeypatch):
    import ems.discovery as disc

    async def slow(host, port, timeout):
        await asyncio.sleep(30)
        return False
    monkeypatch.setattr(disc, "_port_open", slow)
    await login_admin(client)
    assert (await client.post("/api/discovery", json={"target": "10.10.10.0/24"}, headers=H)).json()["running"]
    await asyncio.sleep(0.2)
    s = (await client.delete("/api/discovery", headers=H)).json()
    assert s["running"] is False
    # erneuter Start ist sofort möglich
    assert (await client.post("/api/discovery", json={"target": "10.10.10.0/24"}, headers=H)).status_code == 200
    await client.delete("/api/discovery", headers=H)
    # hängengebliebener Zustand aus älteren Versionen wird beim Abfragen aufgeräumt
    ems.discovery.running, ems.discovery._task = True, None
    assert (await client.get("/api/discovery")).json()["running"] is False


async def test_discovery_networks_saved_and_used(client, ems, monkeypatch):
    import ems.discovery as disc
    monkeypatch.setattr(disc, "local_subnets", lambda: ["192.0.2.0/24"])
    await login_admin(client)
    nets = (await client.get("/api/discovery")).json()["networks"]
    assert nets == [{"net": "192.0.2.0/24", "enabled": True, "own": True}]        # Netz des Servers, aktiv
    r = await client.put("/api/discovery/networks", headers=H, json={"networks": [
        {"net": "192.0.2.0/24", "enabled": False}, {"net": "127.0.0.1/24", "enabled": True},
        {"net": "127.0.0.1/24", "enabled": True}]})
    assert r.status_code == 200
    assert r.json()["networks"] == [{"net": "192.0.2.0/24", "enabled": False, "own": True},
                                    {"net": "127.0.0.0/24", "enabled": True, "own": False}]  # vereinheitlicht, ohne Doppel
    bad = await client.put("/api/discovery/networks", headers=H, json={"networks": [{"net": "abc"}]})
    assert bad.status_code == 400 and "Ungültiges Netz" in bad.json()["detail"]
    # Start ohne Angabe nimmt die angehakten Netze
    started = []
    monkeypatch.setattr(disc, "_hosts", lambda t: started.append(t) or ["127.0.0.1"])
    assert (await client.post("/api/discovery", json={}, headers=H)).status_code == 200
    assert started == ["127.0.0.0/24"]
    await client.delete("/api/discovery", headers=H)
    await client.put("/api/discovery/networks", headers=H, json={"networks": [{"net": "192.0.2.0/24", "enabled": False}]})
    r = await client.post("/api/discovery", json={}, headers=H)
    assert r.status_code == 400 and "Kein Netz" in r.json()["detail"]


async def test_renamed_driver_ids_are_migrated(tmp_path):
    raw = {"database": str(tmp_path / "m.db"), "site": {"control_interval_s": 0.3}}
    app = EmsApp(Config.model_validate(raw), raw)
    app.db.add_device({"id": "d1", "driver": "altprefix_solax", "host": "127.0.0.1", "kind": "hybrid"}, "d1")
    app.db.add_device({"id": "d2", "driver": "altprefix_solinteg_gen3@1", "host": "127.0.0.1", "kind": "hybrid"}, "d2")
    app.db.add_device({"id": "d3", "driver": "unbekannt_xyz", "host": "127.0.0.1", "kind": "hybrid"}, "d3")
    app._migrate_driver_ids()
    drivers = {r["id"]: r["config"]["driver"] for r in app.db.list_devices()}
    assert drivers == {"d1": "solax", "d2": "solinteg_gen3@1", "d3": "unbekannt_xyz"}


async def test_short_history_uses_fine_resolution(client, ems, monkeypatch):
    """Zeiträume bis 12 h kommen in 30-s-Auflösung aus dem Speicher."""
    from ems.recorder import Recorder
    await login_admin(client)
    rec = Recorder(ems.db)
    monkeypatch.setattr(ems, "recorder", rec)       # ohne die parallel laufende Regelung

    class Ctl:
        devices = []
    now = time.time()
    t0 = int(now // 30) * 30 - 600
    for i in range(0, 600, 10):                  # 10 Minuten, alle 10 s ein Wert
        rec._sample(Ctl(), {"pv_power": 1000 + i}, t0 + i)
    from datetime import datetime, timezone
    iso = lambda x: datetime.fromtimestamp(x, timezone.utc).isoformat()
    r = (await client.get("/api/history", params={"keys": "site:pv", "start": iso(t0 - 60), "end": iso(now + 60)})).json()
    assert r["step"] == 30
    t = r["series"]["site:pv"]["t"]
    assert len(t) >= 19 and all(b - a == 30 for a, b in zip(t, t[1:]))


async def test_new_device_reads_only_until_control_enabled(client, ems):
    await login_admin(client)
    cfg = {"name": "Neuer WR", "driver": "sunspec", "host": "127.0.0.9", "kind": "hybrid",
           "function": "flow", "control": {"active": True}}          # Anfrage kann das nicht umgehen
    dev_id = (await client.post("/api/devices", json={"config": cfg}, headers=H)).json()["id"]
    row = ems.db.get_device(dev_id)
    assert row["config"]["control"]["active"] is False and row["config"]["function"] == "monitor"
    rt = next(d for d in ems.devices if d.id == dev_id)
    assert not rt.cfg.control.active and not rt.in_flow
    # auch ein Ersatzgerät startet als Monitoring
    new_id = (await client.post("/api/devices", json={"config": cfg, "replace_id": dev_id}, headers=H)).json()["id"]
    assert ems.db.get_device(new_id)["config"]["function"] == "monitor"
    dev_id = new_id
    assert (await client.put(f"/api/devices/{dev_id}/control", json={"active": True}, headers=H)).status_code == 200
    assert ems.db.get_device(dev_id)["config"]["control"]["active"] is True
    assert next(d for d in ems.devices if d.id == dev_id).cfg.control.active


async def test_inactive_device_gets_no_setpoints():
    from ems.config import DeviceConfig
    from ems.device import Device
    from ems.drivers.base import Driver

    class Drv(Driver):
        def __init__(self):
            super().__init__({})
            self.capabilities = {"battery_power"}
            self.calls = []

        async def read(self):
            return {}

        async def control(self, name, params):
            self.calls.append((name, params))

    d = Device(DeviceConfig(id="b", driver="x", host="h", control={"active": False}), Drv())
    d.state.online = True
    assert not d.can_control_battery
    await d.apply_battery(2000, 0, 0)
    assert d.driver.calls == []
    d.cfg.control.active = True
    await d.apply_battery(2000, 0, 0)
    d.cfg.control.active = False                       # gesperrt: laufende Vorgabe wird freigegeben
    await d.apply_battery(1500, 0, 0)
    assert d.driver.calls == [("battery_power", {"watts": 2000}), ("battery_power", None)]


async def test_smart1_import_assistant(client, ems):
    import xmlrpc.client

    def handler(request):
        _, method = xmlrpc.client.loads(request.content)
        reply = {"getDeviceInfo": {"FullVersion": "1.21.3"},
                 "getAllCurrentLinearValues": {"a": {"Key": "sensor_1", "Name": "PV gesamt", "Current_Value": "800",
                                                     "Unit": "W", "Valid": True},
                                               "b": {"Key": "onewire_2", "Name": "Boiler", "Current_Value": "55",
                                                     "Unit": "°C", "Valid": True}}}.get(method)
        res = {"ErrorCode": 0, "Reply": reply} if reply else {"ErrorCode": 1, "ErrorString": "unknown"}
        return httpx.Response(200, content=xmlrpc.client.dumps((res,), methodresponse=True).encode())

    await login_admin(client)
    cfg = {"name": "smart1", "driver": "smart1_localapi", "host": "127.0.0.1", "port": 1,
           "options": {"password": "x"}}
    dev_id = (await client.post("/api/devices", json={"config": cfg}, headers=H)).json()["id"]
    rt = ems._runtime(dev_id)
    rt.driver.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = await client.get(f"/api/devices/{dev_id}/smart1/inventory", headers=H)
    assert r.status_code == 200, r.text
    inv = r.json()
    assert inv["info"]["FullVersion"] == "1.21.3" and inv["suggest"]["item_pv"] == "PV gesamt"
    assert [i["key"] for i in inv["items"]] == ["sensor_1", "onewire_2"]
    body = {"options": {**inv["suggest"], "use_battery": False, "password": "darf nicht"},
            "sensors": {"onewire_2": {"label": "Boiler oben", "unit": "°C", "record": True, "dashboard": True},
                        "sensor_1": {"record": False, "dashboard": False}}}
    r = await client.post(f"/api/devices/{dev_id}/smart1/apply", json=body, headers=H)
    assert r.status_code == 200 and r.json()["recorded"] == 1
    c = ems.db.get_device(dev_id)["config"]
    assert c["options"]["password"] == "x" and c["options"]["use_battery"] is False
    assert c["options"]["item_soc"] == "-" and c["sensors"]["onewire_2"]["label"] == "Boiler oben"
    assert "sensor_1" not in c["sensors"]
    bad = await client.post(f"/api/devices/{dev_id}/smart1/apply", json={"sensors": {"x y": {}}}, headers=H)
    assert bad.status_code == 400
    # anderes Gerät: kein Assistent
    other = (await client.post("/api/devices", json={"config": {"name": "z", "driver": "eastron_sdm630",
                                                                "host": "127.0.0.1", "port": 1}}, headers=H)).json()["id"]
    assert (await client.get(f"/api/devices/{other}/smart1/inventory", headers=H)).status_code == 400


async def test_meter_phase_currents_and_daily_extremes(client, ems, monkeypatch):
    """Zähler: Phasenströme und höchster Phasenstrom werden aufgezeichnet; Min/Max je Tag mit Uhrzeit."""
    from types import SimpleNamespace
    from ems.recorder import Recorder
    await login_admin(client)
    rec = Recorder(ems.db)
    monkeypatch.setattr(ems, "recorder", rec)
    meter = SimpleNamespace(kind="meter", series_id="m1", meter_power=1000.0, load_power=0.0, cfg=SimpleNamespace(
        sensors={}, grid_meter=True), state=SimpleNamespace(online=True), driver=SimpleNamespace(last={}))
    vals = {}
    meter.v = lambda k: vals.get(k)

    class Ctl:
        devices = [meter]
    now = time.time()
    for i, (a, b, c) in enumerate([(2.0, 3.0, 1.0), (27.5, 4.0, 2.0), (0.5, 0.4, 0.3)]):
        vals.update(current_l1=a, current_l2=b, current_l3=c)
        rec._sample(Ctl(), {}, now - 60 + i)
    ex = rec.day_extremes("dev:m1:m:current_max", now - 3600)
    assert ex["max"] == 27.5 and ex["min"] == 0.5
    rec.flush(series=True)
    r = (await client.get("/api/history/daily", params={"key": "dev:m1:m:current_l2", "days": 2})).json()
    assert r[0]["max"] == 4.0 and r[0]["min"] == 0.4
    assert (await client.get("/api/history/daily", params={"key": "dev:m1:power"})).json()[0]["max"] == 1000.0


async def test_gridfees_api_and_quarter_statistics(client, ems):
    """Netzentgelte: Netzbereich aus Adresse, Einstellungen, Viertelstunden in der Statistik, Wirtschaftlichkeit."""
    from ems.gridfees import Q15_IMPORT
    await login_admin(client)
    g = (await client.get("/api/gridfees")).json()
    assert g["table"]["valid_from"] == "2027-01-01" and any(a["id"] == "wien" for a in g["areas"])
    r = await client.post("/api/gridfees/detect", json={"address": "Stephansplatz 1, 1010 Wien"}, headers=H)
    assert r.json()["area"] == "wien"
    assert (await client.post("/api/gridfees/detect", json={"address": "12"}, headers=H)).status_code == 400
    cfg = {**g["config"], "enabled": True, "area": "wien", "new_system": True}
    assert (await client.put("/api/settings/grid_fees", json=cfg, headers=H)).status_code == 200
    g = (await client.get("/api/gridfees")).json()
    assert g["new_from"] == "2028-01-01" and g["tariff"]["system"] in ("old", "transition")
    assert g["kwh_now"] > 5 and g["auto_included"] is False
    pr = (await client.get("/api/settings")).json()["prices"]
    pr["grid_import"]["grid_auto"] = True
    assert (await client.put("/api/settings/prices", json=pr, headers=H)).status_code == 200
    assert (await client.get("/api/gridfees")).json()["auto_included"] is True
    ems._quarter_done(1_800_000_000, 4.5, 6.0, 900)
    ems.db._pool.submit(lambda: None).result()
    assert ems.db.one("SELECT avg FROM series WHERE key=?", (Q15_IMPORT,))["avg"] == 4.5
    assert "months" in (await client.get("/api/gridfees/months")).json()
    assert (await client.get("/api/economy")).status_code == 200


async def test_fresh_install_records_nothing_without_devices(tmp_path):
    """Frische Installation ohne Geräte: Anlagenwerte bleiben leer und es wird nichts aufgezeichnet."""
    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.1}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    try:
        await asyncio.sleep(0.6)
        site = app.ctrl.site
        assert site["devices_online"] == 0
        assert all(site[k] is None for k in ("pv_power", "ev_power", "heater_power", "switch_power", "grid_power"))
        app.recorder.flush(series=True)
        assert app.db.query("SELECT COUNT(*) AS n FROM series")[0]["n"] == 0
        assert app.db.query("SELECT COUNT(*) AS n FROM energy")[0]["n"] == 0
        assert not app.recorder._acc and not app.recorder._fine_acc
    finally:
        await app.stop()


async def test_ui_assets_versioned_after_update(client):
    r = await client.get("/")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    assert "/static/app.mjs?v=" in r.text and "/static/app.css?v=" in r.text
    s = await client.get("/static/app.mjs")
    assert s.status_code == 200 and s.headers["cache-control"] == "no-cache"


async def test_home_screen_app(client, ems):
    """„Zum Home-Bildschirm“: Name, Symbole und Startseite, ohne Anmeldung abrufbar."""
    ems.cfg.site.name = 'Hof "A" & B'
    m = await client.get("/manifest.webmanifest")
    assert m.headers["content-type"].startswith("application/manifest+json")
    d = m.json()
    assert d["display"] == "standalone" and d["start_url"] == "/" and d["short_name"] == 'Hof "A" & B'
    for path in {i["src"] for i in d["icons"]} | {"/static/icons/apple-touch-icon.png"}:
        r = await client.get(path)
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert 'app-title" content="Hof &quot;A&quot; &amp; B"' in (await client.get("/")).text
    ems.cfg.site.name = "Ein sehr langer Anlagenname"
    assert (await client.get("/manifest.webmanifest")).json()["short_name"] == "EMS"
    ui = (await client.get("/api/auth/state")).json()["ui"]
    assert f"/static/app.mjs?v={ui}" in (await client.get("/")).text


async def test_energy_uses_economy_tariffs(client, ems):
    """Energie-Seite: Tarife der Wirtschaftlichkeit statt „Strompreise“ (z. B. Börsenpreis)."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    from ems import oemag
    from ems.config import EconomyConfig
    await login_admin(client)
    tz = ZoneInfo("Europe/Vienna")
    ems.prices.record("grid_export", int(datetime(2025, 1, 1, tzinfo=tz).timestamp()), 25.0, "spot")
    ems.prices.record("grid_import", int(datetime(2025, 1, 1, tzinfo=tz).timestamp()), 33.0, "link")
    ems.db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)", [
        (k, int(datetime(2025, m, 10, 12, tzinfo=tz).timestamp()), wh) for m in (2, 5, 6)
        for k, wh in (("site:grid_export", 10000.0), ("site:grid_import", 5000.0), ("site:home", 20000.0))])

    async def month(a, b):
        return (await client.get(f"/api/energy?start=2025-{a:02d}-01T00:00:00%2B02:00&end=2025-{b:02d}-01T00:00:00%2B02:00&group=month")).json()
    r = await month(5, 6)                                           # noch gar kein Einspeisetarif
    assert r["costs"]["export_revenue"] == 0 and r["prices"]["missing"][0]["month"] == "2025-05"
    assert r["prices"]["import_ct"] == 33.0                         # ohne Bezugstarif: Strompreise
    ems.cfg.economy = EconomyConfig.model_validate({
        "import_tariffs": [{"from_date": "2025-01-01", "ct": 40.0}],
        "export_tariffs": [{"from_date": "2025-01-01", "to_date": "2025-04-30", "ct": 7.0, "label": "Alt"}]})
    ems.market.store([(date(2025, 4, 1), 10.0)])
    oemag.ensure_schema(ems.db)
    months = oemag.months
    oemag.months = lambda db: {"2025-05-01": {"ct": 8.0}}
    try:
        assert (await month(5, 6))["prices"] == {"import_ct": 40.0, "export_ct": 8.0, "export_source": "OeMAG-Gutschrift",
                                                 "communities": False, "missing": []}
        r = await month(6, 7)                                       # Gutschrift steht noch aus: 60 % vom Marktpreis
        assert r["costs"]["export_revenue"] == 0.6 and r["costs"]["import_cost"] == 2.0
        assert r["prices"]["export_ct"] == 6.0 and "60 % vom Marktpreis Q2/2025, vorläufig" in r["prices"]["export_source"]
        r = await month(2, 7)
        assert r["prices"]["export_ct"] == 7.0 and "3 Tarife, teils vorläufig" in r["prices"]["export_source"]
    finally:
        oemag.months = months
