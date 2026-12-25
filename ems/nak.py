"""NAK-Prüfung: Netzanschlusskonzept des Netzbetreibers gegen die Einstellungen des EMS prüfen.

Geprüft wird, was das EMS selbst beeinflusst oder sehen kann (Einspeisegrenze, Ausfallverhalten, Abschaltung über
den Kontakt des Netzbetreibers, Summe der Wechselrichter-Nennleistungen). Kennlinien, Schutz und Unterlagen kann das
EMS nicht auslesen – sie werden als Checkliste geführt, die der Anwender bestätigt.
"""
from __future__ import annotations

from datetime import date

from . import envelope, gridrules

TYPE_A_NO_NA_KVA = 30.0       # Typ A bis 30,0 kVA Maximalkapazität ohne zentralen NA-Schutz
DOC_LABELS = {
    "schema": "Anlagenschema",
    "completion": "Fertigstellungsmeldung (vom Errichter unterschrieben)",
    "nak_signed": "Netzanschlusskonzept (von Errichter und Kunde unterschrieben)",
    "install_doc": "Installationsdokument für Erzeugungsanlagen Typ A",
    "inverter_params": "Parameterauszug bzw. Fotos der Wechselrichter-Einstellungen (Kennlinien)",
    "ev_techdata": "Technische Daten der Ladeeinrichtung(en)",
    "na_protection": "Unterlagen zum externen Netzentkuppelschutz (über der Grenze ohne NA-Schutz)",
}
UNBALANCE_A = 16.0            # TOR: Unsymmetrie je speisendem Leiter höchstens 16 A
SETTING_LABELS = {
    "qu_ok": "Blindleistungsregelung Q(U)",
    "pu_ok": "Wirkleistungsregelung P(U)",
    "lfsm_ok": "LFSM-O (Wirkleistungsreduktion bei Überfrequenz)",
    "protection_ok": "Schutzeinstellungen Spannung/Frequenz (Freischaltstelle im Wechselrichter)",
}


def _kw(w: float | None) -> str:
    return "–" if w is None else f"{w / 1000:.1f}".replace(".", ",") + " kW"


def _item(key, title, state, text, fix=None):
    return {"key": key, "title": title, "state": state, "text": text, **({"fix": fix} if fix else {})}


def contract_w(nak) -> float | None:
    return None if nak.contract_kva is None else nak.contract_kva * 1000.0


def check(cfg, ctrl, today: date | None = None, archived: set | None = None, rules: dict | None = None,
          concept: dict | None = None) -> dict:
    """Ergebnis der Prüfung: Liste von Punkten mit Zustand ok | warn | err | todo | info.
    rules: eingelesene Anschlussregeln des Netzbetreibers, concept: eingelesenes Hüllkurvenkonzept."""
    nak, site, pc, go = cfg.nak, cfg.site, cfg.pv_control, cfg.grid_operator
    today = today or date.today()
    lim = gridrules.limits_of(rules)
    na_kva = float(lim["na_protection_kva"])
    unbalance_a = float(lim["ev_unbalance_a"])
    items = []
    all_devices = list(getattr(ctrl, "devices", []))
    devices = [d for d in all_devices if getattr(d, "in_flow", True)]
    gens = [d for d in all_devices if d.kind in ("inverter", "hybrid")]   # Maximalkapazität: auch Monitoring-Geräte
    ctrl_pv = [d for d in devices if d.can_limit_pv]
    cw = contract_w(nak)

    # Gültigkeit
    if nak.valid_until:
        days = (date.fromisoformat(nak.valid_until) - today).days
        if days < 0:
            items.append(_item("valid", "Gültigkeit", "err", f"Das NAK ist seit {-days} Tagen abgelaufen – neu beantragen, "
                               "falls die Anlage noch nicht fertiggemeldet ist."))
        elif days <= 60:
            items.append(_item("valid", "Gültigkeit", "warn", f"Läuft in {days} Tagen ab – Fertigstellung rechtzeitig melden."))
        else:
            items.append(_item("valid", "Gültigkeit", "ok", f"gültig bis {date.fromisoformat(nak.valid_until):%d.%m.%Y}"))

    # Maximalkapazität
    rated = sum(d.rated_power or 0 for d in gens)
    unknown = [d.name for d in gens if not d.rated_power]
    if nak.max_capacity_kva is not None:
        mc = nak.max_capacity_kva * 1000
        txt = (f"Maximalkapazität laut NAK {_kw(mc).replace('kW', 'kVA')}; Summe der Nennleistungen der Wechselrichter im EMS "
               f"{_kw(rated) if rated else 'unbekannt'}")
        if unknown:
            txt += f" (ohne Nennleistung: {', '.join(unknown)})"
        state = "ok"
        if round(rated / 1000, 1) > nak.max_capacity_kva:
            state = "err"
            txt += ". Die Wechselrichter sind größer als genehmigt – die Maximalkapazität zählt die installierte Leistung, " \
                   "eine elektronische Begrenzung ändert daran nichts."
        elif not gens:
            state = "info"
            txt += ". Kein Wechselrichter im EMS eingebunden."
        over = max(nak.max_capacity_kva, round(rated / 1000, 1))
        if over > na_kva:
            txt += (f" Über {na_kva:.1f} kVA ist ein zentraler NA-Schutz erforderlich (Unterlagen zum externen "
                    "Netzentkuppelschutz) – eine statische Begrenzung ändert daran nichts.").replace(".", ",", 1)
            state = "warn" if state == "ok" else state
        elif rated and round(rated / 1000, 1) == na_kva:
            txt += f" Genau an der Grenze von {na_kva:.1f} kVA ohne NA-Schutz – keine Toleranz nach oben.".replace(".", ",", 1)
        items.append(_item("capacity", "Maximalkapazität", state, txt))

    # Maximalkapazität ≤ netzwirksame Leistung: keine Begrenzung nötig
    no_limit = (cw is not None and nak.max_capacity_kva is not None and nak.max_capacity_kva <= nak.contract_kva
                and (not rated or rated <= cw * 1.01))
    if no_limit:
        items.append(_item("export", "Einspeisegrenze", "ok",
                           f"Maximalkapazität ({nak.max_capacity_kva:g} kVA) ist nicht größer als die netzwirksame Leistung – "
                           "keine Einspeisebegrenzung erforderlich."))
    # Einspeisegrenze im EMS
    if cw is not None and not no_limit:
        unit = nak.contract_unit
        lim = site.max_export_w
        if lim is None and cfg.envelope.enabled:
            lim = envelope.reference_w(cfg)            # Hüllkurve: 100 % = netzwirksame Leistung
        if pc.mode != "export_limit" or lim is None:
            items.append(_item("export", "Einspeisegrenze im EMS", "err",
                               f"Netzwirksame Leistung {nak.contract_kva:g} {unit}, im EMS ist keine Einspeisebegrenzung aktiv.",
                               "export"))
        elif not ctrl_pv:
            items.append(_item("export", "Einspeisegrenze im EMS", "err",
                               "Einspeisebegrenzung ist eingestellt, aber kein Wechselrichter darf vom EMS geregelt werden "
                               "(Gerät → Regelung freigeben, PV-Begrenzung)."))
        elif lim > cw + 1:
            items.append(_item("export", "Einspeisegrenze im EMS", "err",
                               f"Einspeisegrenze {_kw(lim)} liegt über der netzwirksamen Leistung {nak.contract_kva:g} {unit}.",
                               "export"))
        elif unit == "kVA" and not site.export_limit_va:
            p = cw * site.export_pf_min
            items.append(_item("export", "Einspeisegrenze im EMS", "warn",
                               f"Die Grenze {_kw(lim)} gilt als Wirkleistung, das NAK nennt {nak.contract_kva:g} kVA. Nimmt der "
                               f"Wechselrichter nach Q(U) Blindleistung auf, liegt die Scheinleistung darüber. Grenze als "
                               f"Scheinleistung regeln (oder Wirkleistung auf {_kw(p)} senken) – Auslegung mit dem "
                               f"Netzbetreiber klären.", "export"))
        else:
            q = ctrl.site.get("grid_reactive_power") if getattr(ctrl, "site", None) else None
            if site.export_limit_va:
                extra = (f" als Scheinleistung; Blindleistung am Netzzähler {q:.0f} var → Wirkleistung bis "
                         f"{_kw(ctrl.export_p_limit(lim))}" if q is not None else
                         f" als Scheinleistung; der Netzzähler liefert keine Blindleistung – es wird mit cos φ "
                         f"{site.export_pf_min:g} gerechnet (Wirkleistung bis {_kw(lim * site.export_pf_min)})")
            else:
                extra = " (Wirkleistung)"
            items.append(_item("export", "Einspeisegrenze im EMS", "ok",
                               f"Einspeisebegrenzung auf {_kw(lim)}{extra}; geregelt: {', '.join(d.name for d in ctrl_pv)}."))

        # Ausfallsicherheit
        rv = []
        for d in ctrl_pv:
            r = d.driver.limit_revert_s()
            rv.append((d.name, r))
        holds = [n for n, r in rv if r == 0]
        reverts = [f"{n} nach {r} s" for n, r in rv if r]
        unknown_rv = [n for n, r in rv if r is None]
        parts = []
        if reverts:
            parts.append("hebt die Grenze ohne EMS selbst auf: " + ", ".join(reverts)
                         + " (Geräteeinstellung „Rückfallzeit der Vorgaben“ = 0 setzen, wenn der Wechselrichter das unterstützt)")
        if unknown_rv:
            parts.append("Verhalten ohne EMS unbekannt: " + ", ".join(unknown_rv))
        if holds:
            parts.append("hält die letzte Grenze: " + ", ".join(holds))
        if pc.stop_action != "failsafe":
            parts.append("beim Beenden des EMS werden die Wechselrichter freigegeben (Einstellung „Beim Beenden des EMS“)")
        if nak.inverter_limit:
            items.append(_item("failsafe", "Ausfall des EMS", "ok",
                               "Die Einspeisebegrenzung ist zusätzlich im Wechselrichter eingestellt – sie gilt auch, wenn das "
                               "EMS ausfällt. " + ("Hinweise: " + "; ".join(parts) + "." if parts else "")))
        else:
            bad = bool(reverts or unknown_rv or pc.stop_action != "failsafe" or not ctrl_pv)
            items.append(_item("failsafe", "Ausfall des EMS", "warn" if bad else "ok",
                               ("Die Begrenzung hängt am EMS. " if bad else
                                "Wechselrichter halten die Grenze ohne EMS, beim Beenden wird die sichere Grenze gesetzt. ")
                               + ("; ".join(parts) + ". " if parts else "")
                               + "Empfohlen: die Einspeisebegrenzung zusätzlich im Wechselrichter mit dessen Zähler einstellen "
                                 "(dynamische Leistungsreduzierung) und unten bestätigen.", "failsafe" if bad else None))

        # Netzzähler
        fs = pc.failsafe_limit_w if pc.failsafe_limit_w is not None else (
            ctrl.export_p_limit(lim, measured=False) if hasattr(ctrl, "export_p_limit") else lim)
        if pc.mode == "export_limit" and fs is not None:
            bc = cfg.battery_control
            wait = f" nach {pc.meter_loss_wait_s:.0f} s" if pc.meter_loss_wait_s else ""
            hold = pc.meter_loss_action == "hold"
            txt = (f"Fällt der Netzzähler aus, werden die Wechselrichter{wait} auf {_kw(fs)} Erzeugung begrenzt."
                   + ("" if fs <= cw + 1 else " Das liegt über der netzwirksamen Leistung."))
            if hold:
                txt = ("Fällt der Netzzähler aus, bleibt die letzte PV-Grenze bestehen. Sinkt der Verbrauch, kann die "
                       "Einspeisung die netzwirksame Leistung überschreiten – „Sichere Grenze setzen“ wählen.")
            elif pc.meter_loss_wait_s > 0:
                txt += " In der Wartezeit kann die Einspeisung die Grenze überschreiten."
            risky = bc.mode == "self_consumption" and (bc.meter_loss_action == "hold" or bc.meter_loss_power_w < 0)
            if risky:
                txt += " Der Speicher darf bei Zählerausfall entladen – auch das kann ins Netz gehen."
            items.append(_item("meter", "Ausfall des Netzzählers", "err" if not hold and fs > cw + 1 else
                               "warn" if hold or pc.meter_loss_wait_s > 0 or risky else "ok", txt))

    # Abschaltung durch den Netzbetreiber
    zero = [i for i, st in enumerate(go.stages) if st.power_pct == 0 or st.power_w == 0]
    if not nak.relay_required and not (go.enabled and zero):
        items.append(_item("gridop", "Abschaltung durch den Netzbetreiber", "info",
                           "Laut NAK keine Abschaltung über einen Kontakt verlangt."))
    elif not go.enabled or not zero:
        items.append(_item("gridop", "Abschaltung durch den Netzbetreiber", "err",
                           "Kein Eingang für den Kontakt des Netzbetreibers eingerichtet. Der Kontakt (z. B. Relais 1 des "
                           "Smart Meters, geschlossen = 0 %) muss die Einspeisung auf 0 senken.", "gridop"))
    else:
        st = go.stages[zero[0]]
        notes = []
        if go.target == "feed_in":
            notes.append("Einspeisung am Netzanschluss auf 0 (netzneutraler Betrieb, Eigenverbrauch bleibt)")
        else:
            notes.append("Erzeugung der Wechselrichter auf 0")
        if any(i.invert for i in go.inputs):
            notes.append("Eingang als Öffner eingestellt – der Netzbetreiber gibt in der Regel einen Schließer vor")
        state = "ok"
        if go.fallback == "release":
            state = "warn"
            notes.append("ist der Eingang nicht lesbar, wird freigegeben – sicherer: „letzte Stufe halten“ oder Ersatzstufe 0 %")
        if not ctrl_pv:
            state = "err"
            notes.append("kein Wechselrichter darf vom EMS geregelt werden")
        items.append(_item("gridop", "Abschaltung durch den Netzbetreiber", state,
                           f"Stufe „{st.label}“: " + "; ".join(notes) + ". Mit „Inbetriebnahme“ unter Regelung → Netzbetreiber "
                           "testen und zusätzlich den echten Kontakt schalten lassen."))

    # Hüllkurve
    if cfg.envelope.enabled:
        ev = envelope.evaluate(cfg)
        batts = [d for d in devices if d.kind in ("battery", "hybrid")]
        meter = any(d.cfg.grid_meter for d in devices)
        probs = []
        if pc.mode != "export_limit":
            probs.append("PV-Begrenzung ist nicht auf „Einspeisebegrenzung“ gestellt")
        if not meter:
            probs.append("kein Netzzähler (dynamische Regelung am Netzanschlusspunkt)")
        if not envelope.reference_w(cfg):
            probs.append("keine Bezugsgröße für 100 % – in den Übergangszeiten wird deshalb nichts eingespeist")
        if not batts:
            probs.append("kein Batteriespeicher (Voraussetzung laut Hüllkurvenkonzept)")
        ref = gridrules.envelope_for(concept, cfg.operator.area_id)
        if concept and cfg.operator.area_id is None:
            probs.append("Nahbereichs-ID fehlt (Regelung → Netzanschluss → Netzbetreiber) – Hüllkurve nicht geprüft")
        elif ref:
            diff = [k for k, r in ref.items() if (lambda c: c is None or c.day_pct != r["day_pct"] or
                    (r["day_pct"] < 100 and (c.a, c.b, c.c, c.d) != (r["a"], r["b"], r["c"], r["d"])) or
                    sorted(c.months) != sorted(r.get("months") or c.months))(cfg.envelope.seasons.get(k))]
            if diff:
                probs.append("weicht vom Hüllkurvenkonzept des Netzbetreibers ab (" + ", ".join(
                    envelope.SEASON_LABELS.get(k, k) for k in diff) + ") – „Hüllkurve übernehmen“")
        now = f"Jetzt: {ev['label']}, {ev['pct']:g} %" + (f" = {_kw(ev['limit_w'])}" if ev["limit_w"] is not None else "")
        items.append(_item("envelope", "Hüllkurve", "warn" if probs else "ok",
                           (now + ". " + "; ".join(probs) + ".") if probs else
                           now + (". Jahreszeit wird nach dem Monat umgeschaltet." if cfg.envelope.season == "auto"
                                  else ". Jahreszeit fest eingestellt – bei Wechsel von Hand umstellen."), "envelope"))

    # Ladeeinrichtung
    wbs = [d for d in devices if d.kind == "wallbox"]
    if nak.ev_max_kw is not None:
        def wb_max(d):
            lp = d.cfg.loadpoint
            cand = [lp.max_current * lp.phases * lp.voltage]
            if d.cfg.max_power_w:
                cand.append(d.cfg.max_power_w)
            return min(cand)
        tot = sum(wb_max(d) for d in wbs)
        mx = nak.ev_max_kw * 1000
        if not wbs:
            items.append(_item("ev_power", "Ladeleistung", "info", "Keine Wallbox im EMS eingebunden."))
        else:
            items.append(_item("ev_power", "Ladeleistung", "ok" if tot <= mx + 1 else "err",
                               f"Genehmigt {_kw(mx)}; Wallboxen laut Einstellung (Strom × Phasen × Spannung) zusammen "
                               f"{_kw(tot)}" + ("." if tot <= mx + 1 else
                                                 " – Höchststrom oder „Max. Leistung“ im Gerät reduzieren oder ein Lastmanagement einrichten.")))
        one = [d for d in wbs if d.cfg.loadpoint.phases == 1 or d.cfg.loadpoint.phase_switching]
        bad = [f"{d.name} ({d.cfg.loadpoint.max_current:g} A)" for d in one if d.cfg.loadpoint.max_current > unbalance_a]
        if one:
            items.append(_item("ev_unbalance", "Schieflast beim einphasigen Laden", "warn" if bad else "ok",
                               (f"Einphasig mehr als {unbalance_a:g} A: " + ", ".join(bad) + " – Höchststrom auf 16 A begrenzen.")
                               if bad else f"Einphasiges Laden höchstens {unbalance_a:g} A je Leiter."))
        items.append(_item("ev_discharge", "Entladen ins Netz", "info",
                           "Das EMS steuert Wallboxen nur zum Laden. Entladen (Energielieferung) braucht beim Netzbetreiber "
                           "eine eigene Anfrage und gilt als Stromerzeugungsanlage."))
    # Anmeldung und Zustimmung der Ladeeinrichtungen laut Anschlussregeln
    if wbs:
        def wb_kva(d):
            lp = d.cfg.loadpoint
            w = lp.max_current * lp.phases * lp.voltage
            return min(w, d.cfg.max_power_w) / 1000 if d.cfg.max_power_w else w / 1000
        notes, state = [], "ok"
        for d in wbs:
            k = wb_kva(d)
            if k > lim["ev_interface_kva"]:
                notes.append(f"{d.name} ({k:.1f} kVA): über {lim['ev_interface_kva']:g} kVA – Zustimmung und Schnittstelle "
                             "für eine Leistungsvorgabe des Netzbetreibers nötig (Formular Ladestation ab 22 kW)")
                state = "warn"
            elif k >= lim["ev_approval_kva"]:
                notes.append(f"{d.name} ({k:.1f} kVA): ab {lim['ev_approval_kva']:g} kVA vorherige Zustimmung des "
                             "Netzbetreibers nötig")
                state = "warn" if nak.ev_max_kw is None else state
            elif k >= lim["ev_register_kva"]:
                notes.append(f"{d.name} ({k:.1f} kVA): ab {lim['ev_register_kva']:g} kVA anmelden (Formular "
                             "Ladeeinrichtung bis 11 kW), dreiphasig anschließen")
            if d.cfg.loadpoint.phases == 1 and k >= lim["ev_register_kva"]:
                notes.append(f"{d.name}: einphasig mit {k:.1f} kVA – ab {lim['ev_register_kva']:g} kVA ist ein "
                             "dreiphasiger Anschluss vorgeschrieben")
                state = "err"
        if notes:
            done = "ev_techdata" in (archived or set()) or nak.docs.get("ev_techdata") or nak.ev_max_kw is not None
            items.append(_item("ev_rules", "Anmeldung der Ladeeinrichtung", state if not done or state == "err" else "ok",
                               "; ".join(notes) + (". Anmeldung bzw. NAK der Ladeeinrichtung liegt vor." if done else ".")))
    if nak.ev_contact_required:
        st_ev = [st for st in go.stages if st.block_loads or st.ev_max_w is not None] if go.enabled else []
        if not st_ev:
            items.append(_item("ev_contact", "Ansteuerung der Wallbox durch den Netzbetreiber", "err",
                               "Keine Stufe unter Regelung → Netzbetreiber, die Wallboxen sperrt oder die Ladeleistung "
                               "reduziert (Feld „Laden max. W“ bzw. „Verbraucher sperren“).", "gridop"))
        else:
            st = st_ev[0]
            how = "sperrt die Wallboxen" if st.block_loads else f"reduziert die Ladeleistung auf {_kw(st.ev_max_w)}"
            items.append(_item("ev_contact", "Ansteuerung der Wallbox durch den Netzbetreiber", "ok" if wbs else "info",
                               f"Stufe „{st.label}“ {how}." + ("" if wbs else " Keine Wallbox eingebunden.")))

    # Einstellungen im Wechselrichter
    missing = [lbl for k, lbl in SETTING_LABELS.items() if not getattr(nak, k)]
    items.append(_item("inverter", "Kennlinien und Schutz im Wechselrichter", "todo" if missing else "ok",
                       ("Noch nicht bestätigt: " + ", ".join(missing) + ". Diese Werte stellt der Errichter im Wechselrichter "
                        "ein (Ländereinstellung Österreich / TOR Erzeuger und die Werte laut NAK) – das EMS regelt sie nicht.")
                       if missing else "Alle Kennlinien und Schutzeinstellungen als eingestellt bestätigt."))

    # Unterlagen
    archived = archived or set()
    open_docs = [lbl for k, lbl in DOC_LABELS.items()
                 if not nak.docs.get(k) and k not in archived and (k != "ev_techdata" or nak.ev_max_kw is not None)
                 and (k != "na_protection" or max(nak.max_capacity_kva or 0, round(rated / 1000, 1)) > na_kva)]
    items.append(_item("docs", "Unterlagen für die Betriebserlaubnis", "todo" if open_docs else "ok",
                       ("Offen: " + ", ".join(open_docs) + ".") if open_docs else "Alle Unterlagen erledigt."))
    tests = [k for k in ("test_report", "test_protection") if k in archived]
    items.append(_item("tests", "Prüfprotokolle des Errichters", "ok" if tests else "info",
                       "Im Archiv: " + ", ".join({"test_report": "Prüfprotokoll des Errichters",
                                                 "test_protection": "Prüfbericht Netzentkupplungsschutz / Freischaltstelle"}[k]
                                                for k in tests) + "." if tests else
                       "Noch kein Prüfprotokoll abgelegt – Erstprüfung, Prüfbericht Netzentkupplungsschutz bzw. "
                       "Freischaltstelle unten unter „Unterlagen“ ablegen, damit sie später schnell zu finden sind."))

    order = {"err": 0, "warn": 1, "todo": 2, "info": 3, "ok": 4}
    worst = min((i["state"] for i in items), key=order.get, default="ok")
    return {"enabled": nak.enabled, "state": worst, "items": items, "rated_w": rated or None,
            "controllable": [d.name for d in ctrl_pv]}


def apply_export(cfg, nak) -> dict[str, dict]:
    """Einstellungen für die Einspeisegrenze laut NAK: neue Abschnitte site und pv_control."""
    cw = contract_w(nak)
    if cw is None:
        raise ValueError("Netzwirksame Leistung im NAK eintragen")
    site = {**cfg.site.model_dump(), "max_export_w": cw, "export_limit_va": nak.contract_unit == "kVA"}
    pv = {**cfg.pv_control.model_dump(), "mode": "export_limit", "stop_action": "failsafe",
          "meter_loss_action": "limit", "meter_loss_wait_s": 0.0}
    if pv.get("failsafe_limit_w") is not None and pv["failsafe_limit_w"] > cw:
        pv["failsafe_limit_w"] = None
    return {"site": site, "pv_control": pv}
