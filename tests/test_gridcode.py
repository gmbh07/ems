"""Prüfprotokoll: SunSpec-Gridcode-Modelle lesen (nur lesend) und mit den NAK-Sollwerten vergleichen."""
import pytest

from ems import gridcode
from ems.config import Config, DeviceConfig
from ems.control.controller import Controller
from ems.device import Device
from ems.drivers.base import Driver
from ems.drivers.sunspec import SunSpecDriver


def s16(v):
    return v & 0xFFFF


def u32(v):
    return [(v >> 16) & 0xFFFF, v & 0xFFFF]


def txt(s, n):
    b = s.encode().ljust(n * 2, b"\0")
    return [int.from_bytes(b[i:i + 2], "big") for i in range(0, n * 2, 2)]


def m126(pts, ref=3):           # Volt-VAR: V in 0,1 %, VAr in 0,1 %
    curve = [len(pts), ref] + sum(([v, s16(q)] for v, q in pts), []) + [0] * (40 - 2 * len(pts)) + [0] * 8 + [0, 0, 0, 0]
    return [1, 1, 0, 0, 0, 1, 20, s16(-1), s16(-1), 0] + curve


def m132(pts):
    curve = [len(pts), 1] + sum(([v, s16(w)] for v, w in pts), []) + [0] * (40 - 2 * len(pts)) + [0] * 8 + [0, 0, 0, 0]
    return [1, 1, 0, 0, 0, 1, 20, s16(-1), s16(-1), 0] + curve


def m127(wgra, hzstr):          # WGra in 1 %/Hz, HzStr in 0,01 Hz
    return [wgra, s16(hzstr), 0, 0, 1, 0, 0, s16(-2), 0, 0]


def m70x_trip(pts, wide=False):  # Must Trip; V in 0,1 %, Tms in 0,01 s
    must = [len(pts)] + sum(((u32(x) if wide else [x]) + u32(t) for x, t in pts), [])
    empty = [0] + [0] * len(pts) * (4 if wide else 3)
    return [1, 0, 0, len(pts), 1, s16(-1 if not wide else -2), s16(-2)] + [1] + must + empty + empty


def m705(pts):
    head = [1, 0, 0, len(pts), 1] + u32(0) + u32(0) + [0, s16(-1), s16(-1), 0]
    # ActPt, DeptRef (3 = % VAMax), Pri, VRef, VRefAuto, VRefAutoEna, VRefAutoTms, RspTms (u32), ReadOnly
    return head + [len(pts), 3, 1, 1000, 1000, 0, 0] + u32(10) + [1] + sum(([v, s16(q)] for v, q in pts), [])


def m706(pts):
    head = [1, 0, 0, len(pts), 1] + u32(0) + u32(0) + [0, s16(-1), s16(-1), 0]
    return head + [len(pts), 0] + u32(10) + [1] + sum(([v, s16(w)] for v, w in pts), [])


class FakeConn:
    name = "fake"

    def __init__(self, models):
        regs = {40000: 0x5375, 40001: 0x6E53}
        addr = 40002
        for mid, data in models:
            regs[addr], regs[addr + 1] = mid, len(data)
            for i, v in enumerate(data):
                regs[addr + 2 + i] = v
            addr += 2 + len(data)
        regs[addr], regs[addr + 1] = 0xFFFF, 0
        self.regs, self.reads, self.writes = regs, 0, 0

    async def read(self, address, count, unit, fc="holding"):
        self.reads += 1
        assert count <= 125
        return [self.regs.get(address + i, 0) for i in range(count)]

    async def write(self, *a, **k):
        self.writes += 1
        raise AssertionError("darf nicht schreiben")


NAK = {"qu_ua": 92, "qu_ub": 96, "qu_uc": 105, "qu_ud": 108, "qu_q": 0.436, "pu_ua": 106, "pu_ub": 110,
       "lfsm_f": 50.2, "lfsm_droop": 5, "trip_ov2_u": 115, "trip_ov2_t": 0.1, "trip_ov1_u": 111, "trip_ov1_t": 60,
       "trip_uv1_u": 80, "trip_uv1_t": 1.5, "trip_uv2_u": 25, "trip_uv2_t": 0.5, "trip_of_f": 51.5, "trip_of_t": 0.1,
       "trip_uf_f": 47.5, "trip_uf_t": 0.1}


async def test_read_sunspec_1xx_and_compare():
    common = txt("Beispiel", 16) + txt("WR 10", 16) + [0] * 8 + txt("1.2.3", 8) + txt("SN0001", 16) + [1, 0]
    conn = FakeConn([
        (1, common), (103, [0] * 50),
        (126, m126([(900, 436), (920, 436), (960, 0), (1050, 0), (1080, -436), (1100, -436)])),
        (132, m132([(1000, 1000), (1080, 1000), (1100, 0)])),             # P(U) ab 108 % (alter Wert)
        (127, m127(40, 20)),                                                # 40 %/Hz ab +0,20 Hz → Statik 5 %
        (707, m70x_trip([(800, 150), (250, 50)])),
        (708, m70x_trip([(1150, 10), (1110, 6000)])),
        (710, m70x_trip([(5150, 10)], wide=True)),
    ])
    drv = SunSpecDriver(conn, 1, {})
    await drv.setup()
    r = await drv.read_gridcode()
    assert conn.writes == 0
    assert r["device"] == {"vendor": "Beispiel", "model": "WR 10", "version": "1.2.3", "serial": "SN0001"}
    assert r["qu"]["points"][1] == (92.0, 43.6) and r["qu"]["ref"] == "% VArAval"
    assert r["lfsm"]["start_hz"] == 50.2 and r["lfsm"]["droop_pct"] == 5.0
    rows = {x["label"]: x for x in gridcode.compare(NAK, r)}
    assert all(rows[f"Q(U) Punkt {k}"]["ok"] for k in "abcd") and rows["Q(U) aktiv"]["ok"]
    assert rows["P(U) Punkt a"]["ok"] is False                 # Gerät beginnt erst bei 108 %
    assert rows["P(U) Punkt b"]["ok"] is True
    assert rows["LFSM-O Beginn"]["ok"] and rows["LFSM-O Statik"]["ok"]
    assert rows["Überspannung U>>"]["ok"] and rows["Überspannung U>"]["ok"] and rows["Unterspannung U<"]["ok"]
    assert rows["Unterspannung U<<"]["ok"] and rows["Überfrequenz f>"]["ok"]
    assert rows["Unterfrequenz f<"]["ok"] is None and "nicht" in rows["Unterfrequenz f<"]["ist"]
    assert rows["10-min-Mittelwert U >"]["ok"] is None
    cfg = Config.model_validate({"nak": {"curves": NAK}})
    prot = gridcode.protocol(cfg, [{"id": "wr", "name": "WR", "read": r}], "admin")
    assert prot["devices"][0]["summary"]["bad"] == 1
    page = gridcode.render_html({**prot, "id": 1}, cfg)
    assert "weicht ab" in page and "SN0001" in page and page.count("<script") == 1        # nur der eigene Druckknopf


async def test_read_705_and_missing_models():
    conn = FakeConn([(1, [0] * 66), (103, [0] * 50), (705, m705([(920, 436), (960, 0), (1050, 0), (1080, -436)])),
                     (706, m706([(1060, 1000), (1100, 0)]))])
    drv = SunSpecDriver(conn, 1, {})
    await drv.setup()
    r = await drv.read_gridcode()
    assert r["qu"]["model"] == 705 and r["qu"]["points"][0] == (92.0, 43.6) and r["qu"]["ref"] == "% VAMax"
    rows = {x["label"]: x for x in gridcode.compare(NAK, r)}
    assert r["pu"]["model"] == 706 and r["pu"]["points"] == [(106.0, 100.0), (110.0, 0.0)]
    assert rows["Q(U) Punkt d"]["ok"] and rows["P(U) Punkt a"]["ok"] and rows["P(U) Punkt b"]["ok"]
    assert rows["LFSM-O Statik"]["ok"] is None


def test_parse_134_droop():
    curve = [3, 5000, 1000, 5020, 1000, 5120, 600] + [0] * 34 + [0] * 8 + [0] * 9
    regs = [1, 1, 0, 0, 0, 1, 20, s16(-2), s16(-1), 0] + curve
    r = gridcode.parse_134(regs)
    assert r["start_hz"] == 50.2 and r["droop_pct"] == pytest.approx(5.0)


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


async def test_grid_operator_reduced_charging_power():
    cfg = Config.model_validate({"site": {"control_point_w": 0}, "grid_operator": {
        "enabled": True, "debounce_s": 0, "inputs": [{"source": "dev:rse:di1"}],
        "stages": [{"label": "S_red", "when": ["on"], "ev_max_w": 4200}]}})
    wb = Device(DeviceConfig(id="wb", driver="x", host="h", kind="wallbox", loadpoint={"mode": "now", "phase_switching": True}),
                Drv({"charge"}, {"status": 2, "power": 11000, "max_current": 16, "phases": 3}))
    meter = Device(DeviceConfig(id="nz", driver="x", host="h", kind="meter", grid_meter=True), Drv(set(), {"power": 11000}))
    rse = Device(DeviceConfig(id="rse", driver="x", host="h", kind="meter"), Drv(set(), {"di1": 1}))
    ctl = Controller(cfg, [wb, meter, rse])
    await ctl.cycle()
    prm = [p for n, p in wb.driver.calls if n == "charge"][-1]
    assert prm["enabled"] and prm["phases"] == 3 and prm["amps"] == pytest.approx(6.1, abs=0.05)
    assert "reduziert" in wb.flex["note"]
    ctl.cfg.grid_operator.stages[0].ev_max_w = 3000             # reicht nicht für 3 × 6 A → einphasig 13 A
    await ctl.cycle()
    prm = [p for n, p in wb.driver.calls if n == "charge"][-1]
    assert prm["phases"] == 1 and prm["amps"] == pytest.approx(13.0, abs=0.1)
    ctl.cfg.grid_operator.stages[0].ev_max_w = 1000             # zu wenig → pausieren
    await ctl.cycle()
    assert [p for n, p in wb.driver.calls if n == "charge"][-1]["enabled"] is False


async def test_protocol_api(tmp_path):
    import httpx

    from ems.api import create_app
    from ems.app import EmsApp

    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}, "system": {"demo_port": 5334}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(app)), base_url="http://t",
                                 headers={"X-Requested-With": "ems"}) as c:
        assert (await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"})).status_code == 200
        await c.put("/api/settings/nak", json={"enabled": True, "curves": NAK, "ev_max_kw": 11, "ev_contact_required": True})
        r = await c.post("/api/nak/protocol")
        assert r.status_code == 200, r.text
        pid = r.json()["id"]
        lst = (await c.get("/api/nak/protocols")).json()
        assert lst[0]["id"] == pid
        page = await c.get(f"/api/nak/protocol/{pid}?format=html")
        assert page.status_code == 200 and "Prüfprotokoll" in page.text and "text/html" in page.headers["content-type"]
        st = (await c.get("/api/nak")).json()
        keys = {i["key"]: i for i in st["check"]["items"]}
        assert keys["ev_contact"]["state"] == "err" and st["protocol"]["id"] == pid and st["tor_defaults"]["pu_ua"] == 106
        assert (await c.delete(f"/api/nak/protocol/{pid}")).status_code == 200
        assert (await c.get(f"/api/nak/protocol/{pid}")).status_code == 404
    await app.stop()
