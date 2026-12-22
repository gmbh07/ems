"""Geräte → Zuordnung: Datenpunkte den Funktionen zuweisen."""
import pytest

from ems.assign import apply_points, change_config, counts
from ems.config import Config, PointMap
from ems.control.controller import Controller
from tests.test_device_function import _dev
from tests.test_oemag import H, client  # noqa: F401  (Fixture)

META = {"a": {"unit": "kW"}, "b": {"unit": "W"}, "c": {"unit": "W"}}
LAST = {"a": 3.0, "b": 500.0, "c": 200.0, "soc2": 55.0}


def _pts(**kw):
    return {k: PointMap(**v) for k, v in kw.items()}


def test_apply_points():
    vals = {"pv_power": 1000.0, "battery_power": 0.0, "ac_power": 1000.0, "grid_power": 10.0, "battery_soc": 50.0}
    r = apply_points("ems", _pts(pv_power={"source": "a"}, battery_power={"source": "b", "minus": "c"},
                                 battery_soc={"source": "soc2"}), vals, LAST, META)
    assert r["pv_power"] == 3000 and r["battery_power"] == 300 and r["battery_soc"] == 55
    assert r["ac_power"] == 2700 and r["grid_power"] == 10 and vals["pv_power"] == 1000    # Original unverändert
    # fehlender Datenpunkt: kein Wert statt eines falschen
    r = apply_points("ems", _pts(grid_power={"source": "b", "minus": "weg"}), vals, LAST, META)
    assert r["grid_power"] is None and r["ac_power"] == 1000
    r = apply_points("ems", _pts(battery_power={"invert": True}, pv_power={"source": "-"}), {**vals, "battery_power": 400.0}, LAST, META)
    assert r["battery_power"] == -400 and r["pv_power"] is None and r["ac_power"] == 400
    # Wechselrichter mit gemessener AC-Leistung behält sie, ohne wird die PV-Leistung verwendet
    assert apply_points("inverter", _pts(pv_power={"source": "a"}), {"ac_power": 2900.0}, LAST, META)["ac_power"] == 2900
    assert apply_points("inverter", _pts(pv_power={"source": "a"}), {}, LAST, META)["ac_power"] == 3000


def test_change_config_counts():
    ems = {"function": "monitor", "options": {"use_pv": 0, "use_battery": 0}}
    assert counts("ems", ems) == {"grid": False, "pv": False, "battery": False}
    c = change_config("ems", ems, {"counts": {"battery": True}})            # nur der Speicher zählt
    assert c["function"] == "flow" and c["flow_battery"] and not c["flow_pv"] and c["options"] == {"use_pv": 0, "use_battery": 1}
    c = change_config("ems", c, {"counts": {"battery": False}})
    assert c["function"] == "monitor"
    m = change_config("meter", {"meter": {"role": "grid", "limit_w": 5000}, "grid_meter": True}, {"counts": {"grid": False, "load": True}, "role": "consumer"})
    assert m["meter"] == {"role": "consumer", "limit_w": 5000} and not m["grid_meter"] and counts("meter", m)["load"]
    same = {"function": "flow", "meter": {"role": "pv"}}
    assert change_config("meter", same, {"counts": {"load": False}}) == same
    with pytest.raises(ValueError):
        change_config("ems", {}, {"points": {"pv_power": {"source": "x y"}}})
    with pytest.raises(ValueError):
        change_config("ems", {}, {"points": {"unsinn": {"source": "x"}}})
    assert change_config("ems", {"points": {"pv_power": {"source": "a"}}}, {"points": {"pv_power": None}})["points"] == {}


async def test_points_reach_site_values():
    ext = _dev("s1", "ems", {"pv_power": 100.0, "ac_power": 100.0, "imp": 700.0, "exp": 200.0, "pv2": 4000.0}, grid_meter=True,
               points={"grid_power": {"source": "imp", "minus": "exp"}, "pv_power": {"source": "pv2"}})
    ctl = Controller(Config(), [ext])
    await ctl.cycle()
    assert ctl.site["grid_power"] == 500 and ctl.site["pv_power"] == 4000 and ctl.site["load_power"] == 4500
    ext.cfg.invert_grid = True
    await ctl.cycle()
    await ctl.cycle()
    assert ctl.site["grid_power"] == -500 and ext.auto_values["pv_power"] == 100          # Automatik bleibt sichtbar


async def test_assignments_api(client):  # noqa: F811
    async def add(cfg):
        return (await client.post("/api/devices", json={"config": {"host": "127.0.0.1", "port": 1, **cfg}}, headers=H)).json()["id"]
    m = await add({"name": "Zähler", "driver": "siemens_pac2200", "kind": "meter"})
    w = await add({"name": "WR", "driver": "sunspec", "kind": "inverter"})
    d = {x["id"]: x for x in (await client.get("/api/assignments")).json()["devices"]}
    assert d[m]["counts"] == {"grid": False, "load": False} and d[w]["points"] == {}
    ch = [{"id": m, "counts": {"grid": True}, "invert_grid": True},
          {"id": w, "counts": {"pv": True}, "points": {"ac_power": {"source": "power_x"}}, "parent_meter": m,
           "sensors": {"temperature": {"record": True, "dashboard": True}}}]
    r = await client.put("/api/assignments", json={"changes": ch}, headers=H)
    assert r.status_code == 200, r.text
    d = {x["id"]: x for x in (await client.get("/api/assignments")).json()["devices"]}
    assert d[m]["counts"]["grid"] and d[m]["role"] == "grid" and d[m]["invert_grid"]
    assert d[w]["counts"] == {"grid": False, "pv": True, "battery": False} and d[w]["points"]["ac_power"]["source"] == "power_x"
    assert d[w]["parent_meter"] == m and d[w]["sensors"]["temperature"]["dashboard"]
    # ein Fehler: nichts wird gespeichert
    bad = [{"id": m, "invert_grid": False}, {"id": w, "parent_meter": "gibtsnicht"}]
    assert (await client.put("/api/assignments", json={"changes": bad}, headers=H)).status_code in (400, 422)
    assert (await client.put("/api/assignments", json={"changes": [{"id": "x"}]}, headers=H)).status_code == 404
    d = {x["id"]: x for x in (await client.get("/api/assignments")).json()["devices"]}
    assert d[m]["invert_grid"]
    # anderes Profil: Datenpunkte heißen anders, die Zuordnung wird zurückgesetzt
    cfg = next(x for x in (await client.get("/api/devices")).json() if x["id"] == w)["config"]
    assert (await client.put(f"/api/devices/{w}", json={"config": {**cfg, "driver": "fronius_ohmpilot", "kind": "heater"}}, headers=H)).status_code == 200
    d = {x["id"]: x for x in (await client.get("/api/assignments")).json()["devices"]}
    assert d[w]["points"] == {}
    await client.post("/api/users", json={"username": "gast", "password": "geheim456", "role": "viewer"}, headers=H)
    await client.post("/api/auth/login", json={"username": "gast", "password": "geheim456"}, headers=H)
    assert (await client.get("/api/assignments")).status_code == 403
