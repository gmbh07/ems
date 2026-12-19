"""smart1-Konfiguration: Container, Qt-INI, Dynamic Modbus, Vorschläge, Local API, Upload und Übernahme.

Alle Daten hier sind erfunden (Dokumentations-IP-Bereich 192.0.2.0/24)."""
import gzip
import io
import struct
import tarfile
import xmlrpc.client

import httpx
import pytest

from ems.api import create_app
from ems.app import EmsApp
from ems.config import Config
from ems.drivers.http_drivers import Smart1LocalApi
from ems.smart1_config import analyse, decode_dynamic, parse_ini, unpack

H = {"X-Requested-With": "ems"}


# ---- kleiner QDataStream-Encoder nur für den Test
def _s(v):
    b = v.encode("utf-16-be")
    return struct.pack(">I", len(b)) + b


def _v(v):
    if isinstance(v, bool):
        return struct.pack(">IB", 1, 0) + (b"\x01" if v else b"\x00")
    if isinstance(v, int):
        return struct.pack(">IBi", 2, 0, v)
    if isinstance(v, float):
        return struct.pack(">IBd", 6, 0, v)
    if isinstance(v, dict):
        return struct.pack(">IB", 8, 0) + _map(v)
    return struct.pack(">IB", 10, 0) + _s(str(v))


def _map(d):
    return struct.pack(">I", len(d)) + b"".join(_s(k) + _v(v) for k, v in d.items())


DYN = {"Name": "Pufferspeicher", "Settings": {"Mode": "TCP", "IP": "192.0.2.50", "Port": "502", "DefaultUnitId": "3"},
       "ReadItems": {
           "temp-oben": {"key": "temp-oben", "reg": "1000", "function": "READ_HOLDING 0x03", "data_type": "SINT32",
                         "multi": 0.1, "optional_tcp_unit_id": "", "unit": "C (Sensor)", "description": "Temperatur oben"},
           "pv-ac-power": {"key": "pv-ac-power", "reg": "30", "function": "READ_INPUT 0x04", "data_type": "IEEEFLOAT",
                        "multi": 1.0, "optional_tcp_unit_id": "", "unit": "W/Wh (Counter)", "description": "Leistung"}},
       "WriteItems": {}}

CONF = f"""[General]
ConfigVersion=2.0
Batteries="battery_1001"
battery_1001_Type=FRONIUS_SHYBACTIVE01
battery_1001_Name=Hausspeicher
battery_1001_InverterLocation=192.0.2.10
battery_1001_Capacity=10000
battery_1001_InverterPower=5000
battery_1001_BorderTop=95
battery_1001_BorderBottom=7
battery_1001_On=on
riometer_2001_Type=METER_SIEMENS_PAC2200
riometer_2001_DeviceType=METER_SIEMENS_PAC2200
riometer_2001_Name=Netz
riometer_2001_Interface=192.0.2.20
riometer_2001_AdditionalDeviceIDs=1
remotecounter_2002_Name=Einspeisung
remotecounter_2002_Interface=rio:riometer_2001:OVERPRODUCTION
remoteio_3001_Type=OHMPILOT01
remoteio_3001_Name=Heizstab
remoteio_3001_Interface=192.0.2.30
remoteio_3001_ACPower=3000
remoteio_3002_Type=DYNAMICMODBUS
remoteio_3002_Name=Puffer
remoteio_3002_DATA={_map(DYN).hex()}
remoteio_3003_Type=UNBEKANNT01
remoteio_3003_Name=Irgendwas
regulation_4001_Type=ManualValue
regulation_4001_Name=Mindesteinspeisung
regulation_4001_Min=30
regulation_4002_Type=Hysteresis
regulation_4002_Name=Boiler
ModulFields=2
Modulfield_1_desc=Dach Süd
Modulfield_1_Bias=35
Modulfield_1_Direction=0
Modulfield_2_desc=Garage
Modulfield_2_Bias=15
Modulfield_2_Direction=-90
Inverter_B10_A1_Type=Symo GEN24 10.0
Inverter_B10_A1_desc=GEN24
Inverter_B10_A1_Capacity=8000
Inverter_B10_A1_Inverter_Power=10000
Inverter_B10_A1_Manufactor=tcp_batteryinverter
Inverter_B10_A1_Strings=2
Inverter_B10_A1_String_1_Capacity=5000
Inverter_B10_A1_String_1_Modulfield=1
Inverter_B10_A1_String_2_Capacity=3000
Inverter_B10_A1_String_2_Modulfield=2
Inverter_B10_A2_Type=Symo 5.0-3-M
Inverter_B10_A2_desc=Symo
Inverter_B10_A2_Capacity=5000
Inverter_B10_A2_Inverter_Power=5000
Inverter_B10_A2_Manufactor=fast_tcp_fronius
Inverter_B10_A2_Modulfield=1
ModBusServer_LinearRegisterMap="20000|remotecounter_2002,20100|battery_1001"
"""
HARDWARE = "[General]\nregulation_4001_ManualValue=50\n"
INVDATA = ("[General]\n111_Address=1\n111_Bus=10\n111_LastKnownIP=127.0.0.1\n"
           "222_Address=2\n222_Bus=10\n222_LastKnownIP=192.0.2.40\n")


def archive() -> bytes:
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as t:
        for name, text in (("smart1.conf", CONF), ("hardware.conf", HARDWARE), ("inverterdata.conf", INVDATA),
                           ("smart1.lic", "XXXX")):
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return gzip.compress(bio.getvalue())


def test_unpack_and_ini():
    files = unpack(archive())
    assert set(files) == {"smart1.conf", "hardware.conf", "inverterdata.conf"}      # Lizenz wird nicht gelesen
    ini = parse_ini(files["smart1.conf"])
    assert ini["Batteries"] == "battery_1001" and ini["ConfigVersion"] == "2.0"
    assert unpack(CONF)["smart1.conf"].startswith("[General]")
    with pytest.raises(ValueError):
        unpack(b"kein smart1")


def test_decode_dynamic_roundtrip():
    assert decode_dynamic(_map(DYN).hex()) == DYN


def test_analyse_proposals():
    res = analyse(unpack(archive()), [{"id": "x1", "name": "Alter Zähler", "host": "192.0.2.20", "driver": "siemens_pac2200"}])
    by = {p["driver"]: p for p in res["proposals"]}
    gen24 = by["fronius_gen24"]
    assert gen24["host"] == "192.0.2.10" and gen24["config"]["battery"] == {
        "capacity_wh": 10000, "max_charge_w": 5000, "max_discharge_w": 5000, "min_soc": 7, "max_soc": 95}
    assert gen24["config"]["rated_power_w"] == 10000            # PV-Wechselrichter mit dem Speicher zusammengeführt
    assert gen24["config"]["control"] == {"active": False}
    assert by["fronius_symo"]["host"] == "192.0.2.40"
    meter = by["siemens_pac2200"]
    assert meter["config"]["meter"] == {"role": "grid"} and meter["config"]["unit_id"] == 1 and meter["exists"] == "x1"
    assert by["fronius_ohmpilot"]["config"]["heater"] == {"max_power_w": 3000}
    prof = by["eigen_s1_puffer"]["profile"] if "eigen_s1_puffer" in by else by["eigen_s1_pufferspeicher"]["profile"]
    pts = {p["key"]: p for p in prof["points"]}
    assert pts["temp_oben"] == {"key": "temp_oben", "addr": 1000, "fc": "holding", "type": "i32", "label": "Temperatur oben",
                                "uom": "°C", "scale": 0.1}
    assert pts["pv_ac_power"]["fc"] == "input" and pts["pv_ac_power"]["type"] == "f32"
    assert prof["values"]["pv_power"] == "pv_ac_power" and prof["kind"] == "inverter" and prof["unit_id"] == 3
    assert [u["name"] for u in res["unsupported"]] == ["Irgendwas"]
    planes = {p["name"]: p for p in res["planes"]}
    assert planes["Dach Süd"]["kwp"] == 10.0 and planes["Garage"] == {
        "field": 2, "name": "Garage", "kwp": 3.0, "tilt": 15, "azimuth": -90, "inverters": ["GEN24"]}
    regs = {r["name"]: r for r in res["regulations"]}
    assert regs["Mindesteinspeisung"]["value"] == 50 and regs["Mindesteinspeisung"]["auto"]
    assert regs["Boiler"]["block"] == "threshold" and not regs["Boiler"].get("auto")
    assert res["modbus_server_registers"] == 2


def _driver(replies):
    def handler(request):
        _, method = xmlrpc.client.loads(request.content)
        res = ({"ErrorCode": 0, "Reply": replies[method]} if method in replies
               else {"ErrorCode": 1, "ErrorString": "unknown method"})
        return httpx.Response(200, content=xmlrpc.client.dumps((res,), methodresponse=True).encode(),
                              headers={"Content-Type": "text/xml"})
    drv = Smart1LocalApi("127.0.0.1", 20000, {"password": "x"})
    drv.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return drv


async def test_local_api_config_and_alerts():
    drv = _driver({"getConfigurationFileCompressed": {"File": xmlrpc.client.Binary(archive())}})
    files = await drv.config_files()
    assert "smart1.conf" in files
    drv = _driver({"getConfigurationFile": CONF})                 # ältere Firmware: unkomprimiert
    assert (await drv.config_files())["smart1.conf"].startswith("[General]")
    drv = _driver({})
    with pytest.raises(RuntimeError, match="Sicherungsdatei"):
        await drv.config_files()
    alerts = Smart1LocalApi._alerts({"a1": {"Text": "Speicher Kommunikation gestört", "Level": "Error", "Active": True},
                                     "a2": {"Text": "Alt", "Active": "false"}, "a3": {"Message": "Hinweis"}})
    assert alerts == [{"level": "error", "text": "smart1-Alarm: Speicher Kommunikation gestört"},
                      {"level": "warn", "text": "smart1-Alarm: Hinweis"}]


async def test_upload_and_apply(tmp_path):
    raw = {"database": str(tmp_path / "ems.db")}
    app = EmsApp(Config.model_validate(raw), raw)
    api = create_app(app)
    app.auth.create_user("admin", "geheim123", "admin")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as c:
        await c.post("/api/auth/login", json={"username": "admin", "password": "geheim123"}, headers=H)
        r = await c.post("/api/smart1/config/upload", content=archive(),
                         headers={**H, "Content-Type": "application/octet-stream"})
        assert r.status_code == 200, r.text
        res = r.json()
        keys = [p["key"] for p in res["proposals"] if p["driver"] in ("siemens_pac2200", "fronius_ohmpilot")
                or p["driver"].startswith("eigen_")]
        r = await c.post("/api/smart1/config/apply", headers=H,
                         json={"devices": keys, "planes": [1, 2], "regulations": [r["id"] for r in res["regulations"]]})
        out = r.json()
        assert out["errors"] == [] and len(out["devices"]) == 3 and out["planes"] == 2 and out["blocks"] == 1
        devs = {d["name"]: d for d in app.devices_view(False)}
        assert devs["Netz"]["config"]["meter"]["role"] == "grid"
        assert all(not d["config"]["control"]["active"] for d in devs.values())   # nur lesen
        assert (app.custom_profile_dir / f"{devs['Pufferspeicher']['config']['driver']}.yaml").exists()
        assert [p.name for p in app.cfg.forecast.planes] == ["Dach Süd", "Garage"]
        assert app.logic.blocks[0]["params"]["value"] == 50
        # zweites Mal: Dachflächen nicht doppelt
        r = await c.post("/api/smart1/config/apply", headers=H, json={"planes": [1, 2]})
        assert r.json()["planes"] == 0
        r = await c.post("/api/smart1/config/upload", content=b"Unsinn", headers={**H, "Content-Type": "application/octet-stream"})
        assert r.status_code == 422
