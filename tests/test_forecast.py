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


# ---------------------------------------------------------------------------- mehrere Quellen
def _multi_transport(fail=()):
    """Open-Meteo je Modell mit anderer Einstrahlung (ICON-D2 nur 24 h), Forecast.Solar mit Wh je Stunde."""
    t0 = int(datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    calls = []

    def handler(req: httpx.Request):
        calls.append(str(req.url))
        if req.url.host == "api.forecast.solar":
            if "fsolar" in fail:
                return httpx.Response(429, json={"message": {"code": 429}})
            # Pfad: /estimate/lat/lon/neigung/azimut/kwp
            parts = req.url.path.split("/")
            assert parts[1] == "estimate" and parts[4] == "30" and parts[5] == "0" and float(parts[6]) == 5
            periods = {}
            for h in range(48):
                t = datetime.fromtimestamp(t0 + (h + 1) * H, UTC).strftime("%Y-%m-%d %H:%M:%S")
                periods[t] = 2500 if 8 <= h % 24 <= 16 else 0
            return httpx.Response(200, json={"result": {"watt_hours_period": periods},
                                             "message": {"info": {"timezone": "UTC"}}})
        q = dict(req.url.params)
        model = q.get("models", "best_match")
        if model in fail:
            return httpx.Response(500, json={"reason": "kaputt"})
        n = 24 if model == "icon_d2" else 48
        gti = {"best_match": 600, "icon_d2": 400}.get(model, 600)
        times = [t0 + h * H for h in range(1, 49)]
        vals = [(gti if 8 <= (t // H) % 24 <= 16 else 0) if i < n else None for i, t in enumerate(times)]
        key = "global_tilted_irradiance" if model == "best_match" else f"global_tilted_irradiance_{model}"
        return httpx.Response(200, json={"hourly": {"time": times, key: vals, "temperature_2m": [15] * 48}})
    return handler, calls, t0


def test_multi_source_blend_and_failover(tmp_path):
    from ems.forecast import blend, parse_fsolar
    db = Database(tmp_path / "m.db")
    cfg = ForecastConfig(enabled=True, latitude=47.1, longitude=15.2, calibrate=False, models=["best_match", "icon_d2"],
                         forecast_solar=True, planes=[{"name": "Süd", "kwp": 5, "tilt": 30, "azimuth": 0}])
    svc = ForecastService(db, lambda: cfg, lambda: "UTC")
    handler, calls, t0 = _multi_transport()
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    st = asyncio.run(svc.refresh())
    assert st["multi"] and {s["id"] for s in st["sources"]} == {"om:best_match", "om:icon_d2", "fsolar"}
    assert "Forecast.Solar" in st["attribution"] and "Open-Meteo" in st["attribution"]
    noon, noon2 = t0 + 12 * H, t0 + 36 * H
    a, b, c = (svc.sources[s]["raw"][noon] for s in ("om:best_match", "om:icon_d2", "fsolar"))
    assert c == 2500 and a > b > 0
    assert svc.power_at(noon) == pytest.approx((a + b + c) / 3)         # gleiche Gewichte ohne Kennzahlen
    assert noon2 not in svc.sources["om:icon_d2"]["raw"]                # ICON-D2 nur 2 Tage
    assert svc.power_at(noon2) == pytest.approx((svc.sources["om:best_match"]["raw"][noon2] + 2500) / 2)
    # Forecast.Solar wird wegen des Abruflimits nicht bei jeder Aktualisierung abgefragt
    n = sum("forecast.solar" in u for u in calls)
    asyncio.run(svc.refresh())
    assert sum("forecast.solar" in u for u in calls) == n
    # Ausfall einer Quelle: die übrigen rechnen weiter, Meldung nennt die Quelle
    handler2, _, _ = _multi_transport(fail=("icon_d2",))
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler2))
    st = asyncio.run(svc.refresh())
    assert "DWD ICON-D2" in st["error"] and svc.power_at(noon) > 0
    # alle aus: Fehler, letzte Werte bleiben erhalten
    handler3, _, _ = _multi_transport(fail=("best_match", "icon_d2", "fsolar"))
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler3))
    asyncio.run(svc.refresh())                       # Werte aus dem Cache der Quellen tragen weiter
    assert svc.power_at(noon) > 0
    # Hilfsfunktionen
    assert blend({"x": {1: 100.0}, "y": {1: 300.0, 2: 50.0}}, {"x": 2.0}, {"x": 3.0, "y": 1.0}) == {1: 225.0, 2: 50.0}
    p = parse_fsolar({"result": {"watt_hours_period": {"2026-06-01 08:00:00": 100, "2026-06-01 08:30:00": 200,
                                                       "2026-06-01 09:00:00": 300}},
                      "message": {"info": {"timezone": "Europe/Vienna"}}}, "UTC")
    b8 = int(datetime(2026, 6, 1, 8, tzinfo=ZoneInfo("Europe/Vienna")).timestamp())
    assert p == {b8 - H: 100, b8: 500}


def test_weights_follow_measured_accuracy(tmp_path):
    """Die Quelle, deren festgehaltene Prognose näher an der Messung lag, bekommt das größere Gewicht."""
    db = Database(tmp_path / "w.db")
    cfg = ForecastConfig(enabled=True, latitude=47.1, longitude=15.2, calibrate=False, models=["best_match", "icon_d2"],
                         planes=[{"name": "Süd", "kwp": 5, "tilt": 30, "azimuth": 0}])
    svc = ForecastService(db, lambda: cfg, lambda: "UTC")
    handler, _, t0 = _multi_transport()
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc._ensure_log()
    past = [t0 - d * 86400 + h * H for d in range(1, 6) for h in range(8, 17)]
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES('site:pv',?,3000)", [(b,) for b in past])
    db.executemany("INSERT INTO forecast_log(kind,bucket,wh) VALUES(?,?,?)",
                   [("src:om:best_match", b, 3100.0) for b in past] + [("src:om:icon_d2", b, 1500.0) for b in past])
    asyncio.run(svc.refresh())
    s = svc.sources
    assert s["om:best_match"]["err_pct"] == pytest.approx(3.3, abs=0.1) and s["om:icon_d2"]["err_pct"] == pytest.approx(50)
    assert s["om:best_match"]["weight"] > 0.95                         # 1/5² gegen 1/50²
    acc = svc.accuracy(days=10)
    assert acc["sources"]["om:best_match"]["bias_pct"] == pytest.approx(3.3, abs=0.1)
    assert acc["sources"]["om:icon_d2"]["name"] == "DWD ICON-D2"
    # neue Werte je Quelle werden für die Gewichtung festgehalten
    assert db.query("SELECT COUNT(*) AS n FROM forecast_log WHERE kind='src:om:icon_d2' AND bucket >= ?", (t0,))[0]["n"] > 0


# ---------------------------------------------------------------------------- GeoSphere Austria
def test_solar_geometry_and_transposition():
    from ems.solar import erbs, sun_position, tilted
    # Graz, Sommersonnenwende Mittag (≈ 11:00 UTC): Sonne im Süden, Höhe ≈ 66°
    ts = datetime(2026, 6, 21, 11, 0, tzinfo=UTC).timestamp()
    cosz, az = sun_position(ts, 47.07, 15.44)
    assert abs(az) < 10 and 64 < 90 - __import__("math").degrees(__import__("math").acos(cosz)) < 68
    assert sun_position(datetime(2026, 6, 21, 4, tzinfo=UTC).timestamp(), 47.07, 15.44)[1] < -90   # früh im Nordosten
    assert erbs(0.1) == pytest.approx(0.991) and erbs(0.9) == 0.165
    start = datetime(2026, 12, 21, 10, tzinfo=UTC).timestamp()
    flat = tilted(300, start, 47.07, 15.44, 0, 0)
    south = tilted(300, start, 47.07, 15.44, 45, 0)
    north = tilted(300, start, 47.07, 15.44, 45, 180)
    assert flat == pytest.approx(300, rel=0.02)                  # waagrecht = Globalstrahlung
    assert south > 1.5 * flat and north < 0.5 * flat            # Winter: Süddach profitiert stark
    assert tilted(0, start, 47.07, 15.44, 30, 0) == 0 and tilted(None, start, 47.07, 15.44, 30, 0) is None


def _geo_handler(outside=False):
    t0 = int(datetime.now(UTC).replace(minute=0, second=0, microsecond=0).timestamp())
    times = [t0 + h * H for h in range(1, 49)]
    iso = [datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M+00:00") for t in times]

    def ghi(t, f=1.0):
        hr = (t // H) % 24
        return round(max(0.0, 500 * f * __import__("math").sin((hr - 6) / 12 * __import__("math").pi)), 1)

    def handler(req: httpx.Request):
        assert req.url.host == "dataset.api.hub.geosphere.at"
        params = req.url.params.get_list("parameters")
        assert req.url.params["lat_lon"] == "47.0700,15.4400"
        data = {}
        for p in params:
            if p.startswith("2t"):
                data[p] = {"unit": "degree Celsius", "data": [10.0] * 48}
            else:
                f = {"ssrd": 1.0, "ssrd_p10": 0.6, "ssrd_p50": 1.0, "ssrd_p90": 1.2}[p]
                data[p] = {"unit": "W m-2", "data": [ghi(t, f) for t in times]}
        return httpx.Response(200, json={"timestamps": iso, "features": [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [15.44, 47.07]},
             "properties": {"parameters": data}}]})
    return handler, t0


def test_geosphere_source_with_uncertainty_band(tmp_path):
    db = Database(tmp_path / "g.db")
    cfg = ForecastConfig(enabled=True, latitude=47.07, longitude=15.44, calibrate=False, models=[], geosphere=True,
                         planes=[{"name": "Süd", "kwp": 5, "tilt": 30, "azimuth": 0}], safety_pct=100)
    assert cfg.models == []
    svc = ForecastService(db, lambda: cfg, lambda: "UTC")
    handler, t0 = _geo_handler()
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    st = asyncio.run(svc.refresh())
    assert st["error"] is None and "GeoSphere Austria" in st["attribution"] and not st["multi"]
    noon = max(svc.raw, key=svc.raw.get)
    assert svc.raw[noon] > 0
    lo, hi = svc.band_at(noon)
    assert 0.5 < lo < 0.75 and 1.1 < hi < 1.3                     # aus den Perzentilen 10/90
    row = next(x for x in st["series"] if x["t"] == noon) if any(x["t"] == noon for x in st["series"]) else None
    if row:
        assert row["lo_w"] < row["pv_w"] < row["hi_w"]
    night = (t0 // 86400 + 1) * 86400 + 60                         # ganzer Tag voraus, unabhängig von der Uhrzeit des Tests
    normal = svc.plan(now=night)["remaining_surplus"] + svc.plan(now=night)["next_surplus"]
    cfg.plan_low = True
    careful = svc.plan(now=night)["remaining_surplus"] + svc.plan(now=night)["next_surplus"]
    assert careful < normal
    # außerhalb des Modellgebiets: verständliche Meldung
    cfg2 = ForecastConfig(enabled=True, latitude=40.0, longitude=-3.7, models=[], geosphere=True, planes=[{"kwp": 5}])
    svc2 = ForecastService(Database(tmp_path / "g2.db"), lambda: cfg2, lambda: "UTC")
    svc2.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ForecastError, match="außerhalb"):
        asyncio.run(svc2.refresh())


def test_module_data():
    from ems.config import PvPlane
    from ems.forecast import plane_kwp
    p = PvPlane(kwp=1, module_count=20, module_wp=440, temp_coeff_pct=0.29, noct_c=45)
    assert p.kwp == 8.8 and p.temp_coeff_pct == -0.29                  # kWp aus Anzahl × Leistung, Vorzeichen egal
    base = plane_power(1000, 25, 8.8, 0.86)
    assert plane_power(1000, 25, 8.8, 0.86, PvPlane(kwp=8.8).model_dump()) == base      # ohne Angaben wie bisher
    good = plane_power(1000, 25, 8.8, 0.86, p.model_dump())
    assert good == pytest.approx(8800 * 0.86 * (1 - 0.0029 * 31.25)) and good > base
    assert plane_power(1000, 25, 8.8, 0.86, {"noct_c": 50}) < base
    assert plane_power(1000, 25, 8.8, 0.86, {"module_eff_pct": 20}) == pytest.approx(base)
    assert base < plane_power(1000, 25, 8.8, 0.86, {"module_eff_pct": 23}) < base * 1.01
    # Alterung: linear ab Inbetriebnahme, vorher keine
    old = PvPlane(kwp=10, module_since="2016-01-01", aging_pct=0.5).model_dump()
    assert plane_kwp(old, "2026-01-01") == pytest.approx(9.5, abs=0.01)
    assert plane_kwp(old, "2015-01-01") == 10 and plane_kwp(old) == 10
    with pytest.raises(ValueError):
        PvPlane(kwp=1, noct_c=5)


def test_config_signature_unchanged_without_module_data(tmp_path):
    """Das Update allein (neue leere Felder) gilt nicht als geänderte Anlagenbeschreibung."""
    cfg = ForecastConfig(planes=[{"name": "Dach", "kwp": 5}])
    svc = ForecastService(Database(tmp_path / "s.db"), lambda: cfg, lambda: "UTC")
    sig = svc._config_sig()
    assert json.loads(sig)[0] == [{"name": "Dach", "kwp": 5.0, "tilt": 30.0, "azimuth": 0.0,
                                   "valid_from": None, "valid_to": None}]
    cfg.planes[0].module_type = "Muster 440"
    assert svc._config_sig() == sig
    cfg.planes[0].temp_coeff_pct = -0.3
    assert svc._config_sig() != sig


def test_forecast_day_and_range(tmp_path):
    db = Database(tmp_path / "d.db")
    cfg = ForecastConfig(enabled=True, planes=[{"kwp": 5}])
    svc = ForecastService(db, lambda: cfg, lambda: "Europe/Vienna")
    svc._ensure_log()
    d0 = int(datetime(2026, 5, 31, 22, tzinfo=UTC).timestamp())        # 1. Juni 00:00 in Wien
    for d in range(5):
        for h, w in ((11, 1000), (12, 2000)):
            b = d0 + d * 86400 + h * H
            db.execute("INSERT INTO energy(key,bucket,wh) VALUES('site:pv',?,?)", (b, w))
            for k, f in (("dayahead", 1.5), ("latest", 1.2), ("model", 1.0)):
                db.execute("INSERT INTO forecast_log(kind,bucket,wh) VALUES(?,?,?)", (k, b, w * f))
    r = svc.day("2026-06-02")
    assert len(r["hours"]) == 24 and r["hours"][12]["actual_wh"] == 2000 and r["hours"][12]["dayahead_wh"] == 3000
    assert r["hours"][0]["actual_wh"] is None and r["kwh"] == {"actual": 3, "dayahead": 4.5, "latest": 3.6, "model": 3}
    assert len(svc.day("2026-03-29")["hours"]) == 23 and len(svc.day("2026-10-25")["hours"]) == 25   # Zeitumstellung
    now = d0 + 30 * 86400
    a = svc.accuracy(now=now, date_from="2026-06-02", date_to="2026-06-03")
    assert [x["date"] for x in a["days"]] == ["2026-06-02", "2026-06-03"]
    # der laufende Tag zählt auch bei freiem Zeitraum nicht mit
    assert len(svc.accuracy(now=d0 + 3 * 86400 + H, date_from="2026-06-01", date_to="2026-06-30")["days"]) == 3
    for bad in (("2026-06-03", "2026-06-02"), ("x", "2026-06-02"), ("2026-06-02", None)):
        with pytest.raises(ForecastError):
            svc.accuracy(now=now, date_from=bad[0], date_to=bad[1])


def test_module_search(tmp_path):
    from ems import pvmodules
    assert pvmodules.search("a")["results"] == []
    r = pvmodules.search("jinko 440n")
    assert 0 < r["total"] and all(m["wp"] == 440 and -0.5 < m["temp_coeff_pct"] < -0.2 for m in r["results"])
    assert pvmodules.search("AXITEC")["total"] > pvmodules.LIMIT == len(pvmodules.search("AXITEC")["results"])
    src = tmp_path / "m.csv"
    src.write_text("Name,Manufacturer,Bifacial,STC,A_c,T_NOCT,gamma_pmp,Version\nUnits,,,,m2,C,%/K,\n"
                   "Muster Co Ltd A-400,Muster Co Ltd,1,400,2.0,45,-0.35,1\nMuster Co Ltd B,Muster Co Ltd,0,400,0.5,45,-0.35,1\n")
    assert pvmodules.build(src, tmp_path / "m.gz") == 1                 # unplausibler Wirkungsgrad entfällt
