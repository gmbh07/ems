"""Fahrzeuge, Ladekarten, Ladevorgänge; OCPP 1.6 und 2.0.1 mit ISO-15118-Daten (ohne Hardware)."""
import asyncio
import json
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest

from ems.config import DeviceConfig, SiteConfig
from ems.control.flex import FlexController
from ems.db import Database
from ems.device import Device
from ems.ocpp import SERVER, OcppDriver, OcppServer
from ems.vehicles import VehicleManager, norm_token, session_cost, token_type
from tests.test_flex import FakeDriver, plan_of


class Alerts:
    def __init__(self):
        self.events = []

    def event(self, level, title, msg="", device_id=None, notify=True):
        self.events.append((level, title, msg))


class Prices:
    def price(self, key, ts, fallback=True):
        return 30.0 if key == "grid_import" else 8.0


def manager():
    app = SimpleNamespace(db=Database(":memory:"), alerts=Alerts(), charging_price=lambda a, b: Prices().price)
    return VehicleManager(app)


CFG = {"settings": {"auth_mode": "open", "learn": True},
       "vehicles": [{"id": "ev1", "name": "Familienauto", "priority": 9, "mode": "now", "max_current": 10,
                     "target_soc": 80, "min_soc": 20},
                    {"id": "ev2", "name": "Zweitwagen", "mode": None}],
       "cards": [{"token": "04 a1 b2 c3", "label": "Karte 1", "vehicle_id": "ev1"},
                 {"token": "DEADBEEF", "label": "gesperrt", "allowed": False},
                 {"token": "AT-EMS-C12345678-9", "type": "emaid", "vehicle_id": "ev2"},
                 {"token": "CAFE0001", "valid_to": (date.today() - timedelta(days=1)).isoformat()}]}


def wallbox(values, **lp):
    d = Device(DeviceConfig(id="wb", driver="x", host="h", kind="wallbox", loadpoint={"mode": "pv", **lp}),
               FakeDriver("wallbox", ["charge"]))
    d.state.online = True
    d.state.values = values
    return d


# ----------------------------------------------------------------------------- Karten und Autorisierung
def test_tokens_and_authorization():
    assert norm_token(" 04 a1 b2 c3 ") == "04A1B2C3"
    assert token_type("04A1B2C3") == "rfid" and token_type("VID:0011AABB") == "autocharge"
    assert token_type("AT-EMS-C12345678-9") == "emaid" and token_type("x", "KeyCode") == "pin"
    vm = manager()
    cfg = vm.save(CFG)
    assert cfg["cards"][0]["token"] == "04A1B2C3" and cfg["cards"][0]["type"] == "rfid"
    assert vm.authorize("04a1b2c3") == "Accepted"
    assert vm.authorize("DEADBEEF") == "Blocked"
    assert vm.authorize("CAFE0001") == "Expired"
    assert vm.authorize("EMS") == "Accepted"                  # eigener Fernstart
    # offen: unbekannte Karte lädt, wird aber zum Übernehmen gemerkt
    assert vm.authorize("11223344", where="Garage") == "Accepted"
    assert vm.seen[0]["token"] == "11223344" and vm.seen[0]["where"] == "Garage"
    vm.authorize("11223344")
    assert vm.seen[0]["count"] == 2 and len(vm.seen) == 1
    # nur bekannte Karten
    vm.save({**CFG, "settings": {"auth_mode": "list", "learn": True}})
    assert vm.authorize("55667788") == "Invalid"
    assert any(e[1] == "Ladekarte abgewiesen" for e in vm.app.alerts.events)
    # übernommene Karte verschwindet aus „unbekannt“
    vm.save({**CFG, "cards": [*CFG["cards"], {"token": "11223344"}]})
    assert all(s["token"] != "11223344" for s in vm.seen)


def test_validation_errors():
    vm = manager()
    for bad in ({"vehicles": [{"id": "a", "name": ""}]},
                {"vehicles": [{"id": "a", "name": "x"}, {"id": "a", "name": "y"}]},
                {"vehicles": [{"id": "a", "name": "x", "min_current": 16, "max_current": 10}]},
                {"vehicles": [{"id": "a", "name": "x", "phases": 2}]},
                {"cards": [{"token": "AA"}, {"token": "aa"}]},
                {"cards": [{"token": "AA", "valid_to": "31.12.2026"}]}):
        with pytest.raises(ValueError):
            vm.validate(bad)
    # Zuordnung zu einem gelöschten Fahrzeug wird entfernt
    assert vm.validate({"cards": [{"token": "AA", "vehicle_id": "weg"}]})["cards"][0]["vehicle_id"] is None


# ----------------------------------------------------------------------------- Fahrzeugprofil in der Regelung
def test_vehicle_profile_overrides_wallbox():
    vm = manager()
    vm.save(CFG)
    fc = FlexController()
    fc.overrides = vm.overrides
    site = {"grid_power": 0, "battery_power": 0, "battery_soc": 50}
    wb = wallbox({"status": 1, "power": 0, "vehicle_soc": 50})
    # ohne Fahrzeug: PV-Modus, kein Überschuss -> lädt nicht
    assert plan_of(fc.compute([wb], site, SiteConfig(control_point_w=0), now=0), "wb").params["enabled"] is False
    # Karte des Familienautos -> Sofort laden mit 10 A
    vm.set_token("wb", "04A1B2C3")
    p = plan_of(fc.compute([wb], site, SiteConfig(control_point_w=0), now=1), "wb")
    assert p.params == {"enabled": True, "amps": 10, "phases": 0}
    assert wb.flex["vehicle"] == "Familienauto" and wb.flex["priority"] == 9
    # Ziel-SOC erreicht -> Stopp
    wb.state.values = {"status": 2, "power": 6900, "vehicle_soc": 81}
    p = plan_of(fc.compute([wb], site, SiteConfig(control_point_w=0), now=2), "wb")
    assert p.params["enabled"] is False and "Ziel-SOC" in wb.flex["vehicle"]
    # von Hand ein anderes Fahrzeug gewählt (ohne eigenen Modus) -> Einstellungen der Wallbox
    vm.set_manual("wb", "ev2")
    assert vm.assigned("wb")[1] == "manual"
    p = plan_of(fc.compute([wb], site, SiteConfig(control_point_w=0), now=3), "wb")
    assert wb.flex["mode"] == "pv"
    with pytest.raises(KeyError):
        vm.set_manual("wb", "gibtsnicht")


def test_min_soc_charges_immediately():
    vm = manager()
    vm.save(CFG)
    vm.set_token("wb", "04A1B2C3")
    wb = wallbox({"status": 1, "power": 0, "vehicle_soc": 12})
    upd, note = vm.overrides(wb)
    assert upd["mode"] == "now" and "Mindest-SOC" in note


# ----------------------------------------------------------------------------- Ladevorgänge
def test_charge_sessions_recorded():
    vm = manager()
    vm.save(CFG)
    wb = wallbox({"status": 1, "power": 0, "energy_total_wh": 10000})
    wb.driver.id_token = "04a1b2c3"
    ctrl = SimpleNamespace(devices=[wb], site={"grid_power": 0})
    vm.hook(ctrl, 10)                                            # Ladevorgang beginnt
    wb.state.values = {"status": 2, "power": 7000, "energy_total_wh": 11000, "vehicle_soc": 40}
    vm.hook(ctrl, 10)                                            # 1 kWh, alles aus PV (Netz 0)
    ctrl.site = {"grid_power": 7000}
    wb.state.values = {"status": 2, "power": 7000, "energy_total_wh": 12000, "vehicle_soc": 45}
    vm.hook(ctrl, 10)                                            # 1 kWh, alles aus dem Netz
    wb.driver.stop_reason = "EVDisconnected"
    wb.state.values = {"status": 0, "power": 0, "energy_total_wh": 12000}
    vm.hook(ctrl, 10)
    rows = vm.sessions()
    assert len(rows) == 1
    r = rows[0]
    assert r["token"] == "04A1B2C3" and r["vehicle_name"] == "Familienauto" and r["card_label"] == "Karte 1"
    assert r["energy_wh"] == pytest.approx(2000) and r["pv_wh"] == pytest.approx(1000)
    assert r["cost"] == pytest.approx(0.30 + 0.08)               # 1 kWh Bezug à 30 ct + 1 kWh PV à 8 ct entgangen
    assert r["soc_start"] == 40 and r["soc_end"] == 45 and r["stop_ts"] and not r["open"]
    assert r["stop_reason"] == "EVDisconnected"
    csv = vm.sessions_csv(rows)
    assert "Familienauto" in csv and "2,000" in csv
    assert vm.summary(rows)["by_vehicle"][0]["sessions"] == 1
    assert "wb" not in vm.tokens                                 # abgesteckt: Zuordnung gelöscht
    # nur angesteckt, nichts geladen: kein Eintrag
    wb.driver.id_token = None
    wb.state.values = {"status": 1, "power": 0, "energy_total_wh": 12000}
    vm.hook(ctrl, 10)
    wb.state.values = {"status": 0, "power": 0, "energy_total_wh": 12000}
    vm.hook(ctrl, 10)
    assert len(vm.sessions()) == 1


def test_session_cost_follows_tariffs_per_hour():
    h = 3600 * 100000
    price = lambda key, t: (40.0 if t >= h else 20.0) if key == "grid_import" else 8.0      # Preiswechsel zur Stunde h
    row = {"start_ts": h - 1800, "stop_ts": h + 1800, "energy_wh": 3000.0, "pv_wh": 1000.0}
    assert session_cost(row, [(h - 3600, 1000.0, 0.0), (h, 2000.0, 1000.0)], price) == pytest.approx(0.20 + 0.40 + 0.08)
    # ältere Aufzeichnung ohne Stundenwerte: gleichmäßig verteilt
    assert session_cost(row, [], price) == pytest.approx(1.0 * 0.20 + 1.0 * 0.40 + 0.08)
    # beim Update laufender Ladevorgang: Rest liegt vor der ersten Stunde mit Werten
    assert session_cost(row, [(h, 2000.0, 1000.0)], price) == pytest.approx(0.20 + 0.40 + 0.08)
    assert session_cost({**row, "stop_ts": None}, [], price) == pytest.approx(2 * 0.20 + 0.08)
    # spätere Gutschrift ändert die Kosten gespeicherter Ladevorgänge
    vm = manager()
    vm.db.execute("INSERT INTO charge_sessions(device_id,start_ts,stop_ts,energy_wh,pv_wh,cost) VALUES('wb',?,?,2000,1000,9)", (h, h + 60))
    assert vm.sessions()[0]["cost"] == pytest.approx(0.38)
    vm.app.charging_price = lambda a, b: lambda key, t: 30.0 if key == "grid_import" else 5.0
    assert vm.sessions()[0]["cost"] == pytest.approx(0.35)


# ----------------------------------------------------------------------------- OCPP
class FakeWs:
    """WebSocket einer Wallbox: merkt sich, was die Zentrale sendet, und beantwortet deren Anfragen."""

    def __init__(self, cp, reply=None):
        self.cp, self.sent, self.reply = cp, [], reply or {"status": "Accepted"}

    async def send_text(self, text):
        msg = json.loads(text)
        self.sent.append(msg)
        if msg[0] == 2:
            fut = self.cp.pending.get(msg[1])
            asyncio.get_running_loop().call_soon(lambda: fut.done() or fut.set_result(self.reply))

    def result(self, uid):
        return next(m[2] for m in self.sent if m[0] == 3 and m[1] == uid)


def connect(server, cp_id, version):
    cp = server.point(cp_id)
    cp.ws, cp.connected, cp.version = FakeWs(cp), True, version
    return cp


async def test_ocpp16_cards_pnc_and_all_measurands():
    srv = OcppServer()
    srv.authorize = lambda tok, typ, cp: {"GOOD": "Accepted", "AT-EMS-C12345678-9": "Accepted"}.get(tok, "Invalid")
    assert srv.negotiate(["ocpp1.6", "ocpp2.0.1"]) == "ocpp2.0.1" and srv.negotiate(["ocpp1.6"]) == "ocpp1.6"
    cp = connect(srv, "A", "1.6")
    await srv._handle(cp, [2, "1", "Authorize", {"idTag": "BAD"}])
    assert cp.ws.result("1") == {"idTagInfo": {"status": "Invalid"}}
    await srv._handle(cp, [2, "2", "StartTransaction", {"connectorId": 1, "idTag": "GOOD", "meterStart": 500}])
    assert cp.ws.result("2")["idTagInfo"]["status"] == "Accepted" and cp.id_token == "GOOD"
    await srv._handle(cp, [2, "3", "MeterValues", {"connectorId": 1, "meterValue": [{"sampledValue": [
        {"value": "1.5", "measurand": "Energy.Active.Import.Register", "unit": "kWh"},
        {"value": "11", "measurand": "Power.Offered", "unit": "kW"},
        {"value": "49.98", "measurand": "Frequency"},
        {"value": "62", "measurand": "SoC", "unit": "Percent"},
        {"value": "230.4", "measurand": "Voltage", "phase": "L2-N", "unit": "V"}]}]}])
    assert cp.values["session_energy_wh"] == 1000 and cp.values["vehicle_soc"] == 62
    assert cp.values["power_offered"] == 11000 and cp.values["frequency"] == 49.98
    assert cp.measurands["Voltage.L2_N"]["label"] == "Spannung L2-N"
    # Plug & Charge über DataTransfer
    await srv._handle(cp, [2, "4", "DataTransfer", {"vendorId": "org.openchargealliance.iso15118pnc",
                                                    "messageId": "Authorize",
                                                    "data": json.dumps({"idToken": {"idToken": "AT-EMS-C12345678-9",
                                                                                    "type": "eMAID"}})}])
    r = cp.ws.result("4")
    assert r["status"] == "Accepted" and json.loads(r["data"])["idTokenInfo"]["status"] == "Accepted"
    assert cp.id_token_type == "eMAID"
    await srv._handle(cp, [2, "5", "DataTransfer", {"vendorId": "org.openchargealliance.iso15118pnc",
                                                    "messageId": "Get15118EVCertificate", "data": "{}"}])
    assert json.loads(cp.ws.result("5")["data"])["status"] == "Failed"
    await srv._handle(cp, [2, "6", "StatusNotification", {"connectorId": 1, "status": "Faulted",
                                                          "errorCode": "GroundFailure", "vendorErrorCode": "E12"}])
    assert cp.events[0]["level"] == "error" and "E12" in cp.events[0]["text"]
    await srv._handle(cp, [2, "7", "StopTransaction", {"transactionId": 1, "meterStop": 1600, "reason": "EVDisconnected"}])
    assert cp.stop_reason == "EVDisconnected" and cp.transaction_id is None


async def test_ocpp201_transaction_ev_needs_and_control():
    SERVER.points.pop("B", None)
    old = SERVER.authorize
    SERVER.authorize = lambda tok, typ, cp: "Accepted" if typ in ("ISO14443", "eMAID") else "Invalid"
    try:
        cp = connect(SERVER, "B", "2.0.1")
        drv = OcppDriver("B")
        await SERVER._handle(cp, [2, "1", "BootNotification", {"reason": "PowerUp", "chargingStation": {
            "vendorName": "Muster", "model": "AC22", "serialNumber": "S1", "firmwareVersion": "1.2"}}])
        assert cp.ws.result("1")["status"] == "Accepted"
        await SERVER._handle(cp, [2, "2", "StatusNotification", {"evseId": 1, "connectorId": 1,
                                                                 "connectorStatus": "Occupied",
                                                                 "timestamp": "2026-01-01T00:00:00Z"}])
        assert cp.status == "Preparing"
        await SERVER._handle(cp, [2, "3", "TransactionEvent", {
            "eventType": "Started", "triggerReason": "Authorized", "seqNo": 0,
            "transactionInfo": {"transactionId": "tx-1", "chargingState": "Charging"},
            "idToken": {"idToken": "04A1B2C3", "type": "ISO14443"},
            "meterValue": [{"timestamp": "2026-01-01T00:00:00Z", "sampledValue": [
                {"value": 2.0, "measurand": "Energy.Active.Import.Register",
                 "unitOfMeasure": {"unit": "Wh", "multiplier": 3}},
                {"value": 7200, "measurand": "Power.Active.Import"}]}]}])
        assert cp.ws.result("3") == {"idTokenInfo": {"status": "Accepted"}}
        assert cp.status == "Charging" and drv.id_token == "04A1B2C3" and cp.values["session_start_wh"] == 2000
        await SERVER._handle(cp, [2, "4", "NotifyEVChargingNeeds", {"evseId": 1, "chargingNeeds": {
            "requestedEnergyTransfer": "AC_three_phase", "departureTime": "2026-01-01T07:00:00Z",
            "acChargingParameters": {"energyAmount": 20000, "evMinCurrent": 6, "evMaxCurrent": 16, "evMaxVoltage": 400},
            "dcChargingParameters": {"stateOfCharge": 35, "evEnergyCapacity": 64000}}}])
        assert cp.ws.result("4") == {"status": "Accepted"}
        await SERVER._handle(cp, [2, "5", "Get15118EVCertificate", {"iso15118SchemaVersion": "x", "action": "Install",
                                                                    "exiRequest": ""}])
        assert cp.ws.result("5")["status"] == "Failed"
        await SERVER._handle(cp, [2, "6", "NotifyReport", {"requestId": 1, "seqNo": 0}])
        assert cp.ws.result("6") == {}
        v = await drv.read()
        assert v["status"] == 2 and v["power"] == 7200 and v["vehicle_soc"] == 35
        assert drv.last["ev_energy_request_wh"] == 20000 and drv.last["ev_capacity_wh"] == 64000
        assert drv.point_meta["ev_max_current"]["label"].endswith("(ISO 15118)")
        assert drv.info["OCPP-Version"] == "2.0.1" and drv.info["Firmware"] == "1.2"
        assert drv.info["Abfahrt (ISO 15118)"] == "2026-01-01T07:00:00Z"
        assert "ocpp_power_active_import" in drv.last
        # Steuerung im 2.0.1-Format
        await drv.control("charge", {"enabled": True, "amps": 10, "phases": 0})
        msg = next(m for m in cp.ws.sent if m[0] == 2 and m[2] == "SetChargingProfile")[3]
        assert msg["evseId"] == 1 and msg["chargingProfile"]["chargingSchedule"][0]["chargingSchedulePeriod"] == [
            {"startPeriod": 0, "limit": 10.0}]
        await drv.control("charge", None)
        assert next(m for m in cp.ws.sent if m[0] == 2 and m[2] == "ClearChargingProfile")[3] == {
            "chargingProfileId": 7301}
        # Fernstart, wenn ein Auto steckt, aber keine Transaktion läuft – nicht im Modus „nur bekannte Karten“
        await SERVER._handle(cp, [2, "7", "TransactionEvent", {"eventType": "Ended", "triggerReason": "StopAuthorized",
                                                               "seqNo": 1, "transactionInfo": {
                                                                   "transactionId": "tx-1", "stoppedReason": "Local",
                                                                   "chargingState": "EVConnected"}}])
        assert cp.transaction_id is None and drv.stop_reason == "Local" and cp.status == "Preparing"
        SERVER.require_card = lambda: True
        await drv.control("charge", {"enabled": True, "amps": 8})
        assert not any(m[0] == 2 and m[2] == "RequestStartTransaction" for m in cp.ws.sent)
        SERVER.require_card = lambda: False
        await drv.control("charge", {"enabled": True, "amps": 9})
        start = next(m for m in cp.ws.sent if m[0] == 2 and m[2] == "RequestStartTransaction")[3]
        assert start["idToken"] == {"idToken": "EMS", "type": "Central"}
    finally:
        SERVER.authorize = old
        SERVER.require_card = lambda: False
        SERVER.points.pop("B", None)


# ----------------------------------------------------------------------------- API
async def test_vehicles_api(tmp_path):
    from ems.api import create_app
    from ems.app import EmsApp
    from ems.config import Config
    raw = {"database": str(tmp_path / "ems.db")}
    ems = EmsApp(Config.model_validate(raw), raw)
    transport = httpx.ASGITransport(app=create_app(ems))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        h = {"X-Requested-With": "ems"}
        await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"}, headers=h)
        r = await c.put("/api/vehicles", json=CFG, headers=h)
        assert r.status_code == 200 and len(r.json()["vehicles"]) == 2
        r = await c.put("/api/vehicles", json={"vehicles": [{"id": "x", "name": ""}]}, headers=h)
        assert r.status_code == 400
        # OCPP fragt über den Server die Fahrzeugverwaltung
        assert SERVER.authorize("DEADBEEF", None, "WB") == "Blocked"
        SERVER.authorize("99887766", "ISO14443", "WB")
        r = await c.get("/api/vehicles", headers=h)
        assert r.json()["seen"][0]["token"] == "99887766" and r.json()["wallboxes"] == []
        r = await c.delete("/api/vehicles/seen/99887766", headers=h)
        assert r.json()["seen"] == []
        r = await c.put("/api/devices/nix/vehicle", json={"vehicle_id": "ev1"}, headers=h)
        assert r.status_code == 404
        r = await c.get("/api/charge-sessions?start=2026-01-01&format=csv", headers=h)
        assert r.status_code == 200 and r.text.startswith("Beginn;Ende")
        r = await c.get("/api/charge-sessions?start=01.01.2026", headers=h)
        assert r.status_code == 400
    SERVER.authorize = lambda token, typ, cp_id: "Accepted"
    SERVER.require_card = lambda: False
