"""Dynamischer Tarif: günstigste Stunden, Niedertarifzeiten, aWATTar-Antwort."""
import asyncio

import httpx

from ems import tariff as tmod
from ems.tariff import Tariff, manual_slots

H = 3600


def make(prices, t0=0.0):
    t = Tariff()
    t.slots = [(t0 + i * H, t0 + (i + 1) * H, p) for i, p in enumerate(prices)]
    return t


def test_cheapest_hours_and_price_limit():
    t = make([30, 10, 5, 20, 8])
    assert t.price_now(H + 1) == 10
    # 2 günstigste Stunden ab jetzt: 5 (h2) und 8 (h4)
    assert not t.cheapest_now(2, now=1)
    assert t.cheapest_now(2, now=2 * H + 1)
    assert t.cheapest_now(2, now=4 * H + 1)
    assert t.cheapest_now(0, now=1 * H + 1, max_price=12)
    assert not t.cheapest_now(0, now=0 + 1, max_price=12)
    assert not t.cheapest_now(2, now=10 * H)        # keine Daten -> nie


def test_manual_slots_wrap_midnight():
    slots = manual_slots("22:00-06:00", "UTC")
    from datetime import datetime, timezone
    hours = {datetime.fromtimestamp(s, timezone.utc).hour: p for s, _, p in slots}
    assert hours[23] == 0.0 and hours[5] == 0.0 and hours[6] == 1.0 and hours[12] == 1.0


def test_awattar_fetch_parses_eur_mwh(monkeypatch):
    body = {"data": [{"start_timestamp": 0, "end_timestamp": H * 1000, "marketprice": 123.4, "unit": "Eur/MWh"}]}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=body))
    real = httpx.AsyncClient
    monkeypatch.setattr(tmod.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    t = Tariff()
    asyncio.run(t._fetch("https://example.invalid/v1/marketdata"))
    assert t.error is None and t.slots == [(0.0, float(H), 12.34)]
    assert t.to_dict(now=10)["price_ct"] == 12.34
