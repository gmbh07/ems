"""EG-Austria-Portal: Token, Abfragen, Monatswerte, Abrechnungen, Übernahme – gegen ein simuliertes Portal."""
import base64
import json
import time

import httpx
import pytest

from ems.config import EconomyConfig
from ems.db import Database
from ems.egaustria import EgAustriaService, PortalError, parse_token, settled_amounts

TZ = "Europe/Vienna"


def jwt(exp):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'HS256'})}.{enc({'exp': exp, 'sub': 'x'})}.c2ln"


def test_parse_token():
    t = jwt(int(time.time()) + 3600)
    assert parse_token(f' "portal.jwtToken={t}; Path=/" ')[:2] == (t, "session")
    assert parse_token("ecapi_abc123") == ("ecapi_abc123", "personal", None)
    with pytest.raises(PortalError):
        parse_token("passwort123")


def test_settled_amounts_with_correction():
    rows = [
        {"description": "Einspeisevergütung August 2026", "amount": 9.53, "energyCommunityShortName": "BEG A"},
        {"description": "Strombezug August 2026", "amount": -0.84, "energyCommunityShortName": "BEG A"},
        {"description": "Einspeisevergütung Juli 2026", "amount": 5.00, "energyCommunityShortName": "BEG A"},
        {"description": "Energierechnungskorrektur Juli 2026", "amount": -5.00, "energyCommunityShortName": "BEG A"},
        {"description": "Einspeisevergütung Jänner 2026 (Zero-Tarif-Korrektur folgt)", "amount": 1.0,
         "energyCommunityShortName": "EEG B"},
        {"description": "Mitgliedsbeitrag", "amount": -20, "energyCommunityShortName": None},
    ]
    r = settled_amounts(rows)
    assert r[("BEG A", "2026-08")] == {"export_eur": 9.53, "import_eur": 0.84}
    assert ("BEG A", "2026-07") not in r                    # storniert → noch offen
    assert r[("EEG B", "2026-01")] == {"export_eur": 1.0}


METERING = [{"locationId": "L1", "memberMeteringpoints": [
    {"id": 11, "number": "AT00X", "consumptionOrGeneration": "Generation",
     "sendingZeroPlans": [{"id": 1, "status": "Active", "begin": "2026-07-01", "end": None,
                           "fromMeteringpointNumber": "AT00X", "toMeteringpointNumber": "AT0099912345"}],
     "activations": [
        {"energyCommunityId": 1, "energyCommunityName": "BEG A", "energyCommunityType": "CC", "begin": "2026-07-01",
         "end": None, "status": "ACTIVE"},
        {"energyCommunityId": 2, "energyCommunityName": "EEG B", "energyCommunityType": "RC_R", "begin": "2026-08-01",
         "end": None, "status": "ACTIVE"}]},
    {"id": 12, "number": "AT00Y", "consumptionOrGeneration": "Consumption", "activations": [
        {"energyCommunityId": 1, "energyCommunityName": "BEG A", "energyCommunityType": "CC", "begin": "2026-07-01",
         "end": None, "status": "ACTIVE"}]}]}]


def month_point(month, gen, cons):
    t = f"{month}-01T00:00:00+02:00"
    return ({"dateTimeFrom": t, "generation": gen * 3, "generationToCommunity": gen, "generationInExcess": 0},
            {"dateTimeFrom": t, "consumption": cons * 5, "consumptionFromCommunity": cons, "consumptionInExcess": 0})


@pytest.fixture
def portal():
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.headers)))
        p = req.url.path
        if p.endswith("/portal-session/token") and req.method == "POST":
            body = json.loads(req.content)
            assert body["name"] == "EMS" and body["expiresAt"].endswith("Z")
            return httpx.Response(200, json={"id": 7, "token": "ecapi_neu", "expiresAt": "2027-12-01T00:00:00.000Z"})
        if p.endswith("/portal-session"):
            return httpx.Response(200, json={"members": [{"memberId": 4711, "displayName": "X"}]})
        if p.endswith("/metering-point"):
            return httpx.Response(200, json=METERING)
        if p.endswith("/analysis-data"):
            cid = req.url.params.get_list("energyCommunityIds")
            gen, cons = [], []
            for mo, (g, c) in {"2026-07": (100.0, 5.0), "2026-08": (177.1, 7.056)}.items():
                if cid == ["2"]:
                    g, c = (17.44, 0.0) if mo == "2026-08" else (0, 0)
                a, b = month_point(mo, g, c)
                gen.append(a)
                cons.append(b)
            return httpx.Response(200, json={"generationDataPoints": gen, "consumptionDataPoints": cons})
        if p.endswith("/billing/transactions"):
            return httpx.Response(200, json=[
                {"description": "Einspeisevergütung August 2026", "amount": 9.53, "energyCommunityShortName": "BEG A"},
                {"description": "Strombezug August 2026", "amount": -0.84, "energyCommunityShortName": "BEG A"}])
        return httpx.Response(404)
    return handler, calls


def service(tmp_path, handler, cfg_holder):
    db = Database(str(tmp_path / "e.db"))

    async def save(comms):
        cfg_holder[0] = EconomyConfig.model_validate({**cfg_holder[0].model_dump(), "communities": comms})
    svc = EgAustriaService(db, lambda: cfg_holder[0], lambda: TZ, save)
    svc.http_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc.pause = 0
    return svc, db


async def test_connect_creates_token_and_imports(tmp_path, portal):
    handler, calls = portal
    holder = [EconomyConfig(communities=[{"name": "BEG A", "from_date": "2026-07-01", "export_ct": 8.95,
                                           "export_fee_ct": 1, "vat_pct": 20,
                                           "months": [{"month": "2026-07", "export_kwh": 99, "source": "pdf"}]}])]
    svc, db = service(tmp_path, handler, holder)
    info = await svc.connect(jwt(int(time.time()) + 3600), create_token=True)
    assert info["ok"] and info["connected"] and info["kind"] == "personal"
    assert "ecapi_neu" not in json.dumps(info) and "4711" not in json.dumps(info)      # nie Token oder Mitglied
    assert db.get_meta("egaustria.token") == "ecapi_neu"
    # danach nur noch mit dem Zugangstoken (Bearer), nie mehr mit dem Cookie
    after = calls[[c[1] for c in calls].index("/api/v1/portal/portal-session/token") + 1:]
    assert all(h.get("authorization") == "Bearer ecapi_neu" and "cookie" not in h for _, _, h in after)
    assert all(m == "GET" for m, _, _ in after)
    cs = {c.name: c for c in holder[0].communities}
    a, b = cs["BEG A"], cs["EEG B"]
    assert a.portal_id == 1 and b.portal_id == 2 and b.kind == "eeg_regional" and b.from_date == "2026-08-01"
    m = {x.month: x for x in a.months}
    assert m["2026-07"].export_kwh == 99 and m["2026-07"].source == "pdf"         # PDF-Werte bleiben
    assert (m["2026-08"].export_kwh, m["2026-08"].import_kwh, m["2026-08"].export_eur, m["2026-08"].import_eur,
            m["2026-08"].source) == (177.1, 7.056, 9.53, 0.84, "portal")
    # Zero: 177,1 kWh gemeldet, 9,53 € Gutschrift ≙ 123 kWh bezahlt → rund 54 kWh verschenkt (wie Abrechnung 54,045)
    assert m["2026-08"].export_free_kwh == pytest.approx(54.1, abs=0.2)
    assert svc.info()["zero_plans"][0]["to"] == "12345"
    assert {x.month: x.export_kwh for x in b.months} == {"2026-08": 17.44}
    # zweiter Abgleich ändert nichts
    info = await svc.sync()
    assert info["ok"] and info["changed"] == 0


async def test_rejected_token_and_disconnect(tmp_path):
    holder = [EconomyConfig()]
    svc, db = service(tmp_path, lambda req: httpx.Response(401, json={"detail": "jwt expired"}), holder)
    with pytest.raises(PortalError, match="abgelaufen"):
        await svc.connect("ecapi_alt")
    assert not db.get_meta("egaustria.token")
    db.set_meta("egaustria.token", "ecapi_x")
    db.set_meta("egaustria.kind", "personal")
    db.set_meta("egaustria.member", "1")
    info = await svc.sync()
    assert info["ok"] is False and "neu verbinden" in info["error"]
    svc.disconnect()
    assert not svc.info()["connected"]


PDF_EXPORT = """GUTSCHRIFT
Stromeinspeisung: 177,101 kWh
Abrechnungszeitraum: 01.08.2026 – 31.08.2026
Energieertrag 11,03
Rechnungsnummer C0001-20260915-0007
Stromvergütung Fix 123,056 kWh 0,08950 11,01
Stromvergütung Zero 54,045 kWh 0,00000 0,00
Servicegebühr Fix 123,056 kWh -0,01000 -1,23
Umsatzsteuer 20% -0,25
Deine Gesamtvergütung inkl. USt. 9,53
Muster - BEG | Musterweg 1, 1010 Wien | E-Mail: rechnung@example.at | ZVR: 1
"""


async def test_invoice_pdfs_from_portal(tmp_path, portal, monkeypatch):
    from ems import egaustria
    base, calls = portal
    monkeypatch.setattr(egaustria, "pdf_text", lambda data: PDF_EXPORT if data == b"%PDF-beleg" else "")

    def handler(req):
        p = req.url.path
        if p.endswith("/billing/transactions"):
            calls.append(("GET", p, {}))
            return httpx.Response(200, json=[
                {"description": "Einspeisevergütung August 2026", "amount": 9.53, "energyCommunityShortName": "BEG A",
                 "invoiceNumber": "C0001-20260915-0007", "preview": False,
                 "document": {"id": 55, "name": "Gutschrift", "fileName": "Gutschrift August.pdf",
                              "fileSize": 1000, "mimeType": "application/pdf"}},
                {"description": "Strombezug August 2026", "amount": -0.84, "energyCommunityShortName": "BEG A",
                 "preview": True, "document": {"id": 56, "fileName": "x.pdf", "mimeType": "application/pdf"}}])
        if "/billing/documents/" in p:
            calls.append(("GET", p, {}))
            assert req.url.raw_path == b"/api/v1/portal/member/4711/billing/documents/55/download/Gutschrift%20August.pdf"
            return httpx.Response(200, content=b"%PDF-beleg", headers={"content-type": "application/pdf"})
        return base(req)
    holder = [EconomyConfig(communities=[{"name": "BEG A", "from_date": "2026-07-01"}])]
    svc, _db = service(tmp_path, handler, holder)
    info = await svc.connect("ecapi_testtoken", create_token=False)
    assert info["ok"] and info["invoices"] == 1
    a = next(c for c in holder[0].communities if c.name == "BEG A")
    m = {x.month: x for x in a.months}["2026-08"]
    assert (m.export_kwh, m.export_free_kwh, m.export_eur, m.refs) == (177.101, 54.045, 9.53, ["C0001-20260915-0007"])
    assert a.export_ct == pytest.approx(8.95) and a.export_fee_ct == pytest.approx(1.0) and a.vat_pct == 20
    # Belege werden nur einmal geladen; die Vorschau (56) nie
    n = sum(1 for c in calls if "/documents/" in c[1])
    await svc.sync()
    assert sum(1 for c in calls if "/documents/" in c[1]) == n == 1


async def test_invoice_pdfs_archived_also_retroactively(tmp_path, portal, monkeypatch):
    from ems import documents, egaustria
    base, calls = portal
    monkeypatch.setattr(egaustria, "pdf_text", lambda data: PDF_EXPORT if data == b"%PDF-beleg" else "")

    def handler(req):
        p = req.url.path
        if p.endswith("/billing/transactions"):
            return httpx.Response(200, json=[
                {"amount": 9.53, "energyCommunityShortName": "BEG A", "invoiceNumber": "C0001-20260915-0007",
                 "preview": False, "document": {"id": 55, "fileName": "Gutschrift August.pdf",
                                                "mimeType": "application/pdf"}}])
        if "/billing/documents/" in p:
            calls.append(("GET", p, {}))
            return httpx.Response(200, content=b"%PDF-beleg", headers={"content-type": "application/pdf"})
        return base(req)
    holder = [EconomyConfig(communities=[{"name": "BEG A", "from_date": "2026-07-01"}])]
    svc, db = service(tmp_path, handler, holder)
    await svc.connect("ecapi_testtoken", create_token=False)          # früherer Stand: ohne Archiv
    assert documents.listing(db) == [] and sum("/documents/" in c[1] for c in calls) == 1
    svc.archive = lambda *a: documents.archive_eeg(db, *a)
    info = await svc.sync()                                           # rückwirkend: PDF noch einmal laden, ablegen
    assert info["ok"] and svc.status["archived"] == 1 and sum("/documents/" in c[1] for c in calls) == 2
    d, = documents.listing(db)
    assert (d["kind"], d["group"], d["period_from"], d["filename"], d["info"]["source"]) == \
        ("eeg", "BEG A", "2026-08-01", "Gutschrift August.pdf", "EG-Austria")
    await svc.sync()                                                  # danach nicht mehr
    assert sum("/documents/" in c[1] for c in calls) == 2 and len(documents.listing(db)) == 1
