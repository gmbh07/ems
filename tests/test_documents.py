"""Belege: Stromrechnung (Energie Steiermark) auswerten, OeMAG-Gutschrift übernehmen, Belegarchiv."""
import sqlite3

import pytest

from ems import dbexport, eginvoice, estmk
from tests.test_oemag import H, MONTHLY, client  # noqa: F401  (Fixture)

# so liefert der PDF-Leser (Layout-Modus) eine Rechnung – alle Personendaten und Nummern frei erfunden
BILL = """
                                                        Rechnungsnummer:                 12345/100/2025
                                                        Rechnungsdatum:                      20.03.2025
     Max Muster, Musterweg 1, 8010 Graz
    Strom - Jahresabrechnung 2024/25
    Abrechnungszeitraum: 01.12.2024 - 28.02.2025
     Energieentgelte                                         100,00 EUR
     Rechnungsbetrag                                         500,00 EUR
     Energie Steiermark Kunden GmbH, A-8010 Graz
    Energieentgelte
    Position                         Zeitraum       Verrechnungsbasis Verrechnungspreis Betrag in EUR
    Grundgebühr                  01.12.24-28.02.25      3,00 Monate      3,50 /Monate        10,50
    Energiepreis                 01.12.24-31.12.24     300,00 kWh       10,00 ct/kWh        30,00
    Energiepreis > 3.800 kWh/Jahr 01.12.24-31.12.24    100,00 kWh        6,00 ct/kWh         6,00
                                 01.01.25-28.02.25     500,00 kWh       12,00 ct/kWh        60,00
    Rabatt 5% von 1000 kWh/Jahr
    (100.0 % verrechnet)         01.01.25-31.01.25      50,00 kWh      -12,00 ct/kWh        -6,00
    Summe Energieentgelte                                                                  100,50
    Einspeisung
    AgrarStrom Sonne 0% USt          AT0000000000000000000000000000001
    AgrarStrom Sonne 0% USt      01.12.24-28.02.25     100,00 kWh       -8,00 ct/kWh        -8,00
                                 01.12.24-28.02.25     300,00 kWh       -4,00 ct/kWh       -12,00
    Netzentgelte
    Netzleistung NE 7 pauschale Leistung 01.12.24-28.02.25 3,00 Monate   4,00 /Monate        12,00
    Leistung Einfach             01.12.24-31.12.24     400,00 kWh        6,00 ct/kWh        24,00
                                 01.01.25-28.02.25     500,00 kWh        8,00 ct/kWh        40,00
    pauschale Leistung           01.01.25-28.02.25      50,00 kWh        5,00 ct/kWh         2,50
    Leistung SNAP                01.01.25-28.02.25      10,00 kWh        4,00 ct/kWh         0,40
    Netzverlustentgelt NE 7      01.12.24-28.02.25     900,00 kWh        0,50 ct/kWh         4,50
    Summe Netzentgelte                                                                      83,40
    Steuern und Abgaben
    Elektrizitätsabgabe (ohne Ebene) 01.12.24-31.12.24 400,00 kWh        0,10 ct/kWh         0,40
                                 01.01.25-28.02.25     500,00 kWh        1,50 ct/kWh         7,50
    AT0000000000000000000000000000001 01.01.25-28.02.25 500,00 kWh       0,70 ct/kWh         3,50
    Summe Steuern und Abgaben                                                               11,40
    Stromkostenzuschuss Bund
    Stromkostenzuschuss          01.12.24-31.12.24     400,00 kWh      -10,00 ct/kWh       -40,00
    Rechnungsbetrag exkl. USt.                                                     420,00    EUR
    Umsatzsteuer (20 %) von 420,00                                                  84,00    EUR
    Rechnungsbetrag inkl. USt.                                                     504,00    EUR
"""


def test_parse_bill_total_price_per_day():
    r = estmk.parse(BILL)
    assert (r["number"], r["issued"], r["period_from"], r["period_to"]) == \
        ("12345/100/2025", "2025-03-20", "2024-12-01", "2025-02-28")
    assert r["total_eur"] == 504.0 and r["title"] == "Strom - Jahresabrechnung 2024/25"
    # Dezember: Energie (300×10 + 100×6)/400 = 9 + Netz 6 + Verlust 0,5 + EA 0,1 = 15,6 × 1,2
    # Jänner/Februar: 12 + 8 + 0,5 + 1,5 + 0,7 = 22,7 × 1,2 – Rabatt, pauschale Leistung, SNAP, Zuschuss zählen nicht
    assert [(p["from_date"], p["to_date"], p["ct"]) for p in r["import"]] == [
        ("2024-12-01", "2024-12-31", 18.72), ("2025-01-01", "2025-02-28", 27.24)]
    # Einspeisung: (8 + 12) € / 400 kWh
    assert r["export"] == [{"from_date": "2024-12-01", "to_date": "2025-02-28", "ct": 5.0}]
    assert "Muster" not in str(r) and "AT0000" not in str(r)


def test_parse_rejects_other_documents():
    with pytest.raises(ValueError):
        estmk.parse("Irgendeine Rechnung\nRechnungsnummer: 1\n")


def test_merge_replaces_imported_and_older_bill_but_keeps_own():
    own = {"from_date": "2024-01-01", "to_date": None, "kind": "fixed", "ct": 30.0, "label": "Mein Tarif"}
    imp = {"from_date": "2024-06-01", "to_date": "2025-06-30", "kind": "fixed", "ct": 20.0, "label": "Import: t.csv"}
    plans = estmk.merge([own, imp], [{"from_date": "2024-12-01", "to_date": "2025-02-28", "ct": 25.0}], True)
    got = [(p["label"], p["from_date"], p["to_date"], p["ct"]) for p in plans]
    assert got == [("Mein Tarif", "2024-01-01", None, 30.0), ("Import: t.csv", "2024-06-01", "2024-11-30", 20.0),
                   (estmk.LABEL, "2024-12-01", "2025-02-28", 25.0), ("Import: t.csv", "2025-03-01", "2025-06-30", 20.0)]
    assert plans[2]["grid_included"] is True
    again = estmk.merge(plans, [{"from_date": "2025-01-01", "to_date": "2025-01-31", "ct": 26.0}], True)
    assert [(p["from_date"], p["to_date"], p["ct"]) for p in again if p["label"] == estmk.LABEL] == [
        ("2024-12-01", "2024-12-31", 25.0), ("2025-01-01", "2025-01-31", 26.0), ("2025-02-01", "2025-02-28", 25.0)]


async def test_api_documents_import_archive_delete(client, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(estmk, "pdf_text", lambda data: BILL if data == b"%PDF-bill" else "nichts")
    monkeypatch.setattr(eginvoice, "pdf_text", lambda data: MONTHLY if data == b"%PDF-oemag" else "nichts")
    hp = {**H, "Content-Type": "application/pdf", "X-Filename": "Rechnung%20M%C3%A4rz.pdf"}
    r = (await client.post("/api/documents", content=b"%PDF-bill", headers=hp)).json()
    assert r["kind"] == "estmk" and r["applied"] == {"import": 2, "export": 1} and r["replaced"] is False
    eco = (await client.get("/api/settings")).json()["economy"]
    bills = [p for p in eco["import_tariffs"] if p["label"] == estmk.LABEL]
    assert [p["ct"] for p in bills] == [18.72, 27.24] and all(p["grid_included"] for p in bills)
    assert [p["ct"] for p in eco["export_tariffs"] if p["label"] == estmk.LABEL] == [5.0]
    assert (await client.post("/api/documents", content=b"%PDF-bill", headers=hp)).json()["duplicate"] is True
    o = (await client.post("/api/documents", content=b"%PDF-oemag", headers=hp)).json()
    assert o["kind"] == "oemag" and o["applied"]["new"] is True and o["period_from"] == "2025-09-01"
    assert len((await client.get("/api/economy/oemag")).json()) == 1
    assert (await client.post("/api/documents", content=b"%PDF-x", headers=hp)).status_code == 422
    lst = (await client.get("/api/documents")).json()
    assert [(d["year"], d["kind"]) for d in lst] == [(2025, "oemag"), (2024, "estmk")]
    assert lst[1]["filename"] == "Rechnung März.pdf" and lst[1]["info"]["import"][0]["ct"] == 18.72
    f = await client.get(f"/api/documents/{lst[1]['id']}/file")
    assert f.status_code == 200 and f.content == b"%PDF-bill" and f.headers["content-type"] == "application/pdf"
    # Analyse-Export enthält keine Belege
    src = tmp_path / "ems.db"
    out = tmp_path / "x.db"
    con = sqlite3.connect(src)
    con.execute(f"VACUUM INTO '{out}'")
    con.close()
    info = dbexport.sanitize(str(out))
    assert info["documents"] == 2
    assert sqlite3.connect(out).execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    # Löschen nimmt die übernommenen Werte zurück
    assert (await client.delete(f"/api/documents/{lst[1]['id']}", headers=H)).status_code == 200
    eco = (await client.get("/api/settings")).json()["economy"]
    assert not [p for p in eco["import_tariffs"] + eco["export_tariffs"] if p["label"] == estmk.LABEL]
    assert (await client.delete(f"/api/documents/{lst[0]['id']}", headers=H)).status_code == 200
    assert (await client.get("/api/economy/oemag")).json() == []
    assert (await client.get("/api/documents")).json() == []


async def test_api_documents_community_groups_and_zip(client, monkeypatch):  # noqa: F811
    import io
    import zipfile
    from tests.test_tariff_plans import INVOICE_EXPORT, INVOICE_QUARTER
    texts = {b"%PDF-bill": BILL, b"%PDF-oemag": MONTHLY, b"%PDF-eeg": INVOICE_EXPORT, b"%PDF-q": INVOICE_QUARTER}
    monkeypatch.setattr(estmk, "pdf_text", lambda data: texts.get(data, "nichts"))
    monkeypatch.setattr(eginvoice, "pdf_text", lambda data: texts.get(data, "nichts"))
    hp = {**H, "Content-Type": "application/pdf"}
    for body in texts:
        r = await client.post("/api/documents", content=body, headers=hp)
        assert r.status_code == 200, r.text
    r = (await client.post("/api/documents", content=b"%PDF-eeg", headers=hp)).json()
    assert r["duplicate"] is True
    comms = {c["name"]: c for c in (await client.get("/api/settings")).json()["economy"]["communities"]}
    assert comms["Muster - BEG"]["months"][0]["export_kwh"] == 1200.5 and comms["Muster - BEG"]["kind"] == "beg"
    assert [m["month"] for m in comms["Muster EEG"]["months"]] == ["2026-01", "2026-02"]
    lst = (await client.get("/api/documents")).json()
    assert [(d["year"], d["group"]) for d in lst] == [
        (2026, "Muster - BEG"), (2026, "Muster EEG"), (2025, "OeMAG-Gutschriften"), (2024, "Stromrechnungen")]
    assert lst[1]["period_from"] == "2026-01-01" and lst[1]["period_to"] == "2026-02-28"
    # ZIP: alle bzw. Auswahl, geordnet nach Jahr/Gruppe
    z = await client.get("/api/documents/zip")
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    names = sorted(zipfile.ZipFile(io.BytesIO(z.content)).namelist())
    assert names[0].startswith("2024/Stromrechnungen/2024-12-01_bis_2025-02-28_12345_100_2025") and len(names) == 4
    assert any(n.startswith("2026/Muster - BEG/") for n in names)
    z = await client.get(f"/api/documents/zip?ids={lst[0]['id']},{lst[2]['id']}&name=Auswahl 2026")
    assert sorted(zipfile.ZipFile(io.BytesIO(z.content)).namelist())[0].startswith("2025/OeMAG-Gutschriften/")
    assert "Auswahl%202026.zip" in z.headers["content-disposition"]
    assert (await client.get("/api/documents/zip?ids=999")).status_code == 404
    # Löschen der Gemeinschafts-Abrechnung nimmt die Monatswerte zurück
    assert (await client.delete(f"/api/documents/{lst[1]['id']}", headers=H)).status_code == 200
    comms = {c["name"]: c for c in (await client.get("/api/settings")).json()["economy"]["communities"]}
    assert comms["Muster EEG"]["months"] == []


async def test_older_upload_endpoints_archive_too(client, monkeypatch):  # noqa: F811
    from tests.test_tariff_plans import INVOICE_IMPORT
    monkeypatch.setattr(eginvoice, "pdf_text", lambda data: MONTHLY if data == b"%PDF-o" else INVOICE_IMPORT)
    hp = {**H, "Content-Type": "application/pdf", "X-Filename": "gs.pdf"}
    assert (await client.post("/api/economy/oemag", content=b"%PDF-o", headers=hp)).status_code == 200
    assert (await client.post("/api/economy/invoice", content=b"%PDF-i", headers=hp)).status_code == 200
    assert (await client.post("/api/economy/invoice", content=b"%PDF-i", headers=hp)).status_code == 200
    lst = (await client.get("/api/documents")).json()
    assert sorted(d["group"] for d in lst) == ["EEG Musterdorf", "OeMAG-Gutschriften"]


def test_parse_bill_fixed_fees_and_breakdown():
    r = estmk.parse(BILL)
    # Grundgebühr 3 × 3,50 und Netz-Pauschale 3 × 4,00 netto, × 1,2 USt.
    assert [(f["name"], f["section"], f["qty"], f["unit"], f["eur"]) for f in r["fixed"]] == [
        ("Grundgebühr", "energy", 3.0, "Monate", 12.6),
        ("Netzleistung NE 7 pauschale Leistung", "grid", 3.0, "Monate", 14.4)]
    # Energie 90 (mit Rabatt), Netz 71,40, Abgaben 11,40, Zuschuss −40 netto; Einspeisung ohne USt.
    assert r["costs"] == {"energy": 108.0, "grid": 85.68, "levy": 13.68, "fixed": 27.0, "subsidy": -48.0,
                          "bonus": 0.0, "feedin": -20.0}


async def test_api_fixed_costs_per_year_and_reparse(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(estmk, "pdf_text", lambda data: BILL)
    hp = {**H, "Content-Type": "application/pdf"}
    did = (await client.post("/api/documents", content=b"%PDF-bill", headers=hp)).json()["id"]
    rows = (await client.get("/api/documents/fixed")).json()
    # 01.12.2024–28.02.2025: 31 von 90 Tagen in 2024
    got = {(x["year"], x["name"]): x["eur"] for x in rows}
    assert got[(2024, "Grundgebühr")] == round(12.6 * 31 / 90, 2) and got[(2025, "Grundgebühr")] == round(12.6 * 59 / 90, 2)
    assert rows[0]["year"] == 2025
    # „neu auswerten“ liest die abgelegte PDF erneut (früher abgelegte Rechnungen bekommen so die Fixgebühren)
    calls = []
    monkeypatch.setattr(estmk, "pdf_text", lambda data: calls.append(data) or BILL)
    r = (await client.post("/api/documents/apply", headers=H)).json()
    assert calls == [b"%PDF-bill"] and did
    assert r["documents"] == 1 and r["import"] == 2
    assert len((await client.get("/api/documents/fixed")).json()) == 4
