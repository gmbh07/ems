"""Formulare des Netzbetreibers automatisch ausfüllen.

- PDF-Formulare (AcroForm): Feldnamen werden über Schlüsselwörter den Stammdaten, NAK- und Anlagenwerten zugeordnet.
- Installationsdokument (Excel, harmonisierte Vorlage der österreichischen Netzbetreiber): Zeilen werden über ihre
  Beschriftung erkannt; Spalte „Angaben“ aus dem Netzanschlusskonzept, Spalte „nach IBN“ aus dem Prüfprotokoll.
Felder ohne Wert bleiben leer und werden als fehlend gemeldet; Unterschriften und Vermerke des Netzbetreibers
werden nie befüllt.
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import date
from xml.sax.saxutils import escape


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9äöüß_]", "", (s or "").lower())


def _de(v: float | None, nd: int = 1) -> str:
    if v is None:
        return ""
    s = f"{v:.{nd}f}".rstrip("0").rstrip(".") if nd else f"{v:.0f}"
    return s.replace(".", ",")


# ---------------------------------------------------------------------------- Werte aus dem EMS
def context(cfg, devices=None, protocol: dict | None = None, today: date | None = None) -> dict:
    """Alle Werte, die in Formularen vorkommen können (leere Werte = unbekannt)."""
    op, nak = cfg.operator, cfg.nak
    o, i, p = op.owner, op.installer, op.plant
    devices = list(devices or [])
    gens = [d for d in devices if d.kind in ("inverter", "hybrid")]
    wbs = [d for d in devices if d.kind == "wallbox"]
    batts = [d for d in devices if d.kind in ("hybrid", "ems") and d.cfg.battery.capacity_wh]
    rated = sum(d.rated_power or 0 for d in gens)
    cap_kwh = sum(d.cfg.battery.capacity_wh for d in batts) / 1000 if batts else None
    batt_kw = sum((d.max_charge or 0) for d in batts) / 1000 if batts else None
    kwp = p.module_kwp or (sum(pl.kwp for pl in cfg.forecast.planes) if cfg.forecast.planes else None)
    wb = wbs[0] if wbs else None

    def wb_kw(d):
        lp = d.cfg.loadpoint
        w = lp.max_current * lp.phases * lp.voltage
        return min(w, d.cfg.max_power_w) / 1000 if d.cfg.max_power_w else w / 1000

    name = " ".join(x for x in (o.title_pre, o.first_name, o.last_name, o.title_post) if x) or o.company
    city = re.sub(r"^\d{4,5}\s*", "", o.zip_city or p.zip_city).strip()
    types = p.inverter_types or ", ".join(dict.fromkeys(
        f"{d.driver.vendor} {d.driver.model}".strip() for d in gens if getattr(d.driver, "model", None)))
    serials = p.inverter_serials or ", ".join(str(d.v("serial")) for d in gens if d.v("serial"))
    read = {}
    for d in (protocol or {}).get("devices", []):
        for k, v in (d.get("read") or {}).items():
            read.setdefault(k, v)
    pv_desc = []
    if nak.max_capacity_kva:
        pv_desc.append(f"PV {_de(nak.max_capacity_kva)} kVA")
    if cap_kwh:
        pv_desc.append(f"Speicher {_de(cap_kwh)} kWh")
    over_na = max(nak.max_capacity_kva or 0, round(rated / 1000, 1)) > 30.0
    return {
        "owner.salutation": o.salutation, "owner.title_pre": o.title_pre, "owner.title_post": o.title_post,
        "owner.first_name": o.first_name, "owner.last_name": o.last_name or (o.company if o.salutation == "Firma" else ""),
        "owner.company": o.company, "owner.uid": o.uid, "owner.register_no": o.register_no,
        "owner.birth_date": o.birth_date, "owner.street": o.street, "owner.zip_city": o.zip_city,
        "owner.phone": o.phone, "owner.email": o.email, "owner.name": name,
        "owner.address": ", ".join(x for x in (name, o.street, o.zip_city) if x),
        "installer.company": i.company or " ".join(x for x in (i.first_name, i.last_name) if x),
        "installer.uid_register": " / ".join(x for x in (i.uid, i.register_no) if x),
        "installer.street": i.street, "installer.zip_city": i.zip_city, "installer.phone": i.phone,
        "installer.email": i.email,
        "plant.street": p.street or o.street, "plant.zip_city": p.zip_city or o.zip_city,
        "plant.location": p.location, "plant.system_no": p.system_no, "plant.start_date": p.start_date,
        "plant.address": ", ".join(x for x in (p.street or o.street, p.zip_city or o.zip_city, p.location) if x),
        "place_date": f"{city}, {(today or date.today()):%d.%m.%Y}" if city else "",
        "pv.kva": _de(nak.max_capacity_kva), "pv.kva_num": nak.max_capacity_kva,
        "pv.rated_kva_num": round(rated / 1000, 2) if rated else None,
        "pv.contract_num": nak.contract_kva, "pv.kwp_num": kwp, "pv.annual_kwh_num": p.annual_kwh,
        "pv.feed_mode": p.feed_mode, "pv.description": ", ".join(pv_desc),
        "pv.types": types, "pv.serials": serials,
        "batt.kw_num": round(batt_kw, 2) if batt_kw else None, "batt.kwh_num": round(cap_kwh, 2) if cap_kwh else None,
        "batt.coupling": p.storage_coupling, "batt.island": p.island if batts else None,
        "protect.external": over_na, "wlv": nak.relay_required, "envelope": cfg.envelope.enabled,
        "area_id": op.area_id,
        "ev.vendor": getattr(wb.driver, "vendor", "") if wb else "", "ev.model": getattr(wb.driver, "model", "") if wb else "",
        "ev.kw": _de(wb_kw(wb)) if wb else "", "ev.count": str(len(wbs)) if wbs else "",
        "ev.kw_each": _de(wb_kw(wb)) if wb else "",
        "ev.range": f"{_de(min(wb_kw(d) * d.cfg.loadpoint.min_current / d.cfg.loadpoint.max_current for d in wbs))} – "
                    f"{_de(sum(wb_kw(d) for d in wbs))}" if wbs else "",
        "ev.protocol": ("OCPP" if wb and "ocpp" in (wb.cfg.driver or "") else "Modbus TCP") if wb else "",
        "read": read,
    }


# ---------------------------------------------------------------------------- PDF-Formulare
# (Muster auf dem normierten Feldnamen, Schlüssel im Kontext | Festwert); erste passende Regel gewinnt
_SIGN = re.compile(r"unterschrift|stempel")
_OPERATOR = re.compile(r"vermerk|zusatzvermerk|messeinrichtung|vorzählerleitung|netzsystem|schutzmaßnahme|^ohm")
PDF_RULES = [
    (r"^anrede", "owner.salutation"),
    (r"^titelvorangestellt", "owner.title_pre"), (r"^titelnachgestellt", "owner.title_post"),
    (r"^vorname", "owner.first_name"), (r"^nach(name|mane)", "owner.last_name"),
    (r"^geburtsdatum", "owner.birth_date"), (r"^firmennamerechtsform", "owner.company"),
    (r"^uidnummerfirmenbuch", "installer.uid_register"), (r"^uidnummer$", "owner.uid"),
    (r"^firmenbuchnummer$", "owner.register_no"), (r"^firmenname$", "installer.company"),
    (r"errichter$|_3$", None),                      # Errichter-Felder: nach Art weiter unten
    (r"^anlagennummer", "plant.system_no"),
    (r"^nähere?standortangabe", "plant.location"),
    (r"^ortdatum", "place_date"),
    (r"^hersteller", "ev.vendor"), (r"^typ$", "ev.model"), (r"^ladeleistung", "ev.kw"),
    (r"^stk$", "ev.count"), (r"^kw$", "ev.kw_each"), (r"^regelbereich", "ev.range"),
    (r"^kommunikationsprotokoll", "ev.protocol"), (r"^ladungsart", "=AC"), (r"^anschlussobjekt$", "=Privat"),
    (r"^photovoltaik$", "pv.kva"), (r"^photovoltaikauswahl", "=On"), (r"^erzeugungsanlage$", "=On"),
    (r"^beschreibungerzeugungsanlage", "pv.description"),
    (r"^überschusseinspeis", "?surplus"), (r"^volleinspeis", "?full"),
]


def _party_field(n: str) -> str | None:
    """Adress- und Kontaktfelder: Netzbenutzer, Anschlussobjekt/Standort oder Errichter."""
    base = re.sub(r"(_\d+|errichter|anschlussobjekt)$", "", n)
    kind = {"postleitzahlort": "zip_city", "straßehausnummertür": "street", "straßehausnummer": "street",
            "telefonnummer": "phone", "emailadresse": "email"}.get(base)
    if not kind:
        return None
    if n.endswith("errichter") or n.endswith("_3") or (base == "straßehausnummer"):
        return f"installer.{kind}"
    if n.endswith("anschlussobjekt"):
        return f"plant.{kind}"
    if n.endswith("_2"):
        return f"installer.{kind}" if kind in ("phone", "email") else f"plant.{kind}"
    return f"owner.{kind}"


def pdf_fields(data: bytes) -> list[dict]:
    from pypdf import PdfReader
    r = PdfReader(io.BytesIO(data))
    out = []
    for name, f in (r.get_fields() or {}).items():
        ft = f.get("/FT")
        states = [str(s) for s in (f.get("/_States_") or []) if str(s) != "/Off"]
        out.append({"name": name, "type": "text" if ft == "/Tx" else "choice" if states and len(states) > 1 else
                    "check" if ft == "/Btn" else "text", "options": [s.lstrip("/") for s in states]})
    return out


def _label(name: str) -> str:
    s = re.sub(r"[-_]\d+$", "", name).replace("-", " ").replace("_", " ")
    s = re.sub(r"(?<=[a-zäöü])(?=[A-ZÄÖÜ])", " ", s)
    return s.strip()


def suggest_pdf(fields: list[dict], ctx: dict) -> list[dict]:
    """Je Feld: Vorschlag und Quelle (auto | missing | sign | operator | choose)."""
    out = []
    for f in fields:
        n = _norm(f["name"])
        val, src = "", "missing"
        if _SIGN.search(n):
            src = "sign"
        elif _OPERATOR.search(n):
            src = "operator"
        else:
            key = _party_field(n)
            if key is None:
                for pat, k in PDF_RULES:
                    if re.search(pat, n):
                        key = k
                        break
            if key:
                if key.startswith("="):
                    val = key[1:]
                elif key.startswith("?"):
                    val = "On" if ctx.get("pv.feed_mode") == key[1:] else "Off"
                else:
                    val = ctx.get(key) or ""
                if f["type"] == "choice" and val:
                    m = [o for o in f["options"] if _norm(o).startswith(_norm(str(val))[:4])]
                    val = m[0] if m else ""
                if f["type"] == "check" and val not in ("On", "Off"):
                    val = "On" if val else ""
                src = "auto" if val else "missing"
            elif f["type"] == "choice":
                src = "choose"
            elif f["type"] == "check":
                src = "choose"
        out.append({**f, "label": _label(f["name"]), "value": val, "source": src})
    return out


def fill_pdf(data: bytes, values: dict[str, str]) -> bytes:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject
    reader = PdfReader(io.BytesIO(data))
    fields = reader.get_fields() or {}
    w = PdfWriter(clone_from=reader)
    vals = {}
    for k, v in values.items():
        if k not in fields or v in (None, ""):
            continue
        if fields[k].get("/FT") == "/Btn":
            states = [str(s) for s in (fields[k].get("/_States_") or [])]
            want = "/" + str(v).lstrip("/")
            hit = [s for s in states if s == want] or [s for s in states if _norm(s).startswith(_norm(want)[:4])]
            if not hit:
                continue
            vals[k] = NameObject(hit[0])
        else:
            vals[k] = str(v)
    for page in w.pages:
        w.update_page_form_field_values(page, vals, auto_regenerate=False)
        # Auswahlknöpfe/Kästchen: sichtbaren Zustand (/AS) je Widget setzen
        for ref in page.get("/Annots") or []:
            a = ref.get_object()
            par = a.get("/Parent")
            name = a.get("/T") if a.get("/T") is not None else (par.get_object().get("/T") if par else None)
            if name is None or str(name) not in vals or not isinstance(vals[str(name)], NameObject):
                continue
            states = list((a.get("/AP") or {}).get("/N", {}).keys()) if a.get("/AP") else []
            want = vals[str(name)]
            a[NameObject("/AS")] = want if want in states else NameObject("/Off")
            if par is not None:
                par.get_object()[NameObject("/V")] = want
            else:
                a[NameObject("/V")] = want
    w.set_need_appearances_writer(True)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------- Installationsdokument (Excel)
_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _xlsx_sheet(z: zipfile.ZipFile) -> str:
    names = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    if not names:
        raise ValueError("Keine Tabelle in der Excel-Datei")
    return names[0]


def _shared(z: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    import xml.etree.ElementTree as ET
    root = ET.fromstring(z.read("xl/sharedStrings.xml"))
    return ["".join(t.text or "" for t in si.iter(f"{{{_NS}}}t")) for si in root.findall(f"{{{_NS}}}si")]


def xlsx_cells(data: bytes) -> dict[str, str]:
    """Zellinhalte (Text) der ersten Tabelle: {"A9": "Name und Anschrift …"}."""
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        sh, root = _shared(z), ET.fromstring(z.read(_xlsx_sheet(z)))
    out = {}
    for c in root.iter(f"{{{_NS}}}c"):
        t, v = c.get("t"), c.find(f"{{{_NS}}}v")
        if t == "s" and v is not None:
            out[c.get("r")] = sh[int(v.text)]
        elif t == "inlineStr":
            out[c.get("r")] = "".join(x.text or "" for x in c.iter(f"{{{_NS}}}t"))
        elif v is not None:
            out[c.get("r")] = v.text or ""
    return out


def _opt(text: str, chosen: str | None) -> str:
    """„o ja o nein“ → „☒ ja ☐ nein“."""
    parts = [p.strip() for p in re.split(r"\bo\s+", text) if p.strip()]
    if not chosen or not parts:
        return ""
    return "   ".join(("☒ " if _norm(p).startswith(_norm(chosen)[:5]) else "☐ ") + p for p in parts)


# Zeilen des Installationsdokuments: (Muster der Beschriftung in Spalte A/B, Wert für „Angaben“, Wert nach IBN)
def _install_rows(ctx: dict) -> list[tuple[str, object, object]]:
    r, yes = ctx["read"], (lambda b: None if b is None else ("ja" if b else "nein"))
    feed = {"surplus": "Überschuss", "full": "Volleinspeisung"}.get(ctx["pv.feed_mode"])
    prot = "ext. Netzentkupplungsschutz" if ctx["protect.external"] else "Selbsttätig"
    qu = ";".join(_de(r.get(k)) for k in ("qu_ua", "qu_ub", "qu_uc", "qu_ud")) if r.get("qu_ua") else None
    return [
        (r"^Name und Anschrift des Netzbenutzers", ctx["owner.address"], None),
        (r"^Gewünschter Beginn", ctx["plant.start_date"], None),
        (r"^Auflistung der Einzelanlagen", ctx["plant.address"], None),
        (r"^Art der Primärenergiequelle", "@Sonne", None),
        (r"^Wechselrichter Type", ctx["pv.types"], None),
        (r"^Wechselrichter Seriennummer", ctx["pv.serials"], None),
        (r"^Maximale beantragte Höchstleistung", ctx["pv.contract_num"], ctx["pv.contract_num"]),
        (r"^Modulleistung", ctx["pv.kwp_num"], ctx["pv.kwp_num"]),
        (r"^Prognostizierte Jahresenergiemenge", ctx["pv.annual_kwh_num"], None),
        (r"^Generator-/Wechselrichternennleistung", ctx["pv.kva_num"], ctx["pv.rated_kva_num"]),
        (r"^Betriebsweise", "@" + feed if feed else None, "@" + feed if feed else None),
        (r"^Energiespeicher|^Nennleistung$", ctx["batt.kw_num"], ctx["batt.kw_num"]),
        (r"^Kapazität$", ctx["batt.kwh_num"], ctx["batt.kwh_num"]),
        (r"^Kopplung$", None, "@" + ctx["batt.coupling"] if ctx["batt.coupling"] else None),
        (r"^Inselbetriebsfähigkeit", "@" + yes(ctx["batt.island"]) if ctx["batt.island"] is not None else None,
         "@" + yes(ctx["batt.island"]) if ctx["batt.island"] is not None else None),
        (r"^Schutzkonzept", "@" + prot, "@" + prot),
        (r"^Wirkleistungsvorgabe", "@" + yes(ctx["wlv"]), "@" + yes(ctx["wlv"])),
        (r"^Maximalkapazität Pmax", ctx["pv.kva_num"], ctx["pv.kva_num"]),
        (r"^Rückleistungsbeschränkung", ctx["pv.contract_num"], ctx["pv.contract_num"]),
        (r"^Hüllkurvenvorgabe", "@" + yes(ctx["envelope"]), "@" + yes(ctx["envelope"])),
        (r"^Nahbereichs ID", ctx["area_id"], ctx["area_id"]),
        (r"^Stützpunkte für Q\(U\)", None, qu),
        (r"^Einstellwert Überspannung Ueff >> Verzögerung", None, r.get("trip_ov2_t")),
        (r"^Einstellwert Überspannung Ueff >>$", None, r.get("trip_ov2_u")),
        (r"^Einstellwert Überspannung Ueff > Verzögerung", None, r.get("trip_ov1_t")),
        (r"^Einstellwert Überspannung Ueff >$", None, r.get("trip_ov1_u")),
        (r"^Einstellwert Unterspannung Ueff << Verzögerung", None, r.get("trip_uv2_t")),
        (r"^Einstellwert Unterspannung Ueff <<$", None, r.get("trip_uv2_u")),
        (r"^Einstellwert Unterspannung Ueff < Verzögerung", None, r.get("trip_uv1_t")),
        (r"^Einstellwert Unterspannung Ueff <$", None, r.get("trip_uv1_u")),
        (r"^Einstellwert Unterfrequenz Auslöse", None, r.get("trip_uf_t")),
        (r"^Einstellwert Unterfrequenz$", None, r.get("trip_uf_f")),
        (r"^Einstellwert Überfrequenz Verzögerung", None, r.get("trip_of_t")),
        (r"^Einstellwert Überfrequenz$", None, r.get("trip_of_f")),
        (r"^Frequenzschwellwert für Beginn des LFSM-O", None, r.get("lfsm_f")),
        (r"^Einzustellende Statik", None, r.get("lfsm_droop")),
        (r"^Maximale Zeitverzögerung zur Aktivierung des LFSM-O", None, r.get("lfsm_t")),
    ]


def is_install_doc(cells: dict[str, str]) -> bool:
    return any("Installationsdokument" in v for v in cells.values()) and any(
        re.match(r"^Maximalkapazität", v) for v in cells.values())


def suggest_xlsx(data: bytes, ctx: dict) -> list[dict]:
    """Je erkannter Zeile zwei Felder (Spalte C „Angaben“, Spalte E „nach IBN“)."""
    cells = xlsx_cells(data)
    rows: dict[int, str] = {}
    for ref, v in cells.items():                      # Beschriftung: Spalte B (Unterpunkt), sonst A
        m = re.match(r"([AB])(\d+)$", ref)
        if m and v.strip() and (m[1] == "B" or int(m[2]) not in rows):
            rows[int(m[2])] = v.strip()
    ibn_row = min((int(r[1:]) for r, v in cells.items() if r.startswith("E") and "nach IBN" in v), default=0)
    out, used = [], set()
    rules = _install_rows(ctx)
    for n in sorted(rows):
        label = re.sub(r"\s+", " ", rows[n])
        for pat, va, vb in rules:
            if pat in used or not re.search(pat, label):
                continue
            used.add(pat)
            for col, val, phase in (("C", va, "Angaben (Antrag)"), ("E", vb, "nach Inbetriebnahme")):
                if col == "E" and (not ibn_row or n <= ibn_row):
                    continue
                cur = cells.get(f"{col}{n}", "")
                if cur and not cur.lstrip().startswith("o ") and val is None:
                    continue                          # vom Netzbetreiber vorbefüllt
                if isinstance(val, str) and val.startswith("@"):
                    val = _opt(cur, val[1:]) or None
                shown = "" if val is None else (_de(val, 2) if isinstance(val, float) else str(val))
                out.append({"name": f"{col}{n}", "label": f"{label} – {phase}", "type": "text", "options": [],
                            "value": shown, "source": "auto" if shown else "missing",
                            "numeric": isinstance(val, (int, float)) and not isinstance(val, bool)})
            break
    return out


def _cell_xml(ref: str, value: str, style: str | None) -> str:
    s = f' s="{style}"' if style else ""
    num = re.fullmatch(r"-?\d+(?:[.,]\d+)?", value or "")
    if num:
        return f'<c r="{ref}"{s}><v>{value.replace(",", ".")}</v></c>'
    return f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">{escape(value)}</t></is></c>'


def _col_idx(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref)[0]:
        n = n * 26 + ord(ch) - 64
    return n


def fill_xlsx(data: bytes, values: dict[str, str]) -> bytes:
    """Zellen setzen, ohne den Rest der Datei anzufassen (Text-Ersetzung im Tabellen-XML)."""
    zin = zipfile.ZipFile(io.BytesIO(data))
    sheet = _xlsx_sheet(zin)
    xml = zin.read(sheet).decode("utf-8")
    for ref, val in values.items():
        if not re.fullmatch(r"[A-Z]{1,3}\d{1,5}", ref) or val in (None, ""):
            continue
        row = int(re.search(r"\d+", ref)[0])
        cell = re.search(rf'<c r="{ref}"(?:\s[^>]*?)?(?:/>|>.*?</c>)', xml, re.S)
        if cell:
            st = re.search(r'\ss="(\d+)"', cell[0])
            xml = xml[:cell.start()] + _cell_xml(ref, str(val), st[1] if st else None) + xml[cell.end():]
            continue
        rowm = re.search(rf'<row r="{row}"(?:\s[^>]*?)?(?:/>|>.*?</row>)', xml, re.S)
        new = _cell_xml(ref, str(val), None)
        if not rowm:
            nxt = [m for m in re.finditer(r'<row r="(\d+)"', xml) if int(m[1]) > row]
            pos = nxt[0].start() if nxt else xml.index("</sheetData>")
            xml = xml[:pos] + f'<row r="{row}">{new}</row>' + xml[pos:]
            continue
        rx = rowm[0]
        if rx.endswith("/>"):
            rx2 = rx[:-2] + f">{new}</row>"
        else:
            cells = list(re.finditer(r'<c r="([A-Z]+)\d+"', rx))
            after = [c for c in cells if _col_idx(c[1]) > _col_idx(ref)]
            pos = after[0].start() if after else rx.rindex("</row>")
            rx2 = rx[:pos] + new + rx[pos:]
        xml = xml[:rowm.start()] + rx2 + xml[rowm.end():]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zo:
        for item in zin.infolist():
            if item.filename == "xl/calcChain.xml":
                continue
            buf = xml.encode("utf-8") if item.filename == sheet else zin.read(item.filename)
            zo.writestr(item, buf)
    return out.getvalue()


# ---------------------------------------------------------------------------- gemeinsam
def analyse(data: bytes, ctx: dict) -> dict:
    """Formular erkennen und Felder mit Vorschlägen liefern."""
    from .documents import is_xlsx
    if is_xlsx(data):
        cells = xlsx_cells(data)
        return {"format": "xlsx", "title": "Installationsdokument" if is_install_doc(cells) else "Excel-Formular",
                "fields": suggest_xlsx(data, ctx)}
    if data.startswith(b"%PDF"):
        fields = pdf_fields(data)
        if not fields:
            raise ValueError("Die PDF-Datei enthält keine ausfüllbaren Formularfelder")
        return {"format": "pdf", "title": "PDF-Formular", "fields": suggest_pdf(fields, ctx)}
    raise ValueError("Unterstützt werden ausfüllbare PDF-Formulare und Excel-Vorlagen (.xlsx)")


def fill(data: bytes, values: dict[str, str]) -> tuple[bytes, str]:
    from .documents import XLSX, is_xlsx
    if is_xlsx(data):
        return fill_xlsx(data, values), XLSX
    return fill_pdf(data, values), "application/pdf"


def is_form(data: bytes) -> bool:
    from .documents import is_xlsx
    if is_xlsx(data):
        return True
    if not data.startswith(b"%PDF"):
        return False
    try:
        return bool(pdf_fields(data))
    except Exception:
        return False
