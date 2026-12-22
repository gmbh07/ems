"""Netzanschlusskonzept als PDF: Werte lesen, übernehmen, im Archiv ablegen; Anlagenunterlagen und Prüfprotokolle."""
from ems import eginvoice, estmk, nakpdf
from tests.test_oemag import H, client  # noqa: F401  (Fixture)

# so liefert der PDF-Leser ein NAK – Name, Adresse, Nummern und Werte frei erfunden
NAK = """
Max Muster
Musterweg 1
8010 Graz
 Datum: 02.03.2026
Netzanschlusskonzept
Ticket: X_0001_0001
Für die Erweiterung der bestehenden Stromerzeugungsanlage vom Typ A auf eine Maximalkapazität von 25 kW in
Die Netzwirksame Leistung der Stromerzeugungsanlage beträgt 12 kVA.
Dieses Netzanschlusskonzept ist bis zum 02.03.2027 gültig.
Zählpunkt: AT0000000000000000000000000000001
Regelkennlinien
Blindleistungsregelung Q(U)
 u_a = 91%
 u_b = 95%
 u_c = 104%
 u_d = 107%
 +Q/S_akt = 0,44
 -Q/S_akt = -0,44
Wirkleistungsregelung P(U)
 u_a = 105%
 u_b = 109%
LFSM-O (Limited Frequency Sensitive Mode - Overfrequency)
"""
# Reihenfolge wie im einfachen Textmodus: Überschriften und Werte durcheinander
NAK_PLAIN = """Netzanschlusskonzept
Wirkleistungsregelung P(U)
Regelkennlinien
Blindleistungsregelung Q(U)
u_a = 91%
u_b = 95%
u_c = 104%
u_d = 107%
+Q/S_akt = 0,44
u_a = 105%
u_b = 109%
Die Netzwirksame Leistung der Stromerzeugungsanlage beträgt 12 kVA.
"""
EV = """Netzanschlusskonzept Ladeeinrichtung
Errichtung einer E-Ladestation mit max. 11,00 kW, dreiphasig.
Dieses Netzanschlusskonzept ist bis zum 01.06.2027 gültig."""


def test_parse_nak():
    r = nakpdf.parse(NAK)
    assert nakpdf.is_nak(NAK)
    assert r["values"] == {"valid_until": "2027-03-02", "max_capacity_kva": 25.0, "contract_kva": 12.0, "contract_unit": "kVA"}
    assert r["curves"] == {"qu_ua": 91.0, "qu_ub": 95.0, "qu_uc": 104.0, "qu_ud": 107.0, "qu_q": 0.44, "pu_ua": 105.0, "pu_ub": 109.0}
    assert r["issued"] == "2026-03-02" and r["number"] == "X_0001_0001"
    assert r["missing"] == ["lfsm_f", "lfsm_droop"]
    assert "Muster" not in str(r) and "AT0000" not in str(r)
    p = nakpdf.parse(NAK_PLAIN)
    assert p["curves"]["qu_ua"] == 91 and p["curves"]["pu_ua"] == 105 and p["values"]["contract_kva"] == 12
    e = nakpdf.parse(EV)
    assert e["values"]["ev_max_kw"] == 11.0 and e["missing"] == []
    assert not nakpdf.is_nak("Stromrechnung Netzanschluss")
    lf = nakpdf.parse(NAK + "Beginn f1 = 50,2 Hz, Statik s = 5 %\n")
    assert lf["curves"]["lfsm_f"] == 50.2 and lf["curves"]["lfsm_droop"] == 5.0


async def test_api_nak_upload_apply_and_plant_docs(client, monkeypatch):  # noqa: F811
    texts = {b"%PDF-nak": NAK, b"%PDF-old": NAK.replace("2027", "2026").replace("12 kVA", "9 kVA"), b"%PDF-ev": EV}
    monkeypatch.setattr(estmk, "pdf_text", lambda data: texts.get(data, ""))
    monkeypatch.setattr(eginvoice, "pdf_text", lambda data: texts.get(data, ""))
    hp = {**H, "Content-Type": "application/pdf", "X-Filename": "NAK.pdf"}
    r = (await client.post("/api/documents", content=b"%PDF-nak", headers=hp)).json()   # automatisch erkannt
    assert r["kind"] == "nak" and "contract_kva" in r["applied"]["changed"] and "qu_ua" in r["applied"]["changed"]
    nak = (await client.get("/api/nak")).json()
    assert nak["config"]["contract_kva"] == 12 and nak["config"]["curves"]["pu_ub"] == 109 and nak["config"]["enabled"]
    assert nak["config"]["valid_until"] == "2027-03-02"
    assert nak["documents"][0]["kind"] == "nak" and nak["documents"][0]["valid_until"] == "2027-03-02"
    # älteres NAK: nur ablegen
    o = (await client.post("/api/documents", content=b"%PDF-old", headers=hp)).json()
    assert o["applied"]["skipped"] and (await client.get("/api/nak")).json()["config"]["contract_kva"] == 12
    # NAK der Wallbox: nur die Ladeleistung
    e = (await client.post("/api/documents?kind=nak", content=b"%PDF-ev", headers=hp)).json()
    assert e["applied"]["changed"] == ["ev_max_kw"]
    assert (await client.get("/api/nak")).json()["config"]["valid_until"] == "2027-03-02"
    # eingescanntes NAK ohne Text: trotzdem ablegen
    s = (await client.post("/api/documents?kind=nak", content=b"%PDF-scan", headers=hp)).json()
    assert s["found"] == [] and "applied" not in s and s["id"]
    # Prüfprotokoll als Foto und Anlagenschema als PDF
    jpg = b"\xff\xd8\xff\xe0" + b"0" * 100
    t = (await client.post("/api/documents?kind=plant&doc_type=test_report&title=Erstpr%C3%BCfung&issued=2026-04-01",
                           content=jpg, headers={**H, "Content-Type": "image/jpeg", "X-Filename": "pruefung.jpg"})).json()
    assert t["kind"] == "plant" and t["title"] == "Erstprüfung"
    f = await client.get(f"/api/documents/{t['id']}/file")
    assert f.headers["content-type"] == "image/jpeg" and f.content == jpg
    sc = (await client.post("/api/documents?kind=plant&doc_type=other", content=b"%PDF-schema", headers=hp)).json()
    pr = await client.patch(f"/api/documents/{sc['id']}", json={"doc_type": "schema"}, headers=H)
    assert pr.status_code == 200, pr.text
    assert pr.json()["info"]["doc_type"] == "schema"
    assert (await client.post("/api/documents?kind=plant", content=b"GIF89a", headers=hp)).status_code == 400
    assert (await client.post("/api/documents?kind=plant&doc_type=xyz", content=b"%PDF-1", headers=hp)).status_code == 400
    nak = (await client.get("/api/nak")).json()
    items = {i["key"]: i for i in nak["check"]["items"]}
    assert "Anlagenschema" not in items["docs"]["text"] and items["tests"]["state"] == "ok"
    lst = (await client.get("/api/documents")).json()
    assert {d["group"] for d in lst if d["kind"] in ("nak", "plant")} == {"Anlage & Netzanschluss"}
    z = await client.get("/api/documents/zip")
    assert z.status_code == 200
    import io
    import zipfile
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert any(n.endswith(".jpg") for n in names)


# Wortlaut wie nach der Texterkennung eines eingescannten NAK (erfundene Werte)
SCAN = """Ticket: X_0002_0002
Anlagenart: E-Ladestation
Netzanschlusskonzept

31. März 2025

Für die Errichtung einer Ladeeinrichtung für Elektrofahrzeuge mit einer max. Leistung von 7,40 kW
Die Netzprüfung (Zusage) ist ab Ausstellungsdatum für 11 Monate gültig.
Notwendigkeit der externen Ansteuerung für Ladeeinrichtungen > 3,68 kVA hingewiesen. bis zum 31. Dezember 2024
"""


def test_parse_scanned_ev_nak():
    r = nakpdf.parse(SCAN)
    assert nakpdf.is_nak(SCAN) and r["issued"] == "2025-03-31" and r["number"] == "X_0002_0002"
    assert r["values"] == {"ev_max_kw": 7.4, "valid_until": "2026-02-28"} and r["missing"] == []


async def test_scanned_nak_via_ocr(client, monkeypatch):  # noqa: F811
    from ems import ocr
    monkeypatch.setattr(estmk, "pdf_text", lambda data: "")
    monkeypatch.setattr(eginvoice, "pdf_text", lambda data: "")
    monkeypatch.setattr(ocr, "available", lambda: False)
    hp = {**H, "Content-Type": "application/pdf", "X-Filename": "scan.pdf"}
    a = (await client.post("/api/documents?kind=nak", content=b"%PDF-scan1", headers=hp)).json()
    assert a["ocr"] == "unavailable" and a["found"] == [] and a["id"]
    e = await client.post("/api/documents", content=b"%PDF-scan2", headers=hp)
    assert e.status_code == 422 and "eingescannt" in e.json()["detail"]
    # Texterkennung vorhanden: dieselbe Datei erneut einlesen ergänzt den Archiveintrag
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "pdf_text", lambda data: SCAN if data != b"%PDF-foto" else "Urlaubsfoto")
    b = (await client.post("/api/documents?kind=nak", content=b"%PDF-scan1", headers=hp)).json()
    assert b["id"] == a["id"] and b["reread"] and b["ocr"] == "used" and b["applied"]["changed"] == ["ev_max_kw"]
    assert (await client.get("/api/nak")).json()["config"]["ev_max_kw"] == 7.4
    c = (await client.post("/api/documents?kind=nak", content=b"%PDF-scan1", headers=hp)).json()
    assert c["duplicate"]
    docs = (await client.get("/api/documents")).json()
    assert [d["title"] for d in docs] == ["Netzanschlusskonzept Ladeeinrichtung"]
    e = await client.post("/api/documents", content=b"%PDF-foto", headers=hp)
    assert e.status_code == 422


def test_ocr_reads_real_scan():
    """Durchlauf mit den Systemprogrammen (übersprungen, wenn sie fehlen)."""
    import io

    import pytest

    from ems import ocr
    pil = pytest.importorskip("PIL.Image")
    if not ocr.available():
        pytest.skip("tesseract/pdftoppm nicht installiert")
    from PIL import ImageDraw, ImageFont
    img = pil.new("RGB", (1240, 600), "white")
    ImageDraw.Draw(img).text((80, 150), "Netzanschlusskonzept\nLadeeinrichtung max. Leistung von 11,00 kW", "black",
                             font=ImageFont.load_default(40))
    buf = io.BytesIO()
    img.save(buf, "PDF", resolution=150)
    r = nakpdf.parse(ocr.pdf_text(buf.getvalue()))
    assert r["values"]["ev_max_kw"] == 11.0
    assert ocr.pdf_text(b"%PDF-kaputt") == ""
