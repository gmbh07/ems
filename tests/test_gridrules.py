"""Unterlagen des Netzbetreibers einlesen (erfundene Beispieltexte)."""
from ems import gridrules as g

RULES = """Technische Ausführungsrichtlinien für Anlagen im Verteilernetz der Musternetz GmbH. Stand 01.02.2026
7 Erzeugungsanlagen. Bei Erzeugungsanlagen bis 30,0 kVA Nennscheinleistung kann die Schaltstelle und der
Netzentkuppelschutz durch die Freischaltstelle ersetzt werden. Ab einer Nennscheinleistung der Stromerzeugungsanlage
von 3,68 kVA ist ein 3-phasiger Anschluss erforderlich. Die unsymmetrische Einspeisung der Stromerzeugungsanlage darf in
keinem Betriebspunkt 3,68 kVA überschreiten. Q(U) Netzebene 7 (Ortsnetz) Stützpunkt U / UN ULN ULL Q / S
a 92 211 368 43,6 b 96 221 384 0 c 105 241 420 0 d 108 249 432 -43,6
P(U) Stützpunkt a 106,0 245 424 100 b 110,0 254 440 0
Überspannungsschutz Ueff >> 460 266 1,15 0,1 Überspannungsschutz Ueff > oder 444 256 1,11 60,0
Unterspannungsschutz Ueff < 320 185 0,80 1,5 Unterspannungsschutz Ueff << 100 58 0,25 0,5
Überfrequenzschutz f > [50 Hz bis 55 Hz] 51,5 0,1 Unterfrequenzschutz f < [45 Hz bis 50 Hz] 47,5 0,1
Frequenzschwellwert für Beginn des LFSM-O Modus 50,20 Hz Einzustellende Statik 5,00 %
Wirkleistungsvorgabe: ausnahmslos das Relais Nr. 1 des Smart Meters. Logik für WLV 100/60/30/0
Ladeeinrichtungen mit Bemessungsleistungen ≥ 3,6 kVA beim Netzbetreiber anzumelden. Bei Leistungen ab 11 kVA bedarf es
der Zustimmung. Bemessungsscheinleistung von 22 kVA überschreiten. Unsymmetrie der Leiterströme muss auf maximal 16 A
begrenzt werden. Unterlagen: Fertigstellungsmeldung, Installationsdokument."""


def test_parse_rules():
    r = g.parse_rules(RULES)
    assert g.is_rules(RULES) and not g.is_envelope(RULES)
    assert r["operator"] == "Musternetz GmbH" and r["date"] == "2026-02-01"
    assert r["limits"]["na_protection_kva"] == 30.0 and r["limits"]["unbalance_kva"] == 3.68
    assert r["limits"]["ev_approval_kva"] == 11 and r["limits"]["ev_unbalance_a"] == 16
    assert r["curves"]["qu_ua"] == 92 and r["curves"]["qu_q"] == 0.436 and r["curves"]["pu_ub"] == 110
    assert r["curves"]["trip_ov1_u"] == 111 and r["curves"]["trip_ov1_t"] == 60
    assert r["wlv_stages"] == [100, 60, 30, 0] and r["differs"] == {}
    assert {"completion", "install_doc"} <= set(r["docs"])


PAGE = """   UW-Musterdorf
      Sommer      Übergang 1     Übergang 2     Winter
   (April - Sept)  (Mär, Okt)   (Feb, Nov)   (Jan, Dez)        a   05:00   07:00   08:00   -
                                                                b   07:00   09:00   10:00   -
                                                                c   17:00   15:00   14:00   -
   Nahbereich-ID: 4                                             d   19:00   17:00   16:00   -
                                                         Pmax,Tag    0%     33%     67%    100%
"""


def test_parse_envelope():
    assert g.is_envelope("Hüllkurve " + PAGE)
    e = g.parse_envelope(["Hüllkurvenkonzept", PAGE])
    a = e["areas"][0]
    assert a["id"] == 4 and a["name"] == "UW-Musterdorf"
    assert a["seasons"]["summer"]["a"] == "05:00" and a["seasons"]["summer"]["day_pct"] == 0
    assert a["seasons"]["trans2"]["d"] == "16:00" and a["seasons"]["winter"]["a"] is None
    assert e["months"]["trans1"] == [3, 10] and a["seasons"]["summer"]["months"] == [4, 5, 6, 7, 8, 9]
    assert g.envelope_for(e, 4)["trans1"]["day_pct"] == 33 and g.envelope_for(e, 9) is None
    assert g.nahbereich_id("Nahbereichsabfrage liefert: 7.123.1") == 7
