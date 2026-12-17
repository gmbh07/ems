"""Strompreise: Auslesen von Tarifseiten, Preisverlauf je Tag und Kostenrechnung."""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from ems.config import PriceConfig, PriceSource
from ems.db import Database
from ems.prices import PriceError, PriceService, costs, extract

PAGE = """<html><head><script>var x = "1,00 ct/kWh";</script></head><body>
<h2>Steirerstrom Flex</h2><table><tr><td>Grundpreis</td><td>3,50&nbsp;€/Monat</td></tr>
<tr><td>Energiepreis Dezember</td><td>14,862&nbsp;Cent/kWh</td></tr>
<tr><td>Netzverlust</td><td>0,40 ct/kWh</td></tr></table></body></html>"""


def test_extract_auto_anchor_and_pattern():
    ct, snip = extract(PAGE, PriceSource(source="url", url="https://x"))
    assert ct == pytest.approx(14.862) and "Energiepreis" in snip        # Skript wird ignoriert
    ct, _ = extract(PAGE, PriceSource(source="url", url="https://x", anchor="Netzverlust"))
    assert ct == pytest.approx(0.40)
    ct, _ = extract(PAGE, PriceSource(source="url", url="https://x", pattern=r"Dezember\s+([\d,]+)",
                                      factor=1.2, add_ct=10))
    assert ct == pytest.approx(14.862 * 1.2 + 10)
    with pytest.raises(PriceError):
        extract(PAGE, PriceSource(source="url", url="https://x", anchor="gibt es nicht"))


def test_extract_json_and_units():
    body = '{"data": [{"price": 0.2531, "unit": "EUR/kWh"}]}'
    ct, _ = extract(body, PriceSource(source="url", url="https://x", pattern="json:data.0.price", unit="eur_kwh"))
    assert ct == pytest.approx(25.31)
    with pytest.raises(PriceError):         # unplausibel (Einheit falsch gewählt)
        extract('{"p": 253.1}', PriceSource(source="url", url="https://x", pattern="json:p", unit="eur_kwh"))


def make_service(tmp_path, cfg):
    db = Database(str(tmp_path / "p.db"))
    return PriceService(db, lambda: cfg, lambda: "Europe/Vienna")


def ts(day, hour=12):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00").replace(tzinfo=ZoneInfo("Europe/Vienna")).timestamp()


async def test_link_checked_and_price_kept_per_day(tmp_path):
    prices = {"v": "14,00"}
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=f"Energiepreis {prices['v']} ct/kWh"))
    cfg = PriceConfig(grid_import=PriceSource(source="url", url="https://tarif.example/flex", fixed_ct=30))
    svc = make_service(tmp_path, cfg)
    svc.client_factory = lambda: httpx.AsyncClient(transport=transport)
    assert svc.price("grid_import", ts("2026-11-15")) == 30                 # noch nichts gespeichert
    st = await svc.check("grid_import", now=ts("2026-11-15"))
    assert st["ok"] and st["ct"] == 14.0
    prices["v"] = "16,50"                                                    # Tarif ändert sich zum Monat
    await svc.check("grid_import", now=ts("2026-12-01", 8))
    assert svc.price("grid_import", ts("2026-11-20")) == 14.0
    assert svc.price("grid_import", ts("2026-12-01", 0) + 1) == 16.5
    assert svc.price("grid_import", ts("2026-12-17")) == 16.5
    # Link kaputt: letzter Preis bleibt gültig, Fehler wird gemeldet
    svc.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    st = await svc.check("grid_import", now=ts("2026-12-18"))
    assert st["ok"] is False and "nicht abrufbar" in st["error"]
    assert svc.price("grid_import", ts("2026-12-18")) == 16.5
    assert len(svc.entries("grid_import")) == 2


def test_costs_and_savings():
    hourly = {0: {"grid_import": 2000, "home": 2000},
              3600: {"pv": 5000, "grid_export": 2000, "battery_charge": 1000, "home": 2000},
              7200: {"battery_discharge": 1000, "home": 1000}}
    per, tot = costs(hourly, lambda k, t: 20.0 if k == "grid_import" else 8.0)
    assert tot["import_cost"] == pytest.approx(0.40) and tot["export_revenue"] == pytest.approx(0.16)
    assert tot["pv_savings"] == pytest.approx((2000 + 1000) / 1000 * 0.20)
    assert tot["without_pv"] == pytest.approx(5 * 0.20)
    assert tot["benefit"] == pytest.approx(1.0 - (0.40 - 0.16))


MULTI = """<main><h2>Unsere Stromtarife</h2>
<div class="card"><h3>Strom Fix</h3><p>Energiepreis</p><p>19,90 Cent/kWh</p><p>Grundpauschale 4,90 €/Monat</p></div>
<div class="card"><h3>Strom Flex</h3><p>Energiepreis im Dezember</p><p>14,86 Cent/kWh</p>
  <small>Vormonat 15,20 Cent/kWh</small></div>
<div class="card"><h3>Strom Natur</h3><p>Energiepreis</p><p>21,50 Cent/kWh</p></div></main>"""


def test_candidates_and_pick_survive_reordering():
    from ems.prices import candidates
    cands = candidates(MULTI)
    assert [c["heading"] for c in cands] == ["Strom Fix", "Strom Flex", "Strom Flex", "Strom Natur"]
    assert cands[1]["ct"] == pytest.approx(14.86) and "Dezember" in cands[1]["context"]
    flex = cands[1]
    src = PriceSource(source="url", url="https://x", pick_heading=flex["heading"], pick_context=flex["context"],
                      pick_index=flex["index"])
    assert extract(MULTI, src)[0] == pytest.approx(14.86)
    # Folgemonat: neuer Preis, andere Reihenfolge der Karten
    nxt = MULTI.replace("14,86", "16,02").replace("Dezember", "Jänner").replace("15,20", "14,86")
    nxt = nxt.replace('<div class="card"><h3>Strom Fix</h3>', '<div class="card"><h3>Strom Basis</h3><p>Energiepreis</p><p>18,00 Cent/kWh</p></div><div class="card"><h3>Strom Fix</h3>')
    assert extract(nxt, src)[0] == pytest.approx(16.02)
    # Tarif verschwindet -> klare Fehlermeldung statt falschem Preis
    with pytest.raises(PriceError, match="neu auswählen"):
        extract(MULTI.replace("Strom Flex", "Strom Spezial").replace("im Dezember", "aktuell"), src)
