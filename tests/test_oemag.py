"""OeMAG-Gutschriften (Einspeisevergütung) als PDF einlesen und in der Wirtschaftlichkeit verwenden."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from ems import eginvoice, oemag
from ems.api import create_app
from ems.app import EmsApp
from ems.config import Config, EconomyConfig, Investment, TariffPeriod
from ems.db import Database
from ems.economy import calculate, export_months, load_data, tariff_price

TZ = "Europe/Vienna"
H = {"X-Requested-With": "ems"}

# so liefert der PDF-Leser den Text einer Monatsabrechnung (Personendaten frei erfunden)
MONTHLY = """Seite 1 von 2
OeMAG Abwicklungsstelle für Ökostrom AG
Vertragspartner
Max Muster
Musterweg 1
8010 Graz
Zählpunkt: AT0000000000000000000000000000001
Beschreibung Betrag EUR
Einspeiseentgelt             58,92
Entgelt Brutto             58,92
GUTSCHRIFT             58,92
IBAN: AT00 0000 0000 0000 0000
Kundennummer:
Ausstellungsdatum:
0000000001
01.10.2025
GUTSCHRIFT
MONATLICHE ABRECHNUNG Nr.  0000000101
Abnahme Ökostrom
Abrechnungszeitraum: 01.09.2025 - 30.09.2025
Seite 2 von 2
Einspeiseentgelt
Abrechnungszeitraum Einspeisung Tarifart Tarif Betrag
von bis kWh Cent pro kWh EUR
01.09.2025 30.09.2025             1.000,00 Marktpreis Öko                           5,8920              58,92
Entgelt Netto             58,92
GUTSCHRIFT             58,92
"""

# Jahresabrechnung über mehrere Zeiträume (Quartalstarife)
ANNUAL = """OeMAG Abwicklungsstelle für Ökostrom AG
Ausstellungsdatum:
15.04.2023
GUTSCHRIFT
JAHRESABRECHNUNG Nr.  0000000050
Abnahme Ökostrom
Einspeiseentgelt
02.09.2022 30.09.2022             1.000,00 Marktpreis Öko                           30,0000             300,00
01.10.2022 31.12.2022             920,00 Marktpreis Öko                           50,0000             460,00
01.01.2023 07.03.2023             670,00 Marktpreis Öko                           25,0000             167,50
GUTSCHRIFT             927,50
"""


def test_parse_monthly_statement_takes_only_numbers():
    st = oemag.parse(MONTHLY)
    assert st["number"] == "0000000101" and st["kind"] == "monthly" and st["issued"] == "2025-10-01"
    assert st["total_eur"] == 58.92
    assert st["lines"] == [{"from": "2025-09-01", "to": "2025-09-30", "kwh": 1000.0, "tariff": "Marktpreis Öko",
                            "ct": 5.892, "eur": 58.92}]
    assert "Muster" not in str(st) and "AT0000" not in str(st)


def test_parse_rejects_other_documents():
    with pytest.raises(ValueError):
        oemag.parse("Rechnung Energie Steiermark … Abrechnungszeitraum 01.01.2025 - 31.01.2025")


def test_annual_statement_split_by_days_and_merged_per_month():
    db = Database(":memory:")
    assert oemag.store(db, oemag.parse(ANNUAL)) is True
    assert oemag.store(db, oemag.parse(ANNUAL)) is False          # gleiche Beleg-Nr.: ersetzt, nicht doppelt
    # Rest März aus der nächsten Abrechnung
    nxt = ANNUAL.replace("0000000050", "0000000060").split("Einspeiseentgelt")[0] + \
        "08.03.2023 31.03.2023             240,00 Marktpreis Öko                           25,0000              60,00\n"
    oemag.store(db, oemag.parse(nxt))
    m = oemag.months(db)
    assert m["2022-09-01"]["ct"] == 30.0 and not m["2022-09-01"]["full"]          # erst ab 2.9.
    assert m["2022-11-01"]["kwh"] == pytest.approx(920 * 30 / 92, abs=0.01) and m["2022-11-01"]["split"]
    mar = m["2023-03-01"]
    assert mar["full"] and mar["refs"] == ["0000000050", "0000000060"] and mar["ct"] == 25.0
    assert mar["kwh"] == pytest.approx(670 * 7 / 66 + 240, abs=0.01)
    assert sum(v["eur"] for v in m.values()) == pytest.approx(927.5 + 60, abs=0.02)
    assert [s["number"] for s in oemag.statements(db)] == ["0000000060", "0000000050"]
    assert oemag.delete(db, "0000000060") and not oemag.delete(db, "0000000060")
    assert oemag.months(db)["2023-03-01"]["refs"] == ["0000000050"]


def test_mixed_tariffs_in_one_month_are_weighted():
    lines = [{"from": "2023-03-01", "to": "2023-03-15", "kwh": 100, "ct": 20.0, "eur": 20.0},
             {"from": "2023-03-16", "to": "2023-03-31", "kwh": 300, "ct": 10.0, "eur": 30.0}]
    db = Database(":memory:")
    oemag.store(db, {"number": "1234567", "lines": lines})
    assert oemag.months(db)["2023-03-01"]["ct"] == pytest.approx(12.5)


def ts(day, hour=12):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00").replace(tzinfo=ZoneInfo(TZ)).timestamp()


def test_economy_uses_oemag_tariff_unless_entered_by_hand(tmp_path):
    db = Database(str(tmp_path / "e.db"))
    db.executemany("INSERT INTO energy(key,bucket,wh) VALUES(?,?,?)",
                   [("site:grid_export", int(ts(f"2025-09-{d:02d}")), 35000.0) for d in range(1, 31)])
    oemag.store(db, oemag.parse(MONTHLY))
    cfg = EconomyConfig(investments=[Investment(date="2025-08-01", label="PV", amount=10000)],
                        export_tariffs=[{"from_date": "2020-01-01", "kind": "fixed", "ct": 8.0}])
    fn = tariff_price(cfg, lambda k, t: 30.0, TZ, load_data(db, cfg))
    assert fn("grid_export", ts("2025-09-10")) == 5.892            # laut Gutschrift
    assert fn("grid_export", ts("2025-10-10")) == 8.0              # noch keine Gutschrift → Tarif
    res = calculate(db, cfg, lambda k, t: 30.0, TZ, ts("2025-10-20"))
    sep = next(m for m in res["export_months"] if m["month"] == "2025-09")
    assert sep["source"] == "oemag" and sep["used_ct"] == 5.892 and sep["auto_ct"] == 8.0
    assert sep["oemag"]["kwh"] == 1000.0 and sep["measured_kwh"] == 1050.0
    cfg.export_actual = [TariffPeriod(date="2025-09-01", ct=6.5)]  # von Hand hat Vorrang
    fn = tariff_price(cfg, lambda k, t: 30.0, TZ, load_data(db, cfg))
    assert fn("grid_export", ts("2025-09-10")) == 6.5
    rows = export_months(cfg, load_data(db, cfg), fn, TZ, date(2025, 8, 1), date(2025, 10, 20))
    assert next(m for m in rows if m["month"] == "2025-09")["source"] == "manual"


def test_statements_before_first_investment_are_listed(tmp_path):
    db = Database(str(tmp_path / "e.db"))
    oemag.store(db, oemag.parse(ANNUAL))
    cfg = EconomyConfig(investments=[Investment(date="2023-01-01", label="PV", amount=1)])
    fn = tariff_price(cfg, lambda k, t: 30.0, TZ, load_data(db, cfg))
    rows = export_months(cfg, load_data(db, cfg), fn, TZ, date(2023, 1, 1), date(2023, 3, 20))
    assert rows[-1]["month"] == "2022-09" and rows[-1]["used_ct"] == 30.0


@pytest.fixture
async def client(tmp_path):
    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}, "system": {"demo_port": 5331}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    transport = httpx.ASGITransport(app=create_app(app))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"}, headers=H)
        assert r.status_code == 200
        yield c
    await app.stop()


async def test_api_upload_list_delete(client, monkeypatch):
    monkeypatch.setattr(eginvoice, "pdf_text", lambda data: MONTHLY if data == b"%PDF-oemag" else "irgendwas")
    hp = {**H, "Content-Type": "application/pdf"}
    r = await client.post("/api/economy/oemag", content=b"%PDF-oemag", headers=hp)
    assert r.status_code == 200 and r.json()["new"] is True and r.json()["number"] == "0000000101"
    assert (await client.post("/api/economy/oemag", content=b"%PDF-oemag", headers=hp)).json()["new"] is False
    assert (await client.post("/api/economy/oemag", content=b"%PDF-x", headers=hp)).status_code == 422
    assert (await client.post("/api/economy/oemag", content=b"kein pdf", headers=hp)).status_code == 400
    lst = (await client.get("/api/economy/oemag")).json()
    assert len(lst) == 1 and lst[0]["kwh"] == 1000.0 and lst[0]["total_eur"] == 58.92
    assert (await client.delete("/api/economy/oemag/0000000101", headers=H)).status_code == 200
    assert (await client.delete("/api/economy/oemag/0000000101", headers=H)).status_code == 404


def test_months_without_tariff_use_60_percent_of_market(tmp_path):
    """Kein Einspeisetarif, OeMAG-Vertrag: offene Monate immer 60 % vom Marktpreis, bis Gutschrift oder Handwert kommt."""
    from ems.economy import MARKET_KEY
    db = Database(str(tmp_path / "e.db"))
    oemag.store(db, oemag.parse(MONTHLY))                            # 09/2025: 5,892 ct
    z = ZoneInfo(TZ)
    for q, ct in ((date(2025, 7, 1), 5.892), (date(2026, 7, 1), 11.0)):
        db.execute("INSERT INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                   (MARKET_KEY, int(datetime(q.year, q.month, 1, tzinfo=z).timestamp()), ct, "e-control"))
    cfg = EconomyConfig(investments=[Investment(date="2025-08-01", label="PV", amount=10000)])
    data = load_data(db, cfg)
    fn = tariff_price(cfg, lambda k, t: 30.0, TZ, data)
    assert fn("grid_export", ts("2025-09-10")) == 5.892                       # Gutschrift
    assert fn("grid_export", ts("2026-09-10")) == pytest.approx(11.0 * 0.6, abs=0.001)   # Vorjahr 100 % – trotzdem 60 %
    assert fn("grid_export", ts("2026-10-10")) == pytest.approx(6.6)    # letzter bekannter Marktpreis
    assert fn("grid_export", ts("2025-08-10")) == 0.0                # vor der ersten Gutschrift: kein Vertrag
    assert "2025-08" in fn.missing and "2026-09" not in fn.missing
    rows = {m["month"]: m for m in export_months(cfg, data, fn, TZ, date(2025, 8, 1), date(2026, 10, 20))}
    assert rows["2025-09"]["plan"] == "OeMAG-Gutschrift"
    assert rows["2026-09"]["plan"].startswith("OeMAG vorläufig") and "60 %" in rows["2026-09"]["plan"]
    assert rows["2026-09"]["used_ct"] == pytest.approx(6.6, abs=0.001) and rows["2025-08"]["plan"] == ""
    hand = cfg.model_copy(update={"export_actual": [TariffPeriod(date="2026-09-01", ct=10.5)]})
    assert tariff_price(hand, lambda k, t: 30.0, TZ, data)("grid_export", ts("2026-09-10")) == 10.5
