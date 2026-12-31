import pytest

from ems import expr
from ems.control.allocator import BatteryUnit, PvUnit, allocate_battery, allocate_pv, waterfill
from ems.drivers.profile_driver import PROFILE_DIR, load_profile
from ems.modbus import decode, encode


def test_codec_roundtrip():
    for dtype, val in [("u16", 1234), ("i16", -1234), ("u32", 123456), ("i32", -123456), ("f32", 1.5)]:
        for wo in ("big", "little"):
            assert decode(encode(val, dtype, wo), dtype, wo) == pytest.approx(val)


def test_codec_nan_and_clamp():
    assert decode([0x8000], "i16") is None
    assert decode([0xFFFF, 0xFFFF], "u32") is None
    assert encode(-5, "u16") == [0]
    assert encode(70000, "u16") == [0xFFFF]


def test_expr():
    env = {"a": 10, "b": None, "st": 0b110}
    assert expr.evaluate("a * 2 + 1", env) == 21
    assert expr.evaluate("b + 1", env) is None
    assert expr.evaluate("nz(b) + 1", env) == 1
    assert expr.evaluate("1 if st & 2 else -1", env) == 1
    assert expr.evaluate("0xAA if a > 0 else 0xBB", env) == 0xAA
    with pytest.raises(expr.ExprError):
        expr.evaluate("__import__('os')", env)
    with pytest.raises(expr.ExprError):
        expr.evaluate("a.__class__", env)


def test_waterfill_caps():
    a = waterfill(10000, {"x": 1, "y": 1}, {"x": 2000, "y": 20000})
    assert a["x"] == pytest.approx(2000) and a["y"] == pytest.approx(8000)


def test_pv_proportional():
    units = [PvUnit("a", 10000, 10000, None), PvUnit("b", 5000, 5000, None)]
    a = allocate_pv(6000, units)
    assert a["a"] == pytest.approx(4000) and a["b"] == pytest.approx(2000)


def test_pv_redistributes_unused_share():
    # b ist verschattet (produziert nur 500 W bei 3000 W Grenze), Rest soll an a gehen
    units = [PvUnit("a", 10000, 6000, 6000), PvUnit("b", 5000, 500, 3000)]
    a = allocate_pv(9000, units)
    assert sum(a.values()) == pytest.approx(9000)
    assert a["b"] < 1500 and a["a"] > 7000


def test_pv_unused_reserve_goes_to_the_braked_one():
    # b ist verschattet und nutzt seine Reserve nicht: mit Netzzähler bekommt a sie dazu, ohne bleibt die Summe == total
    units = [PvUnit("a", 10000, 8000, 8000), PvUnit("b", 5000, 500, 700)]
    strict, meter = allocate_pv(8500, units), allocate_pv(8500, units, strict=False)
    assert sum(strict.values()) == pytest.approx(8500) and strict["b"] == pytest.approx(700)
    assert meter["b"] == strict["b"] and meter["a"] == pytest.approx(8000)
    # beide gebremst oder beide im Hochfahren: keine Leistung über total hinaus
    for u in ([PvUnit("a", 10000, 5000, 5000), PvUnit("b", 5000, 2500, 2500)], [PvUnit("a", 10000, 500, 6000), PvUnit("b", 5000, 300, 3000)]):
        assert sum(allocate_pv(6000, u, strict=False).values()) == pytest.approx(6000)
    # plötzlich viel weniger erlaubt: die Reserve ist dann nicht frei
    assert sum(allocate_pv(1000, units, strict=False).values()) == pytest.approx(1000)


def test_pv_allocation_does_not_jump():
    # Der Anteil des Verschatteten bleibt von Zyklus zu Zyklus gleich (früher sprang er in jedem zweiten auf die volle Nennleistung)
    lim, seen = {"a": 8000.0, "b": 700.0}, []
    for _ in range(6):
        actual = {"a": min(10000.0, lim["a"]), "b": min(500.0, lim["b"])}
        lim = allocate_pv(sum(actual.values()), [PvUnit("a", 10000, actual["a"], lim["a"]), PvUnit("b", 5000, actual["b"], lim["b"])], strict=False)
        seen.append(round(lim["b"]))
    assert set(seen) == {700} and lim["a"] == pytest.approx(8000)


def test_battery_soc_limits_and_balance():
    units = [BatteryUnit("full", 95, 10, 95, 5000, 5000), BatteryUnit("half", 50, 10, 95, 5000, 5000),
             BatteryUnit("low", 20, 10, 95, 5000, 5000)]
    ch = allocate_battery(6000, units)
    assert ch["full"] == 0 and ch["low"] > ch["half"] > 0
    assert sum(ch.values()) == pytest.approx(6000)
    dis = allocate_battery(-6000, units)
    assert dis["full"] < dis["half"] < dis["low"] < 0 or dis["full"] < dis["half"]
    assert sum(dis.values()) == pytest.approx(-6000)


def test_battery_capped():
    units = [BatteryUnit("a", 50, 10, 95, 3000, 3000), BatteryUnit("b", 50, 10, 95, 2000, 2000)]
    assert sum(allocate_battery(20000, units).values()) == pytest.approx(5000)


@pytest.mark.parametrize("path", sorted(PROFILE_DIR.glob("*.yaml")), ids=lambda p: p.stem)
def test_profiles_load(path):
    prof = load_profile(path)
    assert prof["points"] and prof["values"]
    for v in prof["values"].values():
        if isinstance(v, str) and v in prof["points"]:
            continue
