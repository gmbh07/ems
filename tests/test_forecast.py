"""PV-Prognose: Leistungsmodell, Kalibrierung, Verbrauchsprofil, Speicherplanung und Regelung."""
import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from ems.config import Config, ForecastConfig
from ems.control.controller import Controller
from ems.db import Database
from ems.forecast import (
    ForecastError,
    ForecastService,
    calibration,
    combine,
    consumption_profile,
    plan_battery,
    plane_power,
)

H = 3600
UTC = ZoneInfo("UTC")


def test_plane_power_and_combine():
    # 1000 W/m², Luft -6,25 °C -> Zelle 25 °C -> kWp × Wirkungsgrad
    assert plane_power(1000, -6.25, 5.0, 0.86) == pytest.approx(5000 * 0.86, rel=1e-6)
    assert plane_power(1000, 30, 5.0, 0.86) < 5000 * 0.86          # warm -> weniger
    assert plane_power(0, 20, 5, 0.86) == 0 and plane_power(None, 20, 5, 0.86) == 0
    planes = [{"kwp": 4.0}, {"kwp": 2.0}]
    series = [{"time": [H, 2 * H], "gti": [500, 800], "temp": [10, 10]},
              {"time": [H, 2 * H], "gti": [200, 100], "temp": [10, 10]}]
    out = combine(planes, series, 0.9, ac_limit_w=2500)
    assert set(out) == {0, H}                    # Stundenbeginn = Zeitpunkt - 1 h
    assert out[0] < 2500 and out[H] == 2500      # begrenzt auf Wechselrichterleistung


def test_calibration_ignores_curtailed_hours():
    fc = {h * H: 4000.0 for h in range(30)}
    measured = {h * H: (3000.0 if h % 3 else 1500.0) for h in range(30)}   # jede 3. Stunde abgeregelt
    f, n = calibration(fc, measured, kwp=5, now=40 * H)
    assert n == 30 and f == pytest.approx(0.75)
    assert calibration(fc, {0: 100.0}, kwp=5, now=40 * H) == (1.0, 1)          # zu wenig Daten
    big = {h * H: 9000.0 for h in range(30)}
    assert calibration(fc, big, kwp=5, now=40 * H)[0] == 1.5                  # begrenzt


def test_consumption_profile_weekday_weekend():
    mon = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())        # Montag
    sat = int(datetime(2026, 6, 6, tzinfo=UTC).timestamp())
    rows = [{"bucket": mon + 8 * H, "wh": 600}, {"bucket": mon + 7 * 86400 + 8 * H, "wh": 400},
            {"bucket": sat + 8 * H, "wh": 1500}]
    p = consumption_profile(rows, UTC, base_w=300)
    assert p[(False, 8)] == 500 and p[(True, 8)] == 1500
    assert p[(False, 3)] == 300                                    # keine Daten -> Grundlast


def day_hours(t0, pv_by_hour, load=500.0, days=2):
    return [(t0 + h * H, pv_by_hour(h % 24), load) for h in range(24 * days)]


def sun(peak):
    return lambda h: max(0.0, peak * (1 - abs(h - 12) / 5)) if 7 <= h <= 17 else 0.0


def test_plan_battery_bridge_and_surplus():
    t0 = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())
    hours = day_hours(t0, sun(5000))
    # 22:00: Nacht bis zum Überschuss am nächsten Vormittag überbrücken
    p = plan_battery(hours, t0 + 22 * H, UTC, safety=1.0)
    assert p["remaining_surplus"] == 0
    assert p["bridge_need"] >= 4500                # ~10 h × 500 W bis zum Überschuss
    assert p["next_surplus"] > 15000
    # 9:00: restlicher Überschuss des Tages
    p9 = plan_battery(hours, t0 + 9 * H, UTC, safety=1.0)
    assert p9["remaining_surplus"] > 10000 and p9["bridge_need"] == 0
    # Sicherheitsfaktor wirkt
    assert plan_battery(hours, t0 + 9 * H, UTC, safety=0.5)["remaining_surplus"] < p9["remaining_surplus"]


def test_grid_charge_target_and_delay_from_forecast():
    cfg = Config(forecast=ForecastConfig(enabled=True, adapt_grid_charge=True, adapt_charge_delay=True,
                                         delay_margin_pct=30))
    c = Controller(cfg, [])
    energy = {"capacity_wh": 10000, "free_wh": 6000, "usable_wh": 2000, "min_soc": 10, "max_soc": 100}
    # sonniger Tag: 12 kWh Überschuss -> nur Bedarf bis zum Überschuss laden (3 kWh -> 40 %)
    assert c._grid_charge_target(80, {"bridge_need": 3000, "next_surplus": 12000}, energy) == 40
    # trüb: Überschuss 2 kWh -> Platz 20 % freihalten
    assert c._grid_charge_target(90, {"bridge_need": 1000, "next_surplus": 2000}, energy) == 80
    # Bedarf geht vor (Eigenbedarf decken), höchstens eingestelltes Ziel
    assert c._grid_charge_target(50, {"bridge_need": 8000, "next_surplus": 12000}, energy) == 50
    assert c._grid_charge_target(80, None, energy) == 80
    # Verzögern nur, wenn der Rest-Überschuss die Lücke + 30 % deckt
    assert c._forecast_delay(50, {"remaining_surplus": 8000}, energy)
    assert c._forecast_delay(50, {"remaining_surplus": 7000}, energy) is None
    assert c._forecast_delay(10, {"remaining_surplus": 20000}, energy) is None     # unter Mindest-SOC
    cfg.forecast.adapt_charge_delay = False
    assert c._forecast_delay(50, {"remaining_surplus": 20000}, energy) is None


def open_meteo(req: httpx.Request) -> httpx.Response:
    if "nominatim" in req.url.host:
        assert req.headers["user-agent"].startswith("ems-")
        return httpx.Response(200, json=[{"display_name": "Musterweg 1, Musterstadt", "lat": "47.1",
                                          "lon": "15.2"}])
    q = dict(req.url.params)
    assert q["hourly"] == "global_tilted_irradiance,temperature_2m" and q["timeformat"] == "unixtime"
    gti = 600 if q["azimuth"] == "0" else 300
    t0 = int(datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    times = [t0 + h * H for h in range(1, 49)]
    return httpx.Response(200, json={"hourly": {"time": times,
                                                "global_tilted_irradiance": [gti if 8 <= (t // H) % 24 <= 16 else 0
                                                                             for t in times],
                                                "temperature_2m": [15] * len(times)}})


def test_service_refresh_and_geocode(tmp_path):
    db = Database(tmp_path / "t.db")
    cfg = ForecastConfig(enabled=True, latitude=47.1, longitude=15.2, calibrate=False,
                         planes=[{"name": "Süd", "kwp": 5, "tilt": 30, "azimuth": 0},
                                 {"name": "West", "kwp": 3, "tilt": 30, "azimuth": 90}])
    svc = ForecastService(db, lambda: cfg, lambda: "UTC")
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(open_meteo),
                                                   headers={"User-Agent": "ems-test"})
    res = asyncio.run(svc.geocode("Musterweg 1"))
    assert res == [{"name": "Musterweg 1, Musterstadt", "lat": 47.1, "lon": 15.2}]
    st = asyncio.run(svc.refresh())
    assert st["today_kwh"] > 15 and st["tomorrow_kwh"] == pytest.approx(st["today_kwh"], rel=0.01)
    assert len(st["series"]) == 48 and st["plan"] is not None
    # Cache übersteht einen Neustart
    svc2 = ForecastService(db, lambda: cfg, lambda: "UTC")
    assert svc2.active and svc2.day_kwh(0) == pytest.approx(svc.day_kwh(0))
    json.dumps(svc2.status())
    cfg.planes = []
    with pytest.raises(ForecastError):
        asyncio.run(svc.refresh())


def test_custom_colors_validated():
    from ems.config import SystemConfig
    assert SystemConfig(colors={"battery_discharge": "#6A4CE2"}).colors == {"battery_discharge": "#6a4ce2"}
    for bad in ({"battery_discharge": "red"}, {"Bad-Key": "#000000"}, {"pv": "#12345"}):
        with pytest.raises(ValueError):
            SystemConfig(colors=bad)


def test_forecast_log_and_accuracy(tmp_path):
    db = Database(tmp_path / "a.db")
    cfg = ForecastConfig(enabled=True, latitude=47.1, longitude=15.2, planes=[{"kwp": 5}])
    svc = ForecastService(db, lambda: cfg, lambda: "UTC")
    day0 = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())
    hours = [day0 + h * H for h in range(10 * 24)]
    sunny = {b: (2000.0 if 8 <= (b // H) % 24 <= 15 else 0.0) for b in hours}        # 16 kWh je Tag
    # Tag für Tag: am Vorabend und zu jeder Stunde wird die Prognose festgehalten
    for d in range(9):
        svc.raw = sunny
        for h in range(24):
            svc.log_forecast(now=day0 + d * 86400 + h * H + 60)
    # gemessen: 20 % weniger als prognostiziert
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)",
                   [("site:pv", b, w * 0.8) for b, w in sunny.items() if w and b < day0 + 9 * 86400])
    acc = svc.accuracy(days=30, now=day0 + 9 * 86400 + 3600)
    full = [d for d in acc["days"] if d["dayahead_kwh"] is not None]
    assert len(acc["days"]) == 9 and len(full) == 8                    # erster Tag ohne Vortagsprognose
    assert full[0]["actual_kwh"] == pytest.approx(12.8) and full[0]["dayahead_kwh"] == pytest.approx(16)
    assert full[0]["dayahead_dev_pct"] == pytest.approx(25)
    s = acc["summary"]["dayahead"]
    assert s["days"] == 8 and s["bias_pct"] == pytest.approx(25) and s["within20_pct"] == 0
    assert acc["summary"]["model"]["bias_pct"] == pytest.approx(25)
    assert "über der Messung" in acc["hint"]
    assert ForecastService(db, lambda: cfg, lambda: "UTC").accuracy(days=1, now=day0)["days"] == []


def _meteo_range(request):
    """Wie open_meteo, aber auch für start_date/end_date (Wetterarchiv)."""
    q = request.url.params
    if "start_date" not in q:
        return open_meteo(request)
    d0 = datetime.fromisoformat(q["start_date"]).replace(tzinfo=UTC)
    d1 = datetime.fromisoformat(q["end_date"]).replace(tzinfo=UTC)
    times = list(range(int(d0.timestamp()) + H, int(d1.timestamp()) + 25 * H, H))
    gti = 600 if float(q["azimuth"]) == 0 else 300
    return httpx.Response(200, json={"hourly": {"time": times,
                                                "global_tilted_irradiance": [gti if 8 <= (t // H) % 24 <= 16 else 0
                                                                             for t in times],
                                                "temperature_2m": [15] * len(times)}})


def test_plane_validity_and_recalculate(tmp_path):
    from ems.config import PvPlane
    with pytest.raises(ValueError):
        PvPlane(kwp=1, valid_from="2026-05-02", valid_to="2026-05-01")
    assert PvPlane(kwp=1, valid_from="2026-05-02").valid_on("2026-05-01") is False

    db = Database(tmp_path / "r.db")
    cfg = ForecastConfig(enabled=True, latitude=47.1, longitude=15.2, calibrate=False,
                         planes=[{"name": "Süd", "kwp": 5, "tilt": 30, "azimuth": 0}])
    svc = ForecastService(db, lambda: cfg, lambda: "UTC")
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(_meteo_range))
    t0 = int(datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    today = datetime.fromtimestamp(t0, UTC).date()
    asyncio.run(svc.refresh())
    later = t0 + 48 * H
    svc.log_forecast(now=later)

    def model(day_offset):
        a = t0 + day_offset * 86400
        return db.query("SELECT SUM(wh) AS s FROM forecast_log WHERE kind='model' AND bucket >= ? AND bucket < ?",
                        (a, a + 86400))[0]["s"] or 0.0
    before = model(0)
    assert before > 8000 and db.query("SELECT COUNT(*) AS n FROM forecast_wx")[0]["n"] > 0

    # Tippfehler korrigiert (5 → 10 kWp): ohne Neuberechnung bleiben alte Modellwerte unverändert
    cfg.planes = [PvPlane(name="Süd", kwp=10, tilt=30, azimuth=0)]
    svc.raw = {b: v * 2 for b, v in svc.raw.items()}
    svc.log_forecast(now=later)
    assert model(0) == pytest.approx(before)
    # ausdrücklich neu berechnen
    res = asyncio.run(svc.recalculate(today.isoformat(), today.isoformat(), now=later))
    assert res["rows"] > 0 and res["skipped"] == 0
    assert model(0) == pytest.approx(2 * before, rel=0.01)

    # Modultausch: Westfläche erst ab morgen gültig; heute bleibt, morgen kommt die Westfläche dazu
    tomorrow = (today + timedelta(days=1)).isoformat()
    cfg.planes = [PvPlane(name="Süd", kwp=10, tilt=30, azimuth=0),
                  PvPlane(name="West", kwp=4, tilt=30, azimuth=90, valid_from=tomorrow)]
    m1_before = model(1)
    res = asyncio.run(svc.recalculate(today.isoformat(), tomorrow, now=later))
    assert res["fetched"] >= 1 and res["skipped"] == 0
    assert model(0) == pytest.approx(2 * before, rel=0.01)
    assert model(1) > m1_before * 1.1
    with pytest.raises(ForecastError):
        asyncio.run(svc.recalculate(tomorrow, today.isoformat()))
