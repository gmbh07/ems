"""Modbus-Server (Relay): Kodierung, automatische Vergabe, TCP-Abfrage, Schreibschutz, Exporte."""
import asyncio
import csv
import io
import json
import socket
import struct
import xml.etree.ElementTree as ET

import httpx
import pytest
import yaml

from ems.api import create_app
from ems.app import EmsApp
from ems.config import Config
from ems.modbus_server import META_KEY, _power_split, decode, encode

H = {"X-Requested-With": "ems"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_encode_decode():
    assert encode(-1500, "int32", 1) == [0xFFFF, 0xFA24]
    assert decode(encode(-1500, "int32", 1), "int32", 1) == -1500
    assert encode(-1500, "int32", 1, "little") == [0xFA24, 0xFFFF]
    assert decode(encode(71.46, "int16", 10), "int16", 10) == pytest.approx(71.5)
    assert decode(encode(1234.567, "uint32", 1000), "uint32", 1000) == pytest.approx(1234.567)
    assert decode(encode(3.25, "float32", 1), "float32", 1) == pytest.approx(3.25)
    assert encode(None, "int16", 1) == [0] and encode(None, "int16", 1, unavailable="nan") == [0x8000]
    assert encode(99999, "int16", 1) == [0x7FFF]                  # begrenzt statt Überlauf
    assert encode(True, "uint16", 1) == [1]


def test_power_split():
    assert _power_split(1800) == (1800.0, 0.0) and _power_split(-2345.4) == (0.0, 2345.4)
    assert [str(x) for x in _power_split(0)] == ["0.0", "0.0"]     # keine −0 in der Oberfläche
    assert _power_split(None) == (None, None) and _power_split(True) == (None, None)


@pytest.fixture
async def ems(tmp_path):
    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    yield app
    await app.stop()


async def _read(port, addr, count, fc=3, unit=1):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(struct.pack(">HHHBBHH", 7, 0, 6, unit, fc, addr, count))
    await w.drain()
    head = await r.readexactly(7)
    length = struct.unpack(">H", head[4:6])[0]
    pdu = await r.readexactly(length - 1)
    w.close()
    return pdu


async def test_relay_auto_tcp_and_exports(ems):
    transport = httpx.ASGITransport(app=create_app(ems))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"}, headers=H)
        assert r.status_code == 200
        port = free_port()
        src = (await c.get("/api/modbus-server/sources", headers=H)).json()
        assert {"sys:heartbeat", "site:grid_power", "site_energy:pv", "site:battery_soc"} <= {s["source"] for s in src}
        # abgeleitete, nur lesbare Netzleistungen (getrennt Bezug/Einspeisung) für Verbraucher wie den Fronius smart1
        srcmap = {s["source"]: s for s in src}
        assert {"site:grid_import_w", "site:grid_export_w"} <= set(srcmap)
        gimp = srcmap["site:grid_import_w"]
        assert (gimp["group"], gimp["label"], gimp["unit"], gimp["type"], gimp["scale"]) == \
            ("Anlage", "Netzbezug-Leistung", "W", "int32", 1)
        assert srcmap["site:grid_export_w"]["label"] == "Netzeinspeise-Leistung"
        # ebenso die Speicherleistung (getrennt Laden/Entladen)
        for s_, lbl in (("site:battery_charge_w", "Speicher-Ladeleistung"), ("site:battery_discharge_w", "Speicher-Entladeleistung")):
            x = srcmap[s_]
            assert (x["group"], x["label"], x["unit"], x["type"], x["scale"]) == ("Anlage", lbl, "W", "int32", 1)
        # automatisch vergeben und Server einschalten
        r = await c.post("/api/modbus-server/auto", json={"mode": "rebuild", "config": {"enabled": True, "port": port}},
                         headers=H)
        assert r.status_code == 200, r.text
        v = r.json()
        assert v["status"]["running"] is True and v["added"] == len(src)
        regs = {x["source"]: x for x in v["registers"]}
        assert regs["sys:heartbeat"]["addr"] == 0 and regs["site:grid_power"]["addr"] == 100
        assert regs["site:grid_power"]["type"] == "int32" and regs["site_energy:grid_import"]["addr"] == 200
        assert regs["site:battery_soc"]["type"] == "int16" and regs["site:battery_soc"]["scale"] == 10
        # Wert in die Anlage schreiben und über TCP lesen (FC 3 und FC 4 identisch)
        ems.ctrl.site["grid_power"] = -2345.4
        ems.modbus_server.update()
        a = regs["site:grid_power"]["addr"]
        pdu = await _read(port, a, 2)
        assert pdu[0] == 3 and struct.unpack(">i", pdu[2:6])[0] == -2345
        assert await _read(port, a, 2, fc=4) == bytes([4]) + pdu[1:]
        # abgeleitet aus grid_power = −2345,4 (Einspeisung): Bezug 0 W, Einspeisung 2345 W, beide nicht-negativ
        imp_a, exp_a = regs["site:grid_import_w"]["addr"], regs["site:grid_export_w"]["addr"]
        assert struct.unpack(">i", (await _read(port, imp_a, 2))[2:6])[0] == 0
        assert struct.unpack(">i", (await _read(port, exp_a, 2))[2:6])[0] == 2345
        ems.ctrl.site["grid_power"] = 1800.0                 # Bezug
        ems.modbus_server.update()
        assert struct.unpack(">i", (await _read(port, imp_a, 2))[2:6])[0] == 1800
        assert struct.unpack(">i", (await _read(port, exp_a, 2))[2:6])[0] == 0
        # Speicher: + = Laden, − = Entladen; höchstens einer der beiden Werte ist größer 0, das Original bleibt
        bat_a, chg_a, dis_a = (regs[f"site:{k}"]["addr"] for k in ("battery_power", "battery_charge_w", "battery_discharge_w"))
        for power, charge, discharge in ((3200.0, 3200, 0), (-1750.0, 0, 1750), (0.0, 0, 0)):
            ems.ctrl.site["battery_power"] = power
            ems.modbus_server.update()
            got = [struct.unpack(">i", (await _read(port, x, 2))[2:6])[0] for x in (bat_a, chg_a, dis_a)]
            assert got == [power, charge, discharge]
        ems.ctrl.site["battery_power"] = None                # fehlt der Wert, fehlen auch die abgeleiteten
        assert ems.modbus_server.snapshot().get("site:battery_charge_w") is None
        assert ems.modbus_server.snapshot().get("site:battery_discharge_w") is None
        ems.ctrl.site["grid_power"] = -2345.4                # Ausgangswert wiederherstellen
        ems.modbus_server.update()
        assert (await _read(port, 0, 1, unit=99))[0] == 3            # jede Unit-ID wird beantwortet
        # Schreiben abgewiesen, Bereich überschritten
        r_, w_ = await asyncio.open_connection("127.0.0.1", port)
        w_.write(struct.pack(">HHHBBHH", 1, 0, 6, 1, 6, a, 5))
        await w_.drain()
        resp = await r_.readexactly(9)
        w_.close()
        assert resp[7] == 0x86 and resp[8] == 1
        assert (await _read(port, 9990, 20))[0] == 0x83
        # manuell ändern: Adresse, Typ, Faktor; doppelte Belegung wird abgelehnt
        cfg = (await c.get("/api/modbus-server", headers=H)).json()
        rows = [dict(x) for x in cfg["registers"]]
        for x in rows:
            if x["source"] == "site:grid_power":
                x.update(addr=500, type="float32", label="Netz")
        r = await c.put("/api/modbus-server", json={**cfg["config"], "registers": rows}, headers=H)
        assert r.status_code == 200, r.text
        ems.modbus_server.update()
        pdu = await _read(port, 500, 2)
        assert struct.unpack(">f", pdu[2:6])[0] == pytest.approx(-2345.4, abs=0.01)
        bad = [*rows, {"addr": 501, "source": "site:pv_power", "type": "int16", "scale": 1}]
        r = await c.put("/api/modbus-server", json={**cfg["config"], "registers": bad}, headers=H)
        assert r.status_code == 400 and "doppelt" in r.json()["detail"]
        # ergänzen hält bestehende Adressen
        r = await c.post("/api/modbus-server/auto", json={"mode": "append"}, headers=H)
        assert r.json()["added"] == 0
        assert {x["source"]: x["addr"] for x in r.json()["registers"]}["site:grid_power"] == 500
        # Exporte
        exp = {}
        for fmt in ("csv", "json", "homeassistant", "iobroker", "loxone"):
            r = await c.get(f"/api/modbus-server/export?format={fmt}&host=10.0.0.5", headers=H)
            assert r.status_code == 200, fmt
            assert "attachment" in r.headers["content-disposition"]
            exp[fmt] = r.content.decode("utf-8-sig")
        rows_csv = list(csv.reader(io.StringIO(exp["csv"]), delimiter=";"))
        assert rows_csv[0][0] == "Adresse" and len(rows_csv) == len(rows) + 1
        assert json.loads(exp["json"])["server"]["port"] == port
        ha = yaml.safe_load(exp["homeassistant"])["modbus"][0]
        assert ha["host"] == "10.0.0.5" and ha["port"] == port
        netz = next(s for s in ha["sensors"] if s["name"] == "Netz")
        assert netz["address"] == 500 and netz["data_type"] == "float32"
        soc = next(s for s in ha["sensors"] if s["address"] == regs["site:battery_soc"]["addr"])
        assert soc["scale"] == pytest.approx(0.1) and soc["device_class"] == "battery"
        io_lines = exp["iobroker"].strip().split("\n")
        assert io_lines[0].startswith("_address\tname") and len(io_lines) == len(rows) + 1
        root = ET.fromstring(exp["loxone"].encode("utf-8"))
        assert root.tag == "Modbus" and root.find("Info").get("templateType") == "7"
        cmds = {e.get("Title"): e for e in root.findall("ModbusCmd")}
        assert cmds["Netz"].get("ModbusAddress") == "500" and cmds["Netz"].get("ModbusDataType") == "36"
        for src_, unit_, hi in (("site:pv_power", "<v.3> kW", "1000"), ("ext:grid_target_w", "<v> W", "1"), ("site_energy:pv", "<v.3> kWh", "1000")):
            e = next(x for x in cmds.values() if x.get("Comment") == src_)
            assert (e.get("Unit"), e.get("SourceValHigh"), e.get("DestValHigh")) == (unit_, hi, "1")
        lsoc = next(e for e in cmds.values() if e.get("Comment") == "site:battery_soc")
        assert lsoc.get("ModbusDataType") == "33" and lsoc.get("SourceValHigh") == "10" and lsoc.get("DestValHigh") == "1"
        assert (await c.get("/api/modbus-server/export?format=xyz", headers=H)).status_code == 400
        # ausschalten
        r = await c.put("/api/modbus-server", json={**cfg["config"], "enabled": False, "registers": rows}, headers=H)
        assert r.json()["status"]["running"] is False
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)


async def test_relay_device_blocks(ems):
    from sim.simulator import Plant, serve
    port_sim = free_port()
    srv, task = await serve(port_sim, Plant(car=False), "127.0.0.1", quiet=True)
    try:
        transport = httpx.ASGITransport(app=create_app(ems))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"}, headers=H)
            for name, unit in (("Zähler", 3), ("Garage", 6)):
                drv = "eastron_sdm630" if unit == 3 else "siemens_pac2200"
                r = await c.post("/api/devices", json={"config": {"name": name, "driver": drv, "host": "127.0.0.1",
                                                                  "port": port_sim, "unit_id": unit}}, headers=H)
                assert r.status_code == 200, r.text
            await asyncio.sleep(1.5)
            v = (await c.post("/api/modbus-server/auto", json={"mode": "rebuild"}, headers=H)).json()
            by = {x["source"]: x for x in v["registers"]}
            sids = [d.series_id for d in ems.devices]
            a0 = by[f"dev:{sids[0]}:online"]["addr"]
            a1 = by[f"dev:{sids[1]}:online"]["addr"]
            assert a0 == 1000 and a1 == 1100
            assert f"dev:{sids[0]}:grid_power" in by and f"dev:{sids[0]}:energy:import" in by
            # Netzzähler: getrennte, nicht-negative Bezug-/Einspeise-Leistung je Gerät (für den EVU-Fronius-Zähler)
            gi, ge = f"dev:{sids[0]}:grid_import_w", f"dev:{sids[0]}:grid_export_w"
            assert gi in by and ge in by
            assert by[gi]["unit"] == "W" and by[gi]["type"] == "int32"
            assert all(1000 <= by[s]["addr"] < 1100 for s in by if s.startswith(f"dev:{sids[0]}:"))
            ems.modbus_server.update()
            t = {x["source"]: x for x in ems.modbus_server.table()}
            assert t[f"dev:{sids[0]}:online"]["value"] == 1 and t[f"dev:{sids[0]}:online"]["raw"] == [1]
            gp = t[f"dev:{sids[0]}:grid_power"]["value"]
            assert t[gi]["value"] == max(gp, 0.0) and t[ge]["value"] == max(-gp, 0.0)
            assert t[gi]["value"] >= 0 and t[ge]["value"] >= 0 and min(t[gi]["value"], t[ge]["value"]) == 0
            # Bezeichnungen folgen den Geräteeinstellungen, eigene Namen bleiben
            mbs, d0 = ems.modbus_server, ems.devices[0]
            src, on = f"dev:{sids[0]}:grid_power", f"dev:{sids[0]}:online"
            label = lambda s: {x["source"]: x["label"] for x in mbs.table()}[s]                 # noqa: E731
            old = label(src)
            other = next(x["source"].split(":")[2] for x in mbs.table() if x["source"].startswith(f"dev:{sids[0]}:")
                         and x["source"].count(":") == 2 and x["source"] not in (src, on))
            assert old.startswith("Zähler – ") and label(on) == "Zähler – online"
            assert label(gi) == "Zähler – Netzbezug-Leistung" and label(ge) == "Zähler – Netzeinspeise-Leistung"
            ems.db.set_meta(META_KEY, json.dumps({**json.loads(ems.db.get_meta(META_KEY)), "registers": [      # ältere Fassung ohne Kennzeichen
                {k: v for k, v in r.items() if k != "own"} for r in json.loads(ems.db.get_meta(META_KEY))["registers"]]}))
            cfg = d0.cfg.model_dump()
            r = await c.put(f"/api/devices/{d0.id}", json={"config": {**cfg, "name": "Hauptzähler"}}, headers=H)
            assert r.status_code == 200, r.text
            assert label(src) == old.replace("Zähler", "Hauptzähler", 1) and label(on) == "Hauptzähler – online"
            mbs.sync_labels()
            kept = {x["source"]: x for x in json.loads(ems.db.get_meta(META_KEY))["registers"]}
            assert kept[on]["label"] == "Hauptzähler – online" and kept[on]["own"] is False and "auto" not in kept[on]
            assert "Hauptzähler – online" in mbs.export("csv")[0]
            v = (await c.get("/api/modbus-server", headers=H)).json()
            rows = [{**x, "label": "Mein Netz", "own": True} if x["source"] == src else x for x in v["registers"]]
            await c.put("/api/modbus-server", json={**v["config"], "registers": rows}, headers=H)
            r = await c.put(f"/api/devices/{d0.id}", json={"config": {**cfg, "name": "Netz", "sensors": {
                other: {"label": "Mein Messwert"}}}}, headers=H)
            assert r.status_code == 200, r.text
            assert label(src) == "Mein Netz" and label(on) == "Netz – online"
            assert label(f"dev:{sids[0]}:{other}") == "Netz – Mein Messwert"
            rows = [{**x, "label": "", "own": False} if x["source"] == src else x for x in mbs.table()]
            await c.put("/api/modbus-server", json={**v["config"], "registers": rows}, headers=H)
            assert label(src) == old.replace("Zähler", "Netz", 1)
            # Gerät entfernt: Eintrag bleibt, wird als verwaist markiert
            await c.delete(f"/api/devices/{ems.devices[1].id}", headers=H)
            t = (await c.get("/api/modbus-server", headers=H)).json()["registers"]
            assert any(x["orphan"] and x["label"].startswith("Garage – ") for x in t if x["source"].startswith(f"dev:{sids[1]}:"))
    finally:
        task.cancel()
        srv.close()


async def test_battery_split_per_device(ems):
    from sim.simulator import Plant, serve
    port_sim = free_port()
    srv, task = await serve(port_sim, Plant(car=False), "127.0.0.1", quiet=True)
    try:
        transport = httpx.ASGITransport(app=create_app(ems))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"}, headers=H)
            for name, drv, unit in (("Hybrid", "sim_hybrid", 2), ("Zähler", "eastron_sdm630", 3)):
                r = await c.post("/api/devices", json={"config": {"name": name, "driver": drv, "host": "127.0.0.1",
                                                                  "port": port_sim, "unit_id": unit}}, headers=H)
                assert r.status_code == 200, r.text
            await asyncio.sleep(1.5)
            mbs, (hyb, meter) = ems.modbus_server, ems.devices
            assert hyb.state.online and meter.state.online
            bat, chg, dis = (f"dev:{hyb.series_id}:{k}" for k in ("battery_power", "battery_charge_w", "battery_discharge_w"))
            new = {"site:battery_charge_w", "site:battery_discharge_w", chg, dis}
            src = {s["source"]: s for s in mbs.sources()}
            assert new <= set(src)
            assert src[chg]["label"] == "Hybrid – Speicher-Ladeleistung" and src[dis]["label"] == "Hybrid – Speicher-Entladeleistung"
            assert all((src[s]["unit"], src[s]["type"], src[s]["scale"]) == ("W", "int32", 1) for s in (chg, dis))
            # Gerät ohne Speicher (reiner Zähler): keine der beiden Quellen
            assert f"dev:{meter.series_id}:grid_import_w" in src
            assert not any(s.startswith(f"dev:{meter.series_id}:battery_") for s in [*src, *mbs.snapshot()])
            # bestehende Liste ohne die neuen Werte, eine Adresse von Hand gesetzt: ergänzen ändert keine alte Adresse
            old = mbs.auto_assign(mbs.config(), "rebuild", [s for s in src if s not in new])
            next(x for x in old["registers"] if x["source"] == bat)["addr"] = 5000
            await mbs.save(old)
            before = {x["source"]: x["addr"] for x in mbs.config()["registers"]}
            assert before[bat] == 5000 and not new & set(before)
            r = await c.post("/api/modbus-server/auto", json={"mode": "append"}, headers=H)
            assert r.status_code == 200 and r.json()["added"] == len(new)
            after = {x["source"]: x["addr"] for x in r.json()["registers"]}
            assert set(after) == set(before) | new and {s: after[s] for s in before} == before
            # Werte passend zu battery_power, None bleibt None (nicht 0); ohne await kommt keine Abfrage dazwischen
            for power, want in ((2500.0, (2500.0, 0.0)), (-1800.5, (0.0, 1800.5)), (0.0, (0.0, 0.0)), (None, (None, None))):
                hyb.state.values = {**hyb.state.values, "battery_power": power}
                t = {x["source"]: x for x in mbs.table()}
                assert (t[chg]["value"], t[dis]["value"]) == want and t[bat]["value"] == power
                assert not t[chg]["orphan"] and not t[dis]["orphan"]
            assert t[chg]["label"] == "Hybrid – Speicher-Ladeleistung" and t[dis]["label"] == "Hybrid – Speicher-Entladeleistung"
            # eigener Messwert des Geräts unter demselben Schlüssel hat Vorrang und steht nur einmal in der Liste
            hyb.state.values = {**hyb.state.values, "battery_power": 2500.0, "battery_charge_w": 2466.0}
            vals = mbs.snapshot()
            assert vals[chg] == 2466.0 and vals[dis] == 0.0
            assert [s["source"] for s in mbs.sources()].count(chg) == 1
    finally:
        task.cancel()
        srv.close()


async def _req(port, pdu, unit=1):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(struct.pack(">HHHB", 9, 0, len(pdu) + 1, unit) + pdu)
    await w.drain()
    head = await r.readexactly(7)
    resp = await r.readexactly(struct.unpack(">H", head[4:6])[0] - 1)
    w.close()
    return resp


async def test_external_setpoints_via_modbus(ems):
    port = free_port()
    srv = ems.modbus_server
    assert {"ext:battery_power_w", "ext:pv_limit_pct"} <= {s["source"] for s in srv.sources()}
    cfg = srv.auto_assign({**srv.config(), "enabled": True, "port": port}, "rebuild",
                          ["ext:battery_power_w", "ext:pv_limit_pct", "site:grid_power"])
    regs = {r["source"]: r["addr"] for r in cfg["registers"]}
    assert regs["ext:battery_power_w"] == 400
    await srv.save(cfg)
    bat, pct, grid = regs["ext:battery_power_w"], regs["ext:pv_limit_pct"], regs["site:grid_power"]
    w32 = lambda v: struct.pack(">i", v)                         # noqa: E731
    # Schreiben noch nicht freigegeben → Ausnahme 1
    resp = await _req(port, struct.pack(">BHHB", 16, bat, 2, 4) + w32(-2500))
    assert resp == bytes([0x90, 1]) and ems.ctrl.external.get("battery_power_w", 0) is None
    await srv.save({**srv.config(), "write": True, "write_hosts": "127.0.0.1"})
    # FC 16: −2500 W entladen
    resp = await _req(port, struct.pack(">BHHB", 16, bat, 2, 4) + w32(-2500))
    assert resp == struct.pack(">BHH", 16, bat, 2)
    assert ems.ctrl.external.get("battery_power_w", 0) == -2500
    srv.update()
    pdu = await _read(port, bat, 2)
    assert struct.unpack(">i", pdu[2:6])[0] == -2500                 # gültige Vorgabe wird zurückgelesen
    # FC 6: PV-Grenze 55,5 % (Faktor 10)
    assert await _req(port, struct.pack(">BHH", 6, pct, 555)) == struct.pack(">BHH", 6, pct, 555)
    assert ems.ctrl.external.get("pv_limit_pct", 0) == pytest.approx(55.5)
    # außerhalb des Bereichs → Ausnahme 3, nur halber 32-Bit-Wert / Messwert-Register → Ausnahme 2
    assert await _req(port, struct.pack(">BHH", 6, pct, 1500)) == bytes([0x86, 3])
    assert await _req(port, struct.pack(">BHH", 6, bat, 1)) == bytes([0x86, 2])
    assert await _req(port, struct.pack(">BHHB", 16, grid, 2, 4) + w32(5)) == bytes([0x90, 2])
    assert ems.ctrl.external.get("battery_power_w", 0) == -2500
    # Kennwert „nicht verfügbar“ löscht die Vorgabe
    await _req(port, struct.pack(">BHHB", 16, bat, 2, 4) + bytes.fromhex("80000000"))
    assert ems.ctrl.external.get("battery_power_w", 0) is None
    assert srv.status()["last_write"]["value"] is None and srv.status()["writes"] == 3
    # andere Absenderadresse → abgewiesen
    await srv.save({**srv.config(), "write_hosts": "192.0.2.7"})
    assert await _req(port, struct.pack(">BHH", 6, pct, 100)) == bytes([0x86, 1])
    with pytest.raises(ValueError):
        srv.validate({**srv.config(), "write_hosts": "irgendwas"})
    await srv.save({**srv.config(), "enabled": False})
