"""Netzrelevante Einstellungen der Wechselrichter über SunSpec lesen (nur lesend) und mit dem NAK vergleichen.

Gelesen wird, was das Gerät anbietet:
  Q(U)  Volt-VAR        Modell 126 (ältere Reihe) oder 705 (IEEE 1547)
  P(U)  Volt-Watt       Modell 132 oder 706
  LFSM-O                Modell 127 (Parameter), 134 (Kurve) oder 711 (Frequenz-Droop)
  Abschaltung Spannung  Modell 129/130 (Must Disconnect) oder 707/708 (Must Trip)
  Abschaltung Frequenz  Modell 709/710 (Must Trip)
Registeraufbau nach den offiziellen SunSpec-Modelldefinitionen. Nichts davon wird geschrieben.
"""
from __future__ import annotations

import base64
import hashlib
import time

from .modbus import decode, decode_str

NOMINAL_HZ = 50.0
CHUNK = 100

# Standardwerte TOR Erzeuger Typ A (Österreich) – Vorlage für die NAK-Werte, der Netzbetreiber kann abweichen
TOR_TYPE_A = {
    "qu_ua": 92, "qu_ub": 96, "qu_uc": 105, "qu_ud": 108, "qu_q": 0.436, "pu_ua": 106, "pu_ub": 110,
    "lfsm_f": 50.2, "lfsm_droop": 5, "lfsm_t": 2,
    "trip_ov2_u": 115, "trip_ov2_t": 0.1, "trip_ov1_u": 111, "trip_ov1_t": 60,
    "trip_uv1_u": 80, "trip_uv1_t": 1.5, "trip_uv2_u": 25, "trip_uv2_t": 0.5,
    "trip_of_f": 51.5, "trip_of_t": 0.1, "trip_uf_f": 47.5, "trip_uf_t": 0.1,
}
TRIPS = [("trip_ov2", "Überspannung U>>", "ov", "%"), ("trip_ov1", "Überspannung U>", "ov", "%"),
         ("trip_uv1", "Unterspannung U<", "uv", "%"), ("trip_uv2", "Unterspannung U<<", "uv", "%"),
         ("trip_of", "Überfrequenz f>", "of", "Hz"), ("trip_uf", "Unterfrequenz f<", "uf", "Hz")]
GRIDCODE_MODELS = (126, 127, 129, 130, 132, 134, 705, 706, 707, 708, 709, 710, 711)


def _sf(v: int) -> int:
    v = v - 0x10000 if v >= 0x8000 else v
    return 0 if v == -32768 else v


def _u16(v):
    return None if v == 0xFFFF else v


def _i16(v):
    v = v - 0x10000 if v >= 0x8000 else v
    return None if v == -32768 else v


def _u32(regs, i):
    return decode(regs[i:i + 2], "u32")


def _sc(v, sf):
    return None if v is None else round(v * 10 ** sf, 6)


# ---------------------------------------------------------------- Modelle (regs = Daten ab Offset 2, ohne ID/L)
def _curve_1xx(regs, xname, size, x_u16=True):
    """Gemeinsamer Aufbau von 126/132/134/129/130: Kopf, dann NCrv Kurven zu je `size` Registern."""
    act, modena, ncrv, npt = regs[0], regs[1], regs[5], regs[6]
    sf_x, sf_y = _sf(regs[7]), _sf(regs[8])
    head = 10
    idx = act if act and act <= ncrv else 1
    c = regs[head + (idx - 1) * size: head + idx * size]
    if len(c) < 2 + 2 * npt:
        return None
    n = min(_u16(c[0]) or npt, npt, 20)
    pts = []
    for k in range(n):
        a, b = c[1 + 2 * k + (1 if xname != "tv" else 0)], c[2 + 2 * k + (1 if xname != "tv" else 0)]
        pts.append((a, b))
    return {"active_curve": idx, "enabled": bool(modena & 1), "sf": (sf_x, sf_y), "raw": pts, "c": c}


def parse_126(regs):
    r = _curve_1xx(regs, "vq", 54)
    if not r:
        return None
    sv, sq = r["sf"]
    ref = {1: "% WMax", 2: "% VArMax", 3: "% VArAval"}.get(r["c"][1], "%")
    return {"model": 126, "enabled": r["enabled"], "ref": ref,
            "points": [(_sc(_u16(v), sv), _sc(_i16(q), sq)) for v, q in r["raw"]]}


def parse_132(regs):
    r = _curve_1xx(regs, "vw", 54)
    if not r:
        return None
    sv, sw = r["sf"]
    return {"model": 132, "enabled": r["enabled"], "ref": "% WMax",
            "points": [(_sc(_u16(v), sv), _sc(_i16(w), sw)) for v, w in r["raw"]]}


def parse_134(regs):
    act, modena, ncrv, npt = regs[0], regs[1], regs[5], regs[6]
    sh, sw = _sf(regs[7]), _sf(regs[8])
    idx = act if act and act <= ncrv else 1
    c = regs[10 + (idx - 1) * 58: 10 + idx * 58]
    n = min(_u16(c[0]) or npt, npt, 20)
    pts = [(_sc(_u16(c[1 + 2 * k]), sh), _sc(_i16(c[2 + 2 * k]), sw)) for k in range(n)]
    start, droop = None, None
    for (h1, w1), (h2, w2) in zip(pts, pts[1:]):
        if None not in (h1, w1, h2, w2) and w2 < w1 and h2 > h1:
            start = h1
            droop = round(((h2 - h1) / NOMINAL_HZ) / ((w1 - w2) / 100) * 100, 2)
            break
    return {"model": 134, "enabled": bool(modena & 1), "start_hz": start, "droop_pct": droop, "points": pts}


def parse_127(regs):
    wgra = _sc(_u16(regs[0]), _sf(regs[6]))
    hzstr = _sc(_i16(regs[1]), _sf(regs[7]))
    droop = round(10000 / (wgra * NOMINAL_HZ), 2) if wgra else None
    return {"model": 127, "enabled": bool(regs[4] & 1), "start_hz": None if hzstr is None else round(NOMINAL_HZ + hzstr, 3),
            "droop_pct": droop, "gradient": wgra}


def parse_trip_1xx(model, regs):
    """129/130 Must Disconnect: Punkte (Zeit, Spannung)."""
    act, modena, ncrv, npt = regs[0], regs[1], regs[5], regs[6]
    st, sv = _sf(regs[7]), _sf(regs[8])
    idx = act if act and act <= ncrv else 1
    c = regs[10 + (idx - 1) * 50: 10 + idx * 50]
    n = min(_u16(c[0]) or npt, npt, 20)
    pts = [(_sc(_u16(c[2 + 2 * k]), sv), _sc(_u16(c[1 + 2 * k]), st)) for k in range(n)]
    return {"model": model, "enabled": bool(modena & 1), "kind": "uv" if model == 129 else "ov",
            "points": [p for p in pts if None not in p]}


def _parse_7xx_curve(model, regs):
    """705/706: Kopf (13), Kurven mit fester Länge und NPt Punkten (x u16, y i16)."""
    ena, npt, ncrv = regs[0], regs[3], regs[4]
    sv, sy = _sf(regs[10]), _sf(regs[11])
    fixed = 10 if model == 705 else 5         # ActPt, DeptRef, … ReadOnly laut Modelldefinition
    c = regs[13:13 + fixed + 2 * npt]
    ref_sym = c[1] if len(c) > 1 else None
    pts = [(_sc(_u16(c[fixed + 2 * k]), sv), _sc(_i16(c[fixed + 2 * k + 1]), sy)) for k in range(min(npt, 20))
           if fixed + 2 * k + 1 < len(c)]
    n_act = _u16(c[0]) or len(pts)
    refs = {0: "% WMax", 1: "% VArMax", 2: "% VArAval", 3: "% VAMax"}
    return {"model": model, "enabled": ena == 1, "ref": refs.get(ref_sym, "%"), "points": pts[:n_act]}


def parse_711(regs):
    ena, nctl = regs[0], regs[3]
    sdb, sk = _sf(regs[9]), _sf(regs[10])
    c = regs[12:22]
    if len(c) < 5 or not nctl:
        return None
    db = _u32(c, 0)
    k = _u16(c[4])
    return {"model": 711, "enabled": ena == 1,
            "start_hz": None if db is None else round(NOMINAL_HZ + db * 10 ** sdb, 3),
            "droop_pct": None if k is None else round(k * 10 ** sk * 100, 2)}


def parse_trip_7xx(model, regs):
    """707–710: Must-Trip-Kurve der ersten Kurvengruppe."""
    ena, npt = regs[0], regs[3]
    sx, st = _sf(regs[5]), _sf(regs[6])
    wide = model in (709, 710)            # Frequenz als uint32
    step = 4 if wide else 3
    c = regs[7:]
    must = c[1:2 + npt * step]            # ActPt + Punkte
    n = min(_u16(must[0]) or npt, npt, 20) if must else 0
    pts = []
    for k in range(n):
        o = 1 + k * step
        x = _u32(must, o) if wide else _u16(must[o])
        t = _u32(must, o + (2 if wide else 1))
        if x is not None and t is not None:
            pts.append((round(x * 10 ** sx, 4), round(t * 10 ** st, 4)))
    kind = {707: "uv", 708: "ov", 709: "uf", 710: "of"}[model]
    return {"model": model, "enabled": ena == 1, "kind": kind, "points": pts}


async def read_sunspec(drv) -> dict:
    """Liest alle angebotenen Gridcode-Modelle eines SunSpec-Geräts."""
    out = {"models": sorted(drv.models), "device": {"vendor": drv.vendor, "model": drv.model}}
    if 1 in drv.models:
        start, length = drv.models[1]
        regs = await drv.conn.read(start, min(length, 64), drv.unit_id)
        out["device"].update({"vendor": decode_str(regs[0:16]) or drv.vendor, "model": decode_str(regs[16:32]) or drv.model,
                              "version": decode_str(regs[40:48]), "serial": decode_str(regs[48:64])})

    async def block(mid):
        start, length = drv.models[mid]
        regs = []
        for off in range(0, length, CHUNK):
            regs += await drv.conn.read(start + off, min(CHUNK, length - off), drv.unit_id)
        return regs
    res = {}
    for mid in GRIDCODE_MODELS:
        if mid not in drv.models:
            continue
        try:
            regs = await block(mid)
            if mid == 126:
                res["qu"] = parse_126(regs)
            elif mid == 705 and not res.get("qu"):
                res["qu"] = _parse_7xx_curve(705, regs)
            elif mid == 132:
                res["pu"] = parse_132(regs)
            elif mid == 706 and not res.get("pu"):
                res["pu"] = _parse_7xx_curve(706, regs)
            elif mid == 127:
                res["lfsm"] = parse_127(regs)
            elif mid == 134 and not res.get("lfsm"):
                res["lfsm"] = parse_134(regs)
            elif mid == 711 and not res.get("lfsm"):
                res["lfsm"] = parse_711(regs)
            elif mid in (129, 130):
                res.setdefault("trips", []).append(parse_trip_1xx(mid, regs))
            elif mid in (707, 708, 709, 710):
                res.setdefault("trips", []).append(parse_trip_7xx(mid, regs))
        except Exception as e:                      # ein defektes Modell soll den Rest nicht verhindern
            res.setdefault("errors", []).append(f"Modell {mid}: {e}")
    out.update(res)
    return out


# ---------------------------------------------------------------- Vergleich mit dem NAK
def _interp(pts, x):
    pts = sorted(p for p in pts if None not in p)
    if not pts:
        return None
    if x <= pts[0][0]:
        return pts[0][1]
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= x <= x2:
            return y1 if x2 == x1 else y1 + (y2 - y1) * (x - x1) / (x2 - x1)
    return pts[-1][1]


def _row(label, soll, ist, ok, unit="", note=""):
    return {"label": label, "soll": soll, "ist": ist, "ok": ok, "unit": unit, "note": note}


def _fmt(v, d=2):
    if v is None:
        return "–"
    s = f"{v:.{d}f}".rstrip("0").rstrip(".")
    return s.replace(".", ",")


def compare(curves: dict, read: dict) -> list[dict]:
    """Zeilen Soll/Ist je Prüfpunkt. ok: True | False | None (nicht lesbar / kein Sollwert)."""
    rows = []
    c = curves or {}
    tol_v, tol_y = 0.5, 2.0

    # Q(U)
    qu = read.get("qu")
    if all(k in c for k in ("qu_ua", "qu_ub", "qu_uc", "qu_ud", "qu_q")):
        q = c["qu_q"] * 100 if c["qu_q"] <= 1 else c["qu_q"]
        soll = [(c["qu_ua"], q), (c["qu_ub"], 0.0), (c["qu_uc"], 0.0), (c["qu_ud"], -q)]
        for name, (u, y) in zip("abcd", soll):
            if not qu:
                rows.append(_row(f"Q(U) Punkt {name}", f"{_fmt(u)} % → {_fmt(y)} %", "nicht über Modbus lesbar", None))
                continue
            ist = _interp(qu["points"], u)
            ok = ist is not None and abs(ist - y) <= tol_y
            note = "" if ok or qu.get("ref") in ("% VAMax", "%") else f"Bezug im Gerät: {qu.get('ref')} – ggf. umrechnen"
            rows.append(_row(f"Q(U) Punkt {name}", f"{_fmt(u)} % → {_fmt(y)} %", f"{_fmt(u)} % → {_fmt(ist)} {qu.get('ref', '%')}",
                             ok, note=note))
        if qu:
            rows.append(_row("Q(U) aktiv", "ein", "ein" if qu["enabled"] else "aus", bool(qu["enabled"])))
    # P(U)
    pu = read.get("pu")
    if all(k in c for k in ("pu_ua", "pu_ub")):
        for name, (u, y) in zip("ab", [(c["pu_ua"], 100.0), (c["pu_ub"], 0.0)]):
            if not pu:
                rows.append(_row(f"P(U) Punkt {name}", f"{_fmt(u)} % → {_fmt(y)} %", "nicht über Modbus lesbar", None))
                continue
            ist = _interp(pu["points"], u)
            ok = ist is not None and abs(ist - y) <= tol_y
            # Knick prüfen: kurz unter u_a noch 100 %, kurz darüber muss die Reduktion schon laufen
            if ok and name == "a":
                before = _interp(pu["points"], u - 1.0)
                after = _interp(pu["points"], u + 1.0)
                expect = 100.0 - 100.0 / max(0.1, c["pu_ub"] - u)
                ok = (before is not None and before >= 100 - tol_y and after is not None
                      and abs(after - expect) <= 5.0)
                if not ok and after is not None:
                    ist = after
                    rows.append(_row("P(U) Punkt a", f"{_fmt(u)} % → 100 %, darüber fallend",
                                     f"bei {_fmt(u + 1)} % noch {_fmt(after)} % (Soll {_fmt(expect)} %)", False,
                                     note="Reduktion beginnt im Gerät bei einer anderen Spannung"))
                    continue
            rows.append(_row(f"P(U) Punkt {name}", f"{_fmt(u)} % → {_fmt(y)} %", f"{_fmt(u)} % → {_fmt(ist)} %", ok))
        if pu:
            rows.append(_row("P(U) aktiv", "ein", "ein" if pu["enabled"] else "aus", bool(pu["enabled"])))
    # LFSM-O
    lf = read.get("lfsm")
    if "lfsm_f" in c:
        if lf and lf.get("start_hz") is not None:
            rows.append(_row("LFSM-O Beginn", f"{_fmt(c['lfsm_f'])} Hz", f"{_fmt(lf['start_hz'], 3)} Hz",
                             abs(lf["start_hz"] - c["lfsm_f"]) <= 0.02))
        else:
            rows.append(_row("LFSM-O Beginn", f"{_fmt(c['lfsm_f'])} Hz", "nicht über Modbus lesbar", None))
    if "lfsm_droop" in c:
        if lf and lf.get("droop_pct") is not None:
            rows.append(_row("LFSM-O Statik", f"{_fmt(c['lfsm_droop'])} %", f"{_fmt(lf['droop_pct'])} %",
                             abs(lf["droop_pct"] - c["lfsm_droop"]) <= 0.2))
        else:
            rows.append(_row("LFSM-O Statik", f"{_fmt(c['lfsm_droop'])} %", "nicht über Modbus lesbar", None))
    # Abschaltwerte
    trips = read.get("trips") or []
    for key, label, kind, unit in TRIPS:
        if f"{key}_u" not in c and f"{key}_f" not in c:
            continue
        x = c.get(f"{key}_u", c.get(f"{key}_f"))
        t = c.get(f"{key}_t")
        soll = f"{_fmt(x)} {unit}" + (f", ≤ {_fmt(t)} s" if t is not None else "")
        pts = [p for tr in trips if tr["kind"] == kind for p in tr["points"]]
        if not pts:
            rows.append(_row(label, soll, "nicht über Modbus lesbar", None))
            continue
        tol = 1.0 if unit == "%" else 0.05
        near = [p for p in pts if abs(p[0] - x) <= tol]
        if not near:
            rows.append(_row(label, soll, "kein Abschaltpunkt bei diesem Wert", False,
                             note="Punkte: " + "; ".join(f"{_fmt(a)} {unit}/{_fmt(b)} s" for a, b in pts[:6])))
            continue
        a, b = min(near, key=lambda p: p[1])
        ok = t is None or b <= t + 0.02
        rows.append(_row(label, soll, f"{_fmt(a)} {unit}, {_fmt(b)} s", ok))
    if "trip_ov1_u" in c:
        rows.append(_row("10-min-Mittelwert U >", f"{_fmt(c['trip_ov1_u'])} %", "über SunSpec nicht abbildbar", None,
                         note="am Wechselrichter bzw. im Parameterauszug prüfen"))
    return rows


def protocol(cfg, devices: list[dict], user: str | None = None) -> dict:
    """Prüfprotokoll: je Wechselrichter die gelesenen Werte und der Vergleich mit dem NAK."""
    nak = cfg.nak
    out = []
    for d in devices:
        rows = compare(nak.curves, d.get("read") or {}) if d.get("read") else []
        oks = [r["ok"] for r in rows]
        out.append({**d, "rows": rows,
                    "summary": {"ok": oks.count(True), "bad": oks.count(False), "unread": oks.count(None)}})
    return {"ts": time.time(), "user": user, "site": cfg.site.name,
            "nak": {"valid_until": nak.valid_until, "max_capacity_kva": nak.max_capacity_kva,
                    "contract_kva": nak.contract_kva, "contract_unit": nak.contract_unit},
            "devices": out}


def _esc(v) -> str:
    import html
    return html.escape("" if v is None else str(v))


PRINT_JS = 'document.querySelector("button").onclick = () => print();'
PRINT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'; "
             f"script-src 'sha256-{base64.b64encode(hashlib.sha256(PRINT_JS.encode()).digest()).decode()}'")


def render_html(p: dict, cfg) -> str:
    """Druckfertiges Prüfprotokoll (im Browser „Drucken → Als PDF speichern“)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(cfg.site.timezone)
    except Exception:
        tz = None
    when = datetime.fromtimestamp(p["ts"], tz).strftime("%d.%m.%Y %H:%M")
    nak = p.get("nak") or {}
    mark = {True: ('<span class="ok">✔ passt</span>'), False: ('<span class="bad">✘ weicht ab</span>'),
            None: ('<span class="na">– nicht lesbar</span>')}
    parts = [f"""<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><title>Prüfprotokoll {when}</title>
<style>body{{font:13px/1.45 system-ui,sans-serif;color:#111;max-width:900px;margin:24px auto;padding:0 16px}}
h1{{font-size:20px;margin:0 0 4px}}h2{{font-size:16px;margin:22px 0 6px;border-bottom:1px solid #999}}
table{{border-collapse:collapse;width:100%;margin:6px 0}}td,th{{border:1px solid #bbb;padding:4px 6px;text-align:left;vertical-align:top}}
th{{background:#eee}}.ok{{color:#11772b;font-weight:600}}.bad{{color:#b3261e;font-weight:600}}.na{{color:#666}}
.muted{{color:#555}}.sig{{display:flex;gap:40px;margin-top:40px}}.sig div{{flex:1;border-top:1px solid #333;padding-top:4px}}
@media print{{button{{display:none}}body{{margin:0}}}}</style></head><body>
<button style="float:right">Drucken / als PDF speichern</button><script>{PRINT_JS}</script>
<h1>Prüfprotokoll Netzeinstellungen der Wechselrichter</h1>
<div class="muted">{_esc(p.get('site'))} · erstellt {when}{(' von ' + _esc(p['user'])) if p.get('user') else ''} · Protokoll Nr. {p.get('id')}</div>
<h2>Vorgaben laut Netzanschlusskonzept</h2><table>
<tr><th>Maximalkapazität</th><td>{_fmt(nak.get('max_capacity_kva'))} kVA</td><th>Netzwirksame Leistung</th><td>{_fmt(nak.get('contract_kva'))} {_esc(nak.get('contract_unit'))}</td></tr>
<tr><th>NAK gültig bis</th><td colspan="3">{_esc(nak.get('valid_until') or '–')}</td></tr></table>
<p class="muted">Die Werte wurden über Modbus/SunSpec nur gelesen, nicht verändert. Toleranz: Spannung ±0,5 %, Leistung ±2 %-Punkte,
Frequenz ±0,02 Hz, Abschaltzeit: gelesener Wert höchstens Sollwert. „nicht lesbar“: das Gerät stellt diesen Wert nicht über SunSpec bereit –
dann gilt der Parameterauszug bzw. das Foto aus der Wechselrichter-Oberfläche.</p>"""]
    for d in p["devices"]:
        dev = (d.get("read") or {}).get("device") or {}
        parts.append(f"<h2>{_esc(d['name'])}</h2><table>"
                     f"<tr><th>Hersteller / Typ</th><td>{_esc(dev.get('vendor'))} {_esc(dev.get('model'))}</td>"
                     f"<th>Seriennummer</th><td>{_esc(dev.get('serial') or '–')}</td></tr>"
                     f"<tr><th>Firmware</th><td>{_esc(dev.get('version') or '–')}</td>"
                     f"<th>SunSpec-Modelle</th><td>{_esc(', '.join(str(m) for m in (d.get('read') or {}).get('models', [])) or '–')}</td></tr></table>")
        if d.get("error"):
            parts.append(f"<p class='bad'>{_esc(d['error'])}</p>")
            continue
        s = d.get("summary") or {}
        parts.append(f"<p>{s.get('ok', 0)} passen, {s.get('bad', 0)} weichen ab, {s.get('unread', 0)} nicht lesbar.</p>")
        if not d["rows"]:
            parts.append("<p class='muted'>Keine Sollwerte im NAK eingetragen.</p>")
            continue
        parts.append("<table><tr><th>Prüfpunkt</th><th>Soll (NAK)</th><th>Ist (Gerät)</th><th>Ergebnis</th></tr>")
        for r in d["rows"]:
            note = f"<div class='muted'>{_esc(r['note'])}</div>" if r.get("note") else ""
            parts.append(f"<tr><td>{_esc(r['label'])}</td><td>{_esc(r['soll'])}</td><td>{_esc(r['ist'])}{note}</td>"
                         f"<td>{mark[r['ok']]}</td></tr>")
        parts.append("</table>")
        for e in (d.get("read") or {}).get("errors") or []:
            parts.append(f"<p class='muted'>{_esc(e)}</p>")
    parts.append("<div class='sig'><div>Ort, Datum</div><div>Errichter (Unterschrift, Stempel)</div>"
                 "<div>Anlagenbetreiber</div></div></body></html>")
    return "".join(parts)
