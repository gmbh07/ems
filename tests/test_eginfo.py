"""eg.info (energiegemeinschaft.info): Anmeldung, Tageswerte → Monate, Rechnungs-PDFs – gegen eine simulierte Plattform."""
import json

import httpx
import pytest

from ems import eginfo
from ems.config import EconomyConfig
from ems.db import Database
from ems.eginfo import EgInfoService, PlatformError

TZ = "Europe/Vienna"
INVOICE = """Muster EEG
Rechnungsnummer: 99-RE2026000007
Abrechnungszeitraum: 01.07.2026 - 30.09.2026
an EG 01.07.2026 - 31.07.2026 131,00 8,61 € -11,28 13% € -12,74
an EG 01.08.2026 - 31.08.2026 191,93 8,97 € -17,21 13% € -19,45
von EG 01.08.2026 - 31.08.2026 8,34 11,00 € 0,92 20% € 1,10
Muster EEG | ZVR-Zahl: 1
"""


def day(d, prod, cons, cid):
    return {"meteringPointContractId": cid, "from": f"{d}T22:00:00+00:00", "isProduced": prod > 0,
            "productionTotalQuantity": prod * 2, "productionEgConsumedQuantity": prod,
            "consumptionTotalQuantity": cons * 10, "consumptionEgEffectiveQuantity": cons}


@pytest.fixture
def platform(monkeypatch):
    calls = []
    monkeypatch.setattr(eginfo, "pdf_text", lambda data: INVOICE if data == b"%PDF-7" else "")

    def handler(req: httpx.Request):
        p = req.url.path
        calls.append((req.method, p))
        if p == "/api/identity/login":
            body = json.loads(req.content)
            if body != {"email": "a@b.at", "password": "geheim"} or req.url.params["useCookies"] != "true":
                return httpx.Response(401)
            return httpx.Response(200, headers={"set-cookie": ".AspNetCore.Identity.Application=abc; path=/; httponly"})
        if "abc" not in req.headers.get("cookie", ""):
            return httpx.Response(401)
        if p == "/api/meteringpointcontract/user":
            return httpx.Response(200, json=[
                {"id": 1, "energyCommunityId": 5, "energyCommunityName": "Muster EEG",
                 "energyCommunityCode": "AT00999900000RC100000000000000001", "meteringPointEnergyDirection": "PRODUCER",
                 "activationDate": "2026-06-30T22:00:00+00:00", "deactivationDate": None},
                {"id": 2, "energyCommunityId": 5, "energyCommunityName": "Muster EEG",
                 "energyCommunityCode": "AT00999900000RC100000000000000001", "meteringPointEnergyDirection": "CONSUMER",
                 "activationDate": "2026-06-30T22:00:00+00:00", "deactivationDate": None}])
        if p == "/api/energydata/metering-point-contracts":
            body = req.content.decode()
            assert 'name="ids"' in body and 'name="from"' in body
            frm = body.split('name="from"')[1].split("\r\n\r\n")[1][:10]
            if frm == "2026-10-01":                              # Oktober: je Tag 2 kWh an / 0,5 kWh von EG, 31 Tage
                return httpx.Response(200, json=[day(f"2026-{9 + (d > 0):02d}-{(30 if d == 0 else d):02d}", 2, 0, 1)
                                                 for d in range(31)] +
                                                [day(f"2026-{9 + (d > 0):02d}-{(30 if d == 0 else d):02d}", 0, 0.5, 2)
                                                 for d in range(31)])
            return httpx.Response(200, json=[])
        if p == "/api/membercontract/user":
            return httpx.Response(200, json=[{"id": 77, "energyCommunityId": 5}])
        if p == "/api/invoice/user":
            assert req.url.params["memberContractId"] == "77"
            return httpx.Response(200, json=[{"id": 7, "invoiceNumber": "99-RE2026000007", "totalAmountEur": -31.09,
                                              "billingPeriodFrom": "2026-07-01", "billingPeriodTo": "2026-10-01"}])
        if p == "/api/invoice/7/user/download":
            return httpx.Response(200, content=b"%PDF-7", headers={"content-type": "application/pdf"})
        return httpx.Response(404)
    return handler, calls


def service(tmp_path, handler, holder):
    db = Database(str(tmp_path / "i.db"))

    async def save(comms):
        holder[0] = EconomyConfig.model_validate({**holder[0].model_dump(), "communities": comms})
    svc = EgInfoService(db, lambda: holder[0], lambda: TZ, save)
    svc.http_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc.pause = 0
    return svc, db


async def test_connect_and_import(tmp_path, platform, monkeypatch):
    handler, calls = platform
    import ems.eginfo as m
    real = m.datetime

    class FakeDT(real):
        @classmethod
        def now(cls, tz=None):
            return real(2026, 10, 20, 12, tzinfo=tz)
    monkeypatch.setattr(m, "datetime", FakeDT)
    holder = [EconomyConfig()]
    svc, _db = service(tmp_path, handler, holder)
    info = await svc.connect("a@b.at", "geheim")
    assert info["ok"], info
    assert "geheim" not in json.dumps(info) and "a@b.at" not in json.dumps(info)
    c = holder[0].communities[0]
    assert (c.name, c.kind, c.eginfo_id, c.from_date) == ("Muster EEG", "eeg_regional", 5, "2026-07-01")
    assert (c.export_ct, c.export_vat_pct, c.import_ct, c.vat_pct) == (8.97, 13.0, 11.0, 20.0)
    m_ = {x.month: x for x in c.months}
    assert (m_["2026-08"].export_kwh, m_["2026-08"].export_eur, m_["2026-08"].import_kwh, m_["2026-08"].import_eur) == \
        (191.93, 19.45, 8.34, 1.1)
    assert m_["2026-07"].refs == ["99-RE2026000007"] and m_["2026-07"].source == "portal"
    assert (m_["2026-10"].export_kwh, m_["2026-10"].import_kwh, m_["2026-10"].export_eur) == (62.0, 15.5, None)
    assert "2026-09" not in m_                                       # keine Werte → kein Monat
    # zweiter Abgleich: Rechnung wird nicht erneut geladen, nichts ändert sich
    n_pdf = sum(p.endswith("/download") for _, p in calls)
    info = await svc.sync()
    assert info["ok"] and info["changed"] == 0 and sum(p.endswith("/download") for _, p in calls) == n_pdf
    assert all(meth in ("GET", "POST") for meth, _ in calls)


async def test_wrong_password(tmp_path, platform):
    handler, _ = platform
    svc, db = service(tmp_path, handler, [EconomyConfig()])
    with pytest.raises(PlatformError, match="abgelehnt"):
        await svc.connect("a@b.at", "falsch")
    assert not db.get_meta("eginfo.password")


async def test_invoices_archived_also_retroactively(tmp_path, platform, monkeypatch):
    from ems import documents
    monkeypatch.setattr(eginfo, "pdf_text", lambda data: INVOICE if data == b"%PDF-7" else "")
    handler, calls = platform
    holder = [EconomyConfig()]
    svc, db = service(tmp_path, handler, holder)
    await svc.connect("a@b.at", "geheim")                             # früherer Stand: ohne Archiv
    assert documents.listing(db) == []
    svc.archive = lambda *a: documents.archive_eeg(db, *a)
    n = sum(p.endswith("/download") for _, p in calls)
    await svc.sync()
    assert sum(p.endswith("/download") for _, p in calls) == n + 1 and svc.status["archived"] == 1
    d, = documents.listing(db)
    assert d["kind"] == "eeg" and d["group"] == "Muster EEG" and d["info"]["source"] == "eg.info"
    await svc.sync()
    assert sum(p.endswith("/download") for _, p in calls) == n + 1 and len(documents.listing(db)) == 1
