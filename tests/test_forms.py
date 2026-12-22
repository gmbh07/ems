"""Formulare des Netzbetreibers ausfüllen und strenge 30-kVA-Grenze (erfundene Daten und Mini-Formulare)."""
import io
import zipfile
from datetime import date

from ems import forms, nak
from ems.config import Config, DeviceConfig
from ems.control.controller import Controller
from ems.device import Device
from ems.drivers.base import Driver

CFG = {"nak": {"max_capacity_kva": 30, "contract_kva": 18, "relay_required": True},
       "operator": {"area_id": 4, "owner": {"salutation": "Herr", "first_name": "Max", "last_name": "Muster",
                                            "street": "Hauptplatz 1", "zip_city": "8010 Graz", "phone": "0316 000000"},
                    "installer": {"company": "Elektro Beispiel GmbH", "phone": "0316 111111", "zip_city": "8020 Graz"},
                    "plant": {"location": "Gst 1/1, KG Beispiel", "module_kwp": 32.5}}}


def _pdf_form() -> bytes:
    """Kleines AcroForm-PDF mit Text-, Kästchen- und Auswahlfeldern."""
    from pypdf import PdfWriter
    from pypdf.generic import (ArrayObject, DictionaryObject, FloatObject, NameObject, NumberObject, StreamObject,
                               TextStringObject)
    w = PdfWriter()
    page = w.add_blank_page(400, 400)

    def ap(*states):
        n = DictionaryObject()
        for s in states:
            n[NameObject(s)] = w._add_object(StreamObject())
        return DictionaryObject({NameObject("/N"): n})

    fields, annots, y = [], [], 380

    def widget(extra, parent=None):
        nonlocal y
        y -= 20
        d = DictionaryObject({NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Widget"),
                              NameObject("/Rect"): ArrayObject([FloatObject(10), FloatObject(y), FloatObject(200),
                                                                FloatObject(y + 15)])})
        d.update(extra)
        if parent is not None:
            d[NameObject("/Parent")] = parent
        ref = w._add_object(d)
        annots.append(ref)
        return ref

    for name in ("Vorname", "Nachname", "Postleitzahl Ort", "Postleitzahl Ort_2", "Telefonnummer_2", "Ort Datum",
                 "Unterschrift Kunde", "Zusatzvermerke", "Photovoltaik"):
        fields.append(widget({NameObject("/FT"): NameObject("/Tx"), NameObject("/T"): TextStringObject(name),
                              NameObject("/DA"): TextStringObject("/Helv 10 Tf 0 g")}))
    for name in ("Photovoltaik-Auswahl", "Volleinspeiser-Auswahl", "Überschusseinspeiser-Auswahl"):
        fields.append(widget({NameObject("/FT"): NameObject("/Btn"), NameObject("/T"): TextStringObject(name),
                              NameObject("/V"): NameObject("/Off"), NameObject("/AS"): NameObject("/Off"),
                              NameObject("/AP"): ap("/On", "/Off")}))
    radio = w._add_object(DictionaryObject({NameObject("/FT"): NameObject("/Btn"), NameObject("/T"): TextStringObject("Anrede"),
                                            NameObject("/Ff"): NumberObject(49152), NameObject("/V"): NameObject("/Off")}))
    kids = ArrayObject([widget({NameObject("/AS"): NameObject("/Off"), NameObject("/AP"): ap(s, "/Off")}, radio)
                        for s in ("/Frau", "/Herr", "/Firma")])
    radio.get_object()[NameObject("/Kids")] = kids
    fields.append(radio)
    page[NameObject("/Annots")] = ArrayObject(annots)
    w._root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject(fields)})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_pdf_form_fill():
    data = _pdf_form()
    assert forms.is_form(data)
    ctx = forms.context(Config.model_validate(CFG), [], today=date(2026, 12, 22))
    a = forms.analyse(data, ctx)
    f = {x["name"]: x for x in a["fields"]}
    assert f["Vorname"]["value"] == "Max" and f["Nachname"]["value"] == "Muster"
    assert f["Postleitzahl Ort"]["value"] == "8010 Graz"            # Netzbenutzer
    assert f["Postleitzahl Ort_2"]["value"] == "8010 Graz"          # Standort = Adresse, wenn nicht eigens angegeben
    assert f["Telefonnummer_2"]["value"] == "0316 111111"           # _2 bei Telefon = Errichter
    assert f["Ort Datum"]["value"] == "Graz, 22.12.2026"
    assert f["Unterschrift Kunde"]["source"] == "sign" and f["Zusatzvermerke"]["source"] == "operator"
    assert f["Photovoltaik"]["value"] == "30" and f["Photovoltaik-Auswahl"]["value"] == "On"
    assert f["Überschusseinspeiser-Auswahl"]["value"] == "On" and f["Volleinspeiser-Auswahl"]["value"] == "Off"
    assert f["Anrede"]["value"] == "Herr" and f["Anrede"]["type"] == "choice"
    out, mime = forms.fill(data, {k: v["value"] for k, v in f.items() if v["value"]} | {"Zusatzvermerke": ""})
    assert mime == "application/pdf"
    from pypdf import PdfReader
    r = PdfReader(io.BytesIO(out))
    got = {k: v.get("/V") for k, v in r.get_fields().items()}
    assert got["Vorname"] == "Max" and got["Telefonnummer_2"] == "0316 111111"
    assert got["Anrede"] == "/Herr" and got["Photovoltaik-Auswahl"] == "/On"
    states = [a.get_object().get("/AS") for a in r.pages[0]["/Annots"] if a.get_object().get("/Parent")]
    assert states == ["/Off", "/Herr", "/Off"]                       # sichtbarer Zustand der Auswahlknöpfe


def _xlsx() -> bytes:
    cells = {"A1": "Installationsdokument Typ A", "E8": "nach IBN", "A9": "Name und Anschrift des Netzbenutzers",
             "A24": "Betriebsweise", "C24": "o Volleinspeisung o Überschusseinspeisung", "E24": "o Volleinspeisung o Überschusseinspeisung",
             "A36": "Maximalkapazität Pmax", "B45": "Einstellwert Überspannung Ueff >>", "C45": "115"}
    sst = [v for v in cells.values() if not v.isdigit()]
    rows = {}
    for ref, v in cells.items():
        rows.setdefault(int(ref[1:]), []).append(
            f'<c r="{ref}" s="3"><v>{v}</v></c>' if v.isdigit() else f'<c r="{ref}" s="2" t="s"><v>{sst.index(v)}</v></c>')
    sheet = ('<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             "<sheetData>" + "".join(f'<row r="{n}">{"".join(c)}</row>' for n, c in sorted(rows.items()))
             + "</sheetData></worksheet>")
    ss = ('<?xml version="1.0" encoding="UTF-8"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
          + "".join(f"<si><t>{v.replace('>', '&gt;')}</t></si>" for v in sst) + "</sst>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/sharedStrings.xml", ss)
    return buf.getvalue()


def test_install_doc_fill():
    data = _xlsx()
    ctx = forms.context(Config.model_validate(CFG), [], {"devices": [{"read": {"trip_ov2_u": 115.0}}]})
    a = forms.analyse(data, ctx)
    assert a["format"] == "xlsx" and a["title"] == "Installationsdokument"
    f = {x["name"]: x for x in a["fields"]}
    assert f["C9"]["value"] == "Max Muster, Hauptplatz 1, 8010 Graz"
    assert f["C24"]["value"].startswith("☐ Volleinspeisung") and "☒ Überschuss" in f["C24"]["value"]
    assert f["C36"]["value"] == "30" and f["E36"]["value"] == "30"
    assert "C45" not in f and f["E45"]["value"] == "115"          # Vorgabe des Netzbetreibers bleibt, Ist-Wert aus dem Prüfprotokoll
    out, _ = forms.fill(data, {"C9": f["C9"]["value"], "E36": "30", "E45": "115", "C24": f["C24"]["value"], "C70": "neu"})
    cells = forms.xlsx_cells(out)
    assert cells["C9"] == "Max Muster, Hauptplatz 1, 8010 Graz" and cells["E36"] == "30" and cells["C45"] == "115"
    assert cells["C70"] == "neu" and cells["A9"] == "Name und Anschrift des Netzbenutzers"
    # Reihenfolge der Zellen in der Zeile bleibt gültig (C vor E)
    xml = zipfile.ZipFile(io.BytesIO(out)).read("xl/worksheets/sheet1.xml").decode()
    assert xml.index('r="C24"') < xml.index('r="E24"') and xml.index('r="A36"') < xml.index('r="E36"')


class Drv(Driver):
    def __init__(self):
        super().__init__({})
        self.capabilities = {"pv_limit"}

    async def read(self):
        return {"ac_power": 1000}


def _ctl(rated_w, function="flow", **cfg):
    c = Config.model_validate({"nak": {"enabled": True, "max_capacity_kva": 30, "contract_kva": 18}, **cfg})
    devs = [Device(DeviceConfig(id=f"wr{i}", driver="x", host="h", kind="inverter", rated_power_w=w, function=function),
                   Drv()) for i, w in enumerate(rated_w)]
    return Controller(c, devs)


def test_strict_na_limit():
    by = lambda ctl, **kw: {i["key"]: i for i in nak.check(ctl.cfg, ctl, **kw)["items"]}
    r = by(_ctl([20000, 10040]))["capacity"]                          # 30,04 → 30,0 kVA: ohne NA-Schutz
    assert r["state"] == "ok" and "keine Toleranz" in r["text"]
    r = by(_ctl([20000, 10060]))["capacity"]                          # 30,06 → 30,1 kVA: über der Grenze
    assert r["state"] == "err" and "NA-Schutz" in r["text"]
    # auch reine Monitoring-Wechselrichter zählen zur installierten Leistung
    assert by(_ctl([20000, 10060], function="monitor"))["capacity"]["state"] == "err"
    # Grenze aus den Anschlussregeln des Netzbetreibers
    ctl = _ctl([25000], nak={"enabled": True, "max_capacity_kva": 25, "contract_kva": 18})
    assert "NA-Schutz" not in by(ctl)["capacity"]["text"]
    rules = {"limits": {"na_protection_kva": 20.0}}
    assert "Über 20,0 kVA" in by(ctl, rules=rules)["capacity"]["text"]
    docs = by(ctl, rules=rules)["docs"]["text"]
    assert "Netzentkuppelschutz" in docs


async def test_operator_api(tmp_path):
    import httpx

    from ems.api import create_app
    from ems.app import EmsApp

    raw = {"database": str(tmp_path / "ems.db"), "site": {"control_interval_s": 0.3}, "system": {"demo_port": 5337}}
    app = EmsApp(Config.model_validate(raw), raw)
    await app.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(app)), base_url="http://t",
                                 headers={"X-Requested-With": "ems"}) as c:
        assert (await c.post("/api/auth/setup", json={"username": "admin", "password": "geheim123"})).status_code == 200
        assert (await c.put("/api/settings/operator", json=CFG["operator"])).status_code == 200
        r = await c.post("/api/documents?kind=operator", content=_pdf_form(), headers={"X-Filename": "Formular-Anmeldung-fuer-PV.pdf"})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["doc_type"] == "form" and j["title"] == "Formular: Anmeldung für PV"
        xl = (await c.post("/api/documents?kind=operator", content=_xlsx(), headers={"X-Filename": "Installationsdokument_leer.xlsx"})).json()
        assert xl["doc_type"] == "form"
        assert (await c.post("/api/documents?kind=operator", content=b"hallo", headers={"X-Filename": "x.txt"})).status_code == 400
        st = (await c.get("/api/operator")).json()
        assert {f["id"] for f in st["forms"]} == {j["id"], xl["id"]} and st["rules"] is None
        assert st["limits"][0]["key"] == "na_protection_kva" and st["limits"][0]["value"] == 30.0
        a = (await c.get(f"/api/forms/{j['id']}")).json()
        vals = {f["name"]: f["value"] for f in a["fields"] if f["value"]}
        assert vals["Vorname"] == "Max"
        r = await c.post(f"/api/forms/{j['id']}/fill", json={"values": vals})
        assert r.status_code == 200 and r.content.startswith(b"%PDF") and "_ausgefuellt.pdf" in r.headers["content-disposition"]
        r = await c.post(f"/api/forms/{xl['id']}/fill", json={"values": {"C9": "Max Muster"}, "archive": True})
        assert r.status_code == 200
        st = (await c.get("/api/operator")).json()
        assert any(f["doc_type"] == "form_filled" for f in st["forms"])
        # ohne Konzept gibt es keine Hüllkurve für den Nahbereich
        assert (await c.post("/api/operator/envelope", json={"area_id": 3})).status_code == 404
        assert app.cfg.operator.area_id == 3
        assert (await c.get("/api/nak")).status_code == 200
    await app.stop()
