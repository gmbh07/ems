# EMS – Betriebsanleitung

Bedienung, Einstellungen, Regelbausteine und Berechnung von Kosten und Vergütungen.

Installation, Gerätelisten und Schnittstellen im Detail stehen in der [README](../README.md). Menüpfade sind so angegeben:
**Regelung → Speicher**. Alle Zahlen in den Beispielen sind erfunden.

## Inhalt

1. [Überblick](#1-überblick)
2. [Bedienung](#2-bedienung)
3. [Inbetriebnahme](#3-inbetriebnahme)
4. [Geräte](#4-geräte)
5. [Regelung und Einstellungen](#5-regelung-und-einstellungen)
6. [Logik & Regeln: alle Bausteine](#6-logik--regeln-alle-bausteine)
7. [Kosten und Vergütungen: so wird gerechnet](#7-kosten-und-vergütungen-so-wird-gerechnet)
8. [Einstellungen der Wirtschaftlichkeit](#8-einstellungen-der-wirtschaftlichkeit)
9. [Auswertung, Alarme und System](#9-auswertung-alarme-und-system)
10. [Störungen und was das EMS dann macht](#10-störungen-und-was-das-ems-dann-macht)
11. [Häufige Fragen](#11-häufige-fragen)
12. [Begriffe](#12-begriffe)

---

## 1. Überblick

Das EMS liest Wechselrichter, Speicher, Zähler, Wallboxen, Heizstäbe, Wärmepumpen und Schalter verschiedener Hersteller
und regelt sie gemeinsam. Es zeichnet alle Werte auf und rechnet daraus Kosten, Vergütungen und die Amortisation.

![Übersicht (Demo-Anlage)](bilder/anleitung-uebersicht.png)

**Was in jedem Regelzyklus passiert** (Standard alle 2 s):

1. Alle Geräte werden gelesen.
2. Daraus entstehen die Anlagenwerte: Netz, PV, Speicher, Verbrauch.
3. Die Bausteine unter *Logik & Regeln* werden gerechnet.
4. Der Überschuss wird auf Wallboxen, Heizstäbe, Wärmepumpen und Schalter verteilt, Lastgrenzen werden geprüft.
5. Die Speicherleistung wird bestimmt, danach die PV-Grenze.
6. Geschrieben wird nur, was sich geändert hat, und nur an Geräte mit freigegebener Regelung.

**Vorrang, wenn sich Vorgaben widersprechen:** Zuoberst stehen die Vorgaben des Netzbetreibers und die Abschaltung im
Inselbetrieb. Danach kommen die Lastgrenzen der Zähler und die Bezugsgrenze, dann ein Logik-Baustein für das Gerät und zuletzt die
Überschussverteilung nach Priorität.

**Vorzeichen im ganzen Programm**

| Wert | Plus (+) | Minus (−) |
|---|---|---|
| Netzleistung | Bezug aus dem Netz | Einspeisung |
| Speicherleistung | laden | entladen |
| „Einspeisung (Netzbezug negativ)“ in der Logik | Einspeisung | Bezug |

---

## 2. Bedienung

### Übersicht lesen

Ganz oben wählt jeder Benutzer sein Bild. Die Wahl wird gespeichert und gilt auf allen seinen Geräten.

| Bild | Was es zeigt |
|---|---|
| **Haus** | Gezeichnetes Haus mit allem, was die Anlage hat. Der Strom läuft in Erdkabeln: Die Lichtimpulse zeigen die Richtung, die Farbe die Quelle (gelb Sonne, grün Speicher, beerenrot Netz, dazwischen gemischt). Der Speicher ist so voll wie in Wirklichkeit, der Himmel folgt der Uhrzeit. Steht kein Auto in der Garage, ist an keiner Wallbox eines angesteckt |
| **Energiestrom** | Links die Quellen, rechts die Verbraucher. Je breiter das Band, desto mehr Leistung |
| **Stromschiene** | Schaltplan mit Kupferschiene: oben PV, Netz und Speicher, unten die Verbraucher |

![Energiestrom (Demo-Anlage)](bilder/anleitung-energiestrom.png)

- **Wer welchen Strom bekommt**, ist im Energiestrom gerechnet und nicht gemessen: zuerst die Sonne, dann der Speicher, dann das Netz.
  Versorgt werden der Reihe nach Haushalt, Geräte, Speicher und Einspeisung. Abgerechnet wird unabhängig davon.
- Die Betriebsart von Wallbox, Heizstab, Wärmepumpe und Schalter steht direkt beim Bild zum Umschalten.
- Mehrere gleiche Geräte fasst das Haus zusammen. Der Energiestrom zeigt bis zu sechs regelbare Geräte einzeln, darüber Gruppen.
- Ein Klick auf einen Bereich zeigt die Geräte dahinter und ihre Messwerte.
- **Steht das Bild still**, sind auf diesem Gerät die Animationen ausgeschaltet (unter Windows: „Animationseffekte“, oft auch bei
  Remotedesktop). Die Werte laufen trotzdem weiter. Über dem Bild steht dann der Knopf **Animation einschalten**. Er gilt nur für diesen Browser.
- Die Balken darunter zeigen, wie nah die Anlage an ihren Grenzen ist. Rot heißt: Grenze überschritten.
- Im Tagesbild steht über der Linie die Erzeugung (gelb, blass die Prognose), darunter der Verbrauch (blau), beide im selben Maßstab.
  Mit Maus oder Finger lassen sich die Werte zu jeder Uhrzeit ablesen.

**Klassische Ansicht:** Unten im Menü schaltet jeder Benutzer für sich zwischen der neuen und der klassischen Ansicht um. Dabei
ändern sich nur Aussehen und Menü, keine Einstellungen und keine Daten.

### Menü

In der neuen Ansicht liegt *Verlauf* unter **Energie**. Alarme, Ereignisse, Benutzer, API und System liegen mit ihren Unterpunkten
unter **Mehr**. In der klassischen Ansicht sind es eigene Hauptpunkte.

| Menüpunkt | Wofür |
|---|---|
| **Übersicht** | Energiefluss, Bedienung der Verbraucher, Grenzen, Tagesbild |
| **Energie** | kWh und Beträge je Tag, Woche, Monat, Jahr. Dazu *Vergleich & Analyse* und *Datenimport* |
| **Wirtschaftlichkeit** | Amortisation, Investitionen, Tarife, Vergütung, Gemeinschaften, Kostenstellen, Netzentgelte, Belege |
| **Verlauf** | Kurven beliebiger Messwerte |
| **Geräte** | Geräte anlegen und bearbeiten. Dazu *Zuordnung*, *Modbus-Scanner*, *Fahrzeuge & Ladekarten* |
| **Regelung** | PV-Begrenzung, Speicher, Netzspitze, Wallboxen, Verbraucher, Logik & Regeln, Prognose, Netzbetreiber, Netzanschluss (NAK) |
| **Alarme** | Grenzwerte und Benachrichtigungen |
| **Ereignisse** | Protokoll. Dazu das *Meldungsarchiv* |
| **Benutzer** | Benutzer und Berechtigungsmodelle |
| **API** | Schnittstellen. Dazu *Modbus-Server* und *Loxone* |
| **System** | Anlage, MQTT, Datensicherung. Dazu *Update*, *Einrichtung*, *Farben* |

Mit **Menü sortieren** (unten im Menü) ändert jeder Benutzer seine eigene Reihenfolge.

### Einstellungen ändern

Gespeicherte Einstellungen sind gesperrt, damit nichts aus Versehen geändert wird.

1. **✎ Ändern** rechts neben der Überschrift gibt nur diesen Block frei.
2. Werte ändern.
3. **Speichern** übernimmt die Werte, **Verwerfen** stellt den alten Stand wieder her. Danach ist der Block wieder gesperrt.

In Listen (Tarife, Investitionen, Gemeinschaften) hat jede Zeile ihr eigenes ✎. Betriebsarten und Handschalter lassen sich
jederzeit ohne Freigabe bedienen. Ungespeicherte Änderungen gehen beim Verlassen der Seite verloren.

### Benutzer und Berechtigungen

Unter **Benutzer** legt ein Administrator Benutzer an und weist jedem ein **Berechtigungsmodell** zu.

| Modell | Darf |
|---|---|
| **Administrator** (fest) | alles |
| **Betrachter** (fest) | Übersicht, Energie, Verlauf, Geräte und Ereignisse ansehen, nichts ändern |
| **eigene Modelle** | je Menüpunkt und Unterpunkt: *Kein Zugriff*, *Lesen* oder *Ändern* |

1. **+ Modell**, Namen vergeben (z. B. „Familie“) und für jeden Menüpunkt die Stufe wählen. **Kopieren** übernimmt ein vorhandenes Modell als Vorlage.
2. **+ Benutzer** und das Modell auswählen.

*Ändern* schließt das Bedienen ein, zum Beispiel den Lademodus auf der Übersicht. Eine Änderung am Modell gilt sofort für alle Benutzer mit diesem Modell.

Dem Administrator vorbehalten bleiben: Benutzer und Modelle verwalten, Einrichtung, API-Keys, Mailserver, Datensicherung und Analyse-Export.
Die Seiten der Wirtschaftlichkeit nutzen eine gemeinsame Berechnung. Wer eine davon lesen darf, kann über die Schnittstelle auch deren
übrige Ergebnisse abrufen.

**Ohne Passwort:** Mit dem Haken „Ohne Passwort anmelden“ genügt zum Anmelden der Benutzername, das Passwortfeld bleibt leer. Das passt etwa für ein Tablet an der Wand.
Die Anmeldeseite zeigt nicht an, welche Benutzer es gibt.
Er darf immer nur lesen, auch wenn sein Modell mehr erlaubt.

> **Achtung:** So kann sich jeder anmelden, der die Anmeldeseite erreicht und den Benutzernamen kennt oder errät. Nur verwenden, wenn das EMS nicht aus dem Internet erreichbar ist.

### Passwort vergessen

Auf der Anmeldeseite **Passwort vergessen?** wählen. Dafür muss vorher eines davon eingerichtet sein:

- **Wiederherstellungscode:** unter **Mein Konto** (unten im Menü) erzeugen und sicher aufbewahren. Er gilt einmal und braucht keine E-Mail.
- **Code per E-Mail:** unter **Mein Konto** eine E-Mail-Adresse eintragen. Zusätzlich muss unter **Alarme** der Mailserver eingerichtet sein (nur durch den Administrator). Der Code gilt 15 Minuten.

Sonst setzt ein Administrator das Passwort unter **Benutzer** neu. Ist auch das Passwort des Administrators verloren, hilft am Gerät `sudo ems-setup`.

### Sicherheit

- **Nicht ins Internet stellen.** Keine Portfreigabe im Router anlegen. Für unterwegs ein VPN verwenden.
- **Falsches Passwort:** Nach 5 Fehlversuchen steht auf der Anmeldeseite, wie lange zu warten ist (5 Sekunden bis 15 Minuten).
  Andere Geräte und bestehende Anmeldungen sind davon nicht betroffen. In den **Ereignissen** steht dann „Wiederholt falsche Anmeldung“.
- **HTTPS** unter **System → HTTPS** einschalten (siehe unten), dann geht das Passwort verschlüsselt durchs Heimnetz.
- **Eigener Internet-Name** (z. B. hinter einem Reverse-Proxy): Darunter klappt nur die Anmeldung mit Passwort. Soll auch die
  Anmeldung ohne Passwort gehen, den Namen in `/etc/ems/config.yaml` unter `api: trusted_hosts` eintragen und das EMS neu starten.
- **Wechselrichter, Speicher und Wallboxen** möglichst in ein eigenes Netz ohne Gäste legen. Modbus kennt kein Passwort.
- **Schreiben am Modbus-Server** nur freigeben, wenn es gebraucht wird.

### HTTPS einrichten

1. **System → HTTPS → ✎ Ändern**, „HTTPS einschalten“, **Speichern**. Nach ein paar Sekunden steht dort die neue Adresse.
2. **Zertifikat herunterladen** und auf jedem Handy und PC einmal installieren. Die Anleitung für iPhone, Android, Windows, Mac
   und Firefox steht direkt darunter. Ohne diesen Schritt zeigt der Browser eine Warnung, die sich überspringen lässt.
3. Die neue Adresse `https://…` öffnen und anmelden.
4. Läuft alles, dort **Oberfläche nur noch über HTTPS** einschalten. Alte Lesezeichen mit `http://` leiten dann von selbst um.

Wallboxen, Loxone, Home Assistant und andere Programme bleiben bei der bisherigen Adresse mit `http://`, dort ist nichts umzustellen.

> **Hinweis:** Am iPhone das Symbol am Home-Bildschirm nach dem Umstellen löschen und über die https-Adresse neu anlegen.

Kommt man nicht mehr auf die Oberfläche: am Gerät `sudo ems-setup` → „HTTPS ein-/ausschalten“.

### Als App am iPhone oder iPad

In Safari öffnen, **Teilen → Zum Home-Bildschirm → Hinzufügen**. In der App einmal neu anmelden.

---

## 3. Inbetriebnahme

Die Reihenfolge ist wichtig: **zuerst nur lesen, dann prüfen, dann regeln.**

1. **Geräte anlegen** (Geräte → Gerät hinzufügen). Jedes neue Gerät startet als „Nur Monitoring“ und wird nicht geregelt.
2. **Werte prüfen.** Stimmen Leistung und Vorzeichen? Falls nicht, beim Zähler „Vorzeichen umdrehen“ wählen.
3. **Netzzähler festlegen.** Einspeisebegrenzung, Eigenverbrauch und Überschussladen brauchen einen Zähler mit dem Einbauort
   „Netzanschlusspunkt“. Das kann auch der Zähler eines Hybrid-Wechselrichters sein.
4. **„In Energiefluss aufnehmen“.** Ab jetzt zählt das Gerät in Übersicht, Statistik und Regelung.
5. **Pflichtfelder ausfüllen**, zum Beispiel Lade- und Entladeleistung des Speichers.
6. **Konflikte vermeiden.** Eigene Überschussregelungen der Geräte ausschalten oder nur als Rückfallebene nutzen.
7. **„Regelung freigeben“**, ein Gerät nach dem anderen, und das Verhalten beobachten. „Regelung sperren“ nimmt es sofort zurück.
8. **Betriebsart wählen** unter Regelung → PV-Begrenzung und Regelung → Speicher.
9. **Tarife eintragen** unter Wirtschaftlichkeit (Kapitel 8).

> **Achtung:** Eine vom Netzbetreiber verlangte Einspeisebegrenzung sollte zusätzlich im Wechselrichter eingestellt sein.
> Dann gilt sie auch, wenn das EMS ausfällt. Schutzeinstellungen (NA-Schutz, Q(U), P(U)) stellt der Errichter ein, nicht das EMS.

---

## 4. Geräte

### Funktion im EMS

| Funktion | Bedeutung |
|---|---|
| **Energiefluss** | Die Werte zählen in Übersicht, Statistik, Kosten und Regelung. Das Gerät kann geregelt werden. |
| **Nur Monitoring** | Das Gerät wird gelesen und aufgezeichnet, zählt aber nirgends mit und bekommt keine Vorgaben. |

Liefert ein anderer Energiemanager schon die Summe aller Wechselrichter, bleiben die einzelnen Wechselrichter auf „Nur
Monitoring“. Sonst zählt die Erzeugung doppelt. Das EMS weist auf eine mögliche Doppelzählung hin.

**Geräte → Zuordnung** zeigt gesammelt, welcher Messwert für welche Funktion zählt, und lässt ihn ändern.

### Einstellungen je Gerätetyp

**Wechselrichter und Speicher**

| Einstellung | Standard | Wirkung |
|---|---|---|
| EMS darf die (PV-)Leistung begrenzen | ein | Erlaubnis für die PV-Begrenzung |
| EMS darf den Speicher steuern | ein | Erlaubnis für die Speicherregelung |
| Speicher nicht entladen unter | 10 % | untere Grenze |
| Speicher nicht laden über | 100 % | obere Grenze |
| Speicherkapazität | – | nötig für Prognose und Notstrom-Empfehlung |
| Max. Ladeleistung / Entladeleistung | vom Gerät | Pflicht, wenn das Gerät sie nicht meldet. Laut Datenblatt, der kleinere Wert aus Wechselrichter und Speicher |
| Notstromfähig | aus | nur ankreuzen, wenn dieser Wechselrichter das Haus bei Stromausfall versorgt |
| Notstromreserve (Ladestand) | leer | darunter entlädt das EMS nicht, solange das Netz da ist |
| Reserve automatisch der Empfehlung anpassen | aus | Reserve folgt der Empfehlung zwischen „mindestens“ (30 %) und „höchstens“ (80 %) |

**Zähler**

| Einstellung | Standard | Wirkung |
|---|---|---|
| Einbauort | Unterverteilung | Netzanschlusspunkt, Unterverteilung, Erzeugung oder Einzelverbraucher |
| Lastgrenze Leistung / Strom je Phase | leer | Lastmanagement: Verbraucher dahinter werden gedrosselt |
| Hysterese | 300 W | Abstand, bevor wieder mehr erlaubt wird |

**Blindleistung und Leistungsfaktor (cos φ)** zeigt das EMS bei jedem Zähler und Wechselrichter, der sie liefert. Bei
Solinteg, Shelly 3EM und einigen Baureihen von Fox ESS, Growatt, Deye und SolaX wird der Leistungsfaktor aus Spannung, Strom und Leistung berechnet, eine Blindleistung gibt es dort
nicht. Misst der Netzzähler Blindleistung, verwendet die Einspeisegrenze in kVA diesen Wert.

**Wallbox**

| Einstellung | Standard | Wirkung |
|---|---|---|
| Lademodus | PV | siehe Tabelle unten |
| Mindest- / Höchststrom | 6 A / 16 A | Unter 6 A laden die meisten Autos nicht |
| Angeschlossene Phasen | 3 | dazu auf Wunsch automatische Umschaltung 1-/3-phasig |
| Priorität | 5 | höher bekommt zuerst Überschuss und wird zuletzt gedrosselt |
| Zusätzlicher Überschuss zum Starten | 0 W | Start erst bei Mindestleistung plus diesem Wert |
| Erlaubter Netzbezug vor Stopp | 0 W | so viel Bezug wird geduldet |
| Startverzögerung / Stoppverzögerung | 60 s / 180 s | überbrückt kurze Wolken |

| Lademodus | Verhalten |
|---|---|
| **Aus** | lädt nicht |
| **PV** | lädt nur mit Überschuss |
| **Min+PV** | lädt immer mit Mindeststrom, bei Überschuss mehr |
| **Sofort** | lädt mit Höchststrom |

*Rechenhilfe:* Dreiphasig mit 6 A sind 6 × 230 V × 3 = 4.140 W, einphasig 1.380 W.

**Heizstab**

| Einstellung | Standard | Wirkung |
|---|---|---|
| Betriebsart | PV | Aus, PV (nur Überschuss) oder Ein |
| Maximale Leistung / Mindestleistung | 3.000 W / 0 W | Regelbereich |
| Regel-Offset (Mindesteinspeisung) | 0 W | so viel Überschuss geht weiter ins Netz |
| Totband | 20 W | neue Vorgabe erst ab dieser Änderung |
| Regelschritt | 1 W | Vorgabe wird auf diese Schritte gerundet |
| Regelgeschwindigkeit | 1,0 | 0,05 bis 1, kleiner regelt ruhiger |
| Abschalten ab Temperatur | leer | braucht einen Temperaturwert vom Gerät |
| Priorität | 3 | |

**Wärmepumpe (SG-Ready)**

| Einstellung | Standard | Wirkung |
|---|---|---|
| Betriebsart | PV | PV, Normalbetrieb (2), immer Anlaufbefehl (4), Sperre (1) |
| Einschaltempfehlung ab Überschuss | 1.500 W | Zustand 3 |
| Anlaufbefehl ab Überschuss | 3.000 W | Zustand 4 |
| Anlaufbefehl erst ab Speicher-SOC | 0 % | |
| Typische Leistungsaufnahme | 1.500 W | Annahme, solange die Wärmepumpe keine Leistung meldet |
| Mindestdauer je Zustand | 600 s | schützt den Verdichter |
| Priorität | 2 | |

**Schalter / Relais**

| Einstellung | Standard | Wirkung |
|---|---|---|
| Betriebsart | Manuell | Manuell, PV, Schwellwert, Immer ein, Aus |
| Messwert, Einschalten ab, Ausschalten unter | Speicher-SOC, 90, 80 | nur bei „Schwellwert“. Auch Überschuss, Einspeisung, Netzbezug oder PV-Leistung |
| Leistung im eingeschalteten Zustand | 1.000 W | Annahme für die Verteilung |
| Mindest-Einschaltzeit / Ausschaltzeit | 300 s / 300 s | |
| Darf bei Überlast abgeschaltet werden | ja | für das Lastmanagement |
| Priorität | 1 | |

### Fahrzeuge & Ladekarten

Unter **Geräte → Fahrzeuge & Ladekarten** bekommt jedes Fahrzeug ein Profil: Lademodus, Priorität, Ströme, Phasen,
**Mindest-SOC** (bis dahin sofort laden) und **Ziel-SOC** (dann Stopp). Leere Felder übernehmen die Einstellung der Wallbox.
Das Profil gilt, solange das Fahrzeug erkannt ist: über Ladekarte, Autocharge, Plug & Charge oder Zuweisung von Hand.
Den Ladestand kennt das EMS nur, wenn Wallbox und Fahrzeug ihn melden.

Jede Ladung steht mit Dauer, Energie, PV-Anteil und Kosten in der Liste und lässt sich als CSV ausgeben. Die Berechnung der
Kosten steht in [Kapitel 7.6](#76-ladevorgänge).

---

## 5. Regelung und Einstellungen

### 5.1 Wie der Überschuss verteilt wird

```
Überschuss = Einspeisung (Netzbezug zählt negativ)
           + aktuelle Leistung der geregelten Verbraucher
           + Ladeleistung des Speichers         (erst ab Phase 2)
           + abgeregelte PV-Leistung            (geschätzt, nur bei Einspeisebegrenzung)
           − Regelpunkt                         (Standard 20 W)
           − Regel-Offset                       (erst ab Phase 2)
```

| Phase | Wann | Was passiert |
|---|---|---|
| **1: Speicher zuerst** | Ladestand unter „Speicher zuerst laden bis SOC“ | Der Speicher nimmt allen Überschuss. Verbraucher bekommen nur, was er nicht mehr aufnehmen kann. |
| **2: Verbraucher** | Ladestand erreicht | Verteilung nach Priorität, der Speicher lädt mit dem Rest. |

Zurück in Phase 1 geht es erst, wenn der Ladestand um die Hysterese (2 %) unter den Wert fällt.

Die Kachel **PV-Überschuss** zeigt die PV-Leistung über dem übrigen Verbrauch. Darunter steht, ob sie zuerst in den Speicher geht und
wie viel davon für Verbraucher frei ist.

**Reihenfolge nach Standard-Priorität:** Wallbox (5), Heizstab (3), Wärmepumpe (2), Schalter (1). Pflichtanteile (Sofort,
Min+PV, Ein) kommen immer zuerst. Wallboxen mit gleicher Priorität teilen sich den Überschuss gleichmäßig.

*Beispiel:* 6.000 W Überschuss, Wallbox im PV-Modus mit 3 Phasen, Heizstab bis 3.000 W. Die Wallbox bekommt 8 A
(5.520 W), der Heizstab die übrigen 480 W.

### 5.2 Anlage (Regelung → Übersicht)

| Einstellung | Standard | Wirkung |
|---|---|---|
| Einspeisegrenze | leer | leer = keine Grenze, 0 = Nulleinspeisung |
| Einspeisegrenze als Scheinleistung (VA) | aus | wenn das Netzanschlusskonzept kVA nennt: Wirkleistung = √(Grenze² − Blindleistung²) |
| cos φ ohne gemessene Blindleistung | 0,9 | sichere Annahme |
| Bezugsgrenze (Peak Shaving) | leer | darüber entlädt der Speicher, dann werden Verbraucher gedrosselt |
| Bezugsgrenze als 15-Minuten-Mittelwert | ein | kurze Spitzen sind erlaubt |
| Grenze auf bisherige Monatsspitze anheben | ein | unter der schon erreichten Spitze spart Drosseln nichts mehr |
| Regelpunkt (Einspeisung) | 20 W | kleine Einspeisung, damit kein Netzbezug entsteht |
| Speicher zuerst laden bis SOC | 0 % | Ende von Phase 1 |
| Hysterese Speicher-Vorrang | 2 % | |
| Speicher darf Wallbox stützen ab SOC | 100 % | darunter entlädt der Speicher nicht ins Auto |
| Regel-Offset (Mindesteinspeisung) | 0 W | so viel geht ab Phase 2 weiter ins Netz |
| Regelintervall | 2 s | |
| Bei Stromausfall Wallboxen und Heizstäbe abschalten | ein | gilt im Inselbetrieb |

### 5.3 PV-Begrenzung

| Betriebsart | Wirkung |
|---|---|
| **Aus** | keine Begrenzung, die Wechselrichter regeln selbst |
| **Einspeisebegrenzung** | hält die Einspeisegrenze am Netzanschluss ein, Eigenverbrauch bleibt möglich |
| **Feste Grenze** | Gesamtgrenze für alle steuerbaren Wechselrichter |
| **Externe Vorgabe** | Wert kommt über REST, MQTT oder Modbus |

Die Übersicht zeigt „PV begrenzt auf …“ nur, wenn die Grenze die PV gerade wirklich bremst. Bei der Einspeisebegrenzung rechnet das
EMS laufend aus, wie viel die PV höchstens erzeugen dürfte. Diese Obergrenze steht unter **Regelung** in der Kachel „PV-Begrenzung“,
dort mit „bremst nicht“, solange die PV darunter bleibt.

Bei mehreren Wechselrichtern richtet sich die Aufteilung nach der Nennleistung. Liefert einer weniger als seinen Anteil (Schatten, andere
Dachrichtung), bekommen die anderen den Rest. Die Einspeisegrenze wird so auch bei ungleicher Sonne ausgenutzt. Kommt plötzlich mehr
Sonne oder schaltet ein großer Verbraucher ab, kann die Einspeisung für einige Sekunden darüber liegen, bis die Wechselrichter
nachgeregelt haben. Feste Grenzen überschreitet die Summe der Vorgaben nie.

Es braucht beides: die Freigabe beim Gerät **und** eine Betriebsart. Ist ein Speicher freigegeben, die Betriebsart aber „Aus“, warnen
die Übersicht und diese Seite. Soll sich der Speicher selbst regeln, beim Gerät den Haken „EMS darf den Speicher steuern“ entfernen.

| Einstellung | Standard | Wirkung |
|---|---|---|
| Bei Ausfall des Netzzählers | sichere Grenze setzen | oder letzten Wert halten |
| Wartezeit davor | 0 s | bei Vorgabe durch das Netzanschlusskonzept auf 0 lassen |
| Sichere Grenze | leer | leer = Einspeisegrenze |
| Beim Beenden des EMS | freigeben | oder sichere Grenze setzen |
| Reglerverstärkung | 0,7 | kleiner = ruhiger |
| Max. Anstieg je Zyklus für Speicher | 300 W | |
| Totband | 50 W | |
| Vorgabe auffrischen alle | 30 s | |

### 5.4 Speicher

| Betriebsart | Wirkung |
|---|---|
| **Aus** | der Speicher regelt selbst |
| **Eigenverbrauch optimieren** | alle Speicher regeln gemeinsam auf den Netzregelpunkt |
| **Feste Leistung** | Plus = laden, Minus = entladen |
| **Externe Vorgabe** | Wert kommt über REST, MQTT oder Modbus |

| Einstellung | Standard | Wirkung |
|---|---|---|
| Netzregelpunkt | −20 W | negativ = kleine Einspeisung |
| Bei Ausfall des Netzzählers | Ersatzwert 0 W | oder letzten Wert halten, dazu eine Wartezeit |
| Ladezustände mehrerer Speicher angleichen | ein | |
| Fast leeren Speicher zuerst laden bis | 5 % über seiner Entladegrenze | bei mehreren Speichern: bekommt den Überschuss vor allen anderen, nur eine unterschrittene Notstromreserve geht vor. Beginnt wieder, wenn er unter die halbe Höhe fällt. 0 = aus |
| Notstromspeicher zuerst laden mit | 70 % | Anteil seiner Ladeleistung, sobald die Reserve erreicht ist; darunter volle Leistung. Der Rest geht in die anderen Speicher |
| … bis zum Ladestand | 90 % | danach verteilt das EMS dynamisch auf alle Speicher |
| Anteil Notstromspeicher beim Entladen | 20 % | 80 % kommen aus den anderen Speichern. 0 = die anderen zuerst ganz entladen |
| Reglerverstärkung | 0,7 | Reaktion auf eine neue Abweichung: 1 = sofort ganz ausgleichen, kleiner = ruhiger |
| Totband / Auffrischen | 50 W / 30 s | |
| Netzdienliches Laden: nicht laden vor | leer | Uhrzeit, z. B. 11:00. Davor geht der Überschuss an Verbraucher und ins Netz |
| … nur verzögern ab SOC | 20 % | darunter wird sofort geladen |
| … Einspeisung über | Einspeisegrenze | nur was darüber liegt, geht vorher in den Speicher |
| Dynamischer Stromtarif | keiner | Börsenpreis (aWATTar) oder feste Niedertarifzeiten |
| Aus dem Netz laden in den günstigsten | 0 h | Anzahl der billigsten Stunden der nächsten 24 h |
| … oder wenn Preis höchstens | leer | in ct/kWh |
| Netzladen bis SOC / Ladeleistung | 50 % / 3.000 W | |

**Regelung bei trägen Speichern:** Ein Speicher setzt eine Vorgabe erst nach einigen Sekunden um, und die Messwerte von Zähler und
Wechselrichter sind verschieden alt. Das EMS merkt sich, was schon vorgegeben, aber noch nicht ausgeführt ist, und gibt dieselbe
Änderung nicht noch einmal vor. Ein großer Sprung (Wolke, Herd) wird sofort mit der vollen Reglerverstärkung ausgeglichen, der Rest
gedämpft. Zieht eine Wolke auf, rechnet das EMS den Verlauf der PV-Leistung einige Sekunden voraus. Das Ausregeln dauert meist 5 bis
15 s; so lange fließt kurz Strom aus dem oder ins Netz, bei schnellen Wolken auch mehrere kW. Leistet ein Speicher dauerhaft etwas weniger als
vorgegeben (Verluste, Messfehler), gleicht das EMS bis zu 1.500 W aus.

**Speicher nimmt weniger als vorgegeben** (eigene Leistungsgrenze, fast voll, kalt, gesperrt): Nach 30 s rechnet das EMS mit der
wirklichen Leistung und gibt den Rest an die anderen Speicher. Reagiert ein Speicher gar nicht, steht das unter dem Bild der Übersicht, und
er bekommt alle 10 Minuten einen neuen Versuch.

**Speicher, die von selbst aus dem Netz laden:** Viele Wechselrichter laden einen fast leeren Speicher zum Schutz aus dem Netz, manche mit
voller Leistung. Das kann das EMS nicht verhindern. Lädt ein Speicher bei Netzbezug 15 s lang deutlich mehr als vorgegeben, behandelt es
ihn wie einen Verbraucher: Die anderen Speicher senken den Bezug, statt mitzuladen (bis zu ihrer Entladegrenze bzw. Notstromreserve). Es
erscheint eine Meldung, höchstens alle 6 Stunden. Damit es gar nicht dazu kommt, unter *Geräte → Bearbeiten* „Speicher nicht entladen
unter“ einige Prozent höher einstellen als die Grenze im Wechselrichter, z. B. 15 % statt 10 %.

**Notstrom-Empfehlung:** Das EMS rechnet aus, welcher Ladestand das Haus durch die nächste Nacht bringt:

- **Nacht:** Verbrauch von Sonnenuntergang bis Sonnenaufgang, aus den Messwerten der Jahreszeit plus 10 %.
- **Tag danach:** Die PV des Notstrom-Wechselrichters versorgt das Haus und lädt den Speicher wieder auf. Dafür zählt die Wetterprognose
  mit dem Sicherheitsanteil aus den Prognose-Einstellungen. Bei schönem Wetter kommt nur der Morgen dazu, bis die PV den Verbrauch
  deckt. Reicht die PV den ganzen Tag nicht (Nebel, Schnee auf den Modulen), kommt die Fehlmenge dazu.
- **Ohne Prognose** gilt ein eher trüber Tag der Jahreszeit.

Die Übersicht je Monat zeigt nur den Bedarf der Nacht, weil das Wetter dafür nicht bekannt ist. Dauert ein Stromausfall mehrere trübe
Tage, reicht die Reserve nicht: Sie ist für eine Nacht und den Tag danach gerechnet.

Mit der Automatik hebt das EMS die Reserve sofort an und senkt sie höchstens einmal am Tag ab. Die Reserve im Wechselrichter selbst
ändert es nicht.

### 5.5 Netzspitze 2027

Ab 2027 zählt für das Netzentgelt nach einer Übergangszeit die höchste Viertelstunde des Monats. Die Vorlage hält dafür eine
Reserve im Speicher. Sie wirkt in der Speicher-Betriebsart „Eigenverbrauch optimieren“.

| Einstellung | Standard | Wirkung |
|---|---|---|
| Höchster Netzbezug | 2.000 W | Mittelwert je Viertelstunde |
| Reserve ab | 15 % | darunter deckt der Speicher nur noch Spitzen über der Grenze |
| Nachladen ab | 12 % | lädt aus dem Netz bis zur Reserve, höchstens mit Grenze − Verbrauch |
| Entladegrenze | 10 % | tiefer geht der Speicher auch bei Spitzen nicht |
| Grenze auf bisherige Monatsspitze anheben | aus | |

*Beispiel:* Grenze 2.000 W, Verbrauch 900 W → Nachladen mit höchstens 1.100 W.

**Netzspitzen im Überblick** (auf derselben Seite) zeigt die gemessenen Spitzen, also den höchsten Netzbezug als Mittelwert einer
Viertelstunde:

| Ansicht | Zeigt |
|---|---|
| Jahre | höchste Spitze je Jahr und Mittel der Monatsspitzen |
| Monate | höchste Spitze je Monat mit Zeitpunkt, daneben das Vorjahr |
| Tage | höchste Spitze je Tag und die zehn höchsten Viertelstunden des Monats |

- Ein Klick auf ein Jahr oder einen Monat öffnet die genauere Ansicht. Die gestrichelte Linie ist deine Bezugsgrenze.
- Bei den zehn höchsten Viertelstunden stehen Verbrauch und Speicher dabei. Steht dort „lädt“, kam die Spitze vom Laden aus dem Netz.
- „Leistungspreis neu“ ist der Betrag, den diese Spitze nach den neuen Netzentgelten kosten würde. Dafür muss der Netzbereich unter
  *Wirtschaftlichkeit → Netzentgelte* gewählt sein.
- Ältere Spitzen kommen aus dem Smart-Meter-Export des Netzbetreibers (*Energie → Datenimport*). Aus Stunden- oder Tageswerten lässt
  sich keine Spitze ablesen, diese Zeiträume fehlen daher. Ein * kennzeichnet Monate mit Lücken.

### 5.6 Wallboxen und Verbraucher

**Regelung → Wallboxen** und **Regelung → Verbraucher** zeigen alle Geräte mit Betriebsart, Leistung und Regelzustand. Die Felder
sind dieselben wie in Kapitel 4.

**Lastmanagement:** Am Zähler eine Grenze in W oder A je Phase eintragen und beim Verbraucher unter „Hängt hinter Zähler“ den
Zähler wählen. Bei Überlast wird zuerst die niedrigste Priorität gedrosselt: Wallbox bis zum Mindeststrom, dann aus. Heizstäbe
gehen herunter, abschaltbare Schalter aus. Das gilt auch für Geräte, die die
Logik steuert (Kapitel 6.1).

### 5.7 Prognose

| Einstellung | Standard | Wirkung |
|---|---|---|
| Adresse und Dachflächen | – | kWp, Neigung, Ausrichtung (0° = Süd, −90° = Ost, 90° = West), auf Wunsch mit „gültig ab/bis“ |
| Quellen | Standardauswahl | mehrere Wettermodelle, GeoSphere Austria, Forecast.Solar. Genauere Quellen zählen mehr |
| Module je Dachfläche | typische Werte | Datenblattwerte der Module, siehe unten |
| Systemwirkungsgrad | 86 % | Verluste durch Wechselrichter, Kabel, Schmutz. Nicht der Modulwirkungsgrad |
| Wechselrichter-Leistung gesamt | leer | begrenzt die Prognose |
| An gemessener PV-Erzeugung angleichen | ein | Vergleich mit den letzten 14 Tagen |
| Grundverbrauch ohne Messdaten | 400 W | bis genug Verbrauchsdaten da sind |
| Mit diesem Anteil der Prognose planen | 80 % | unter 100 % = vorsichtig |
| Netzladen an Prognose anpassen | ein | hält Platz für Sonnenstrom frei |
| Laden an sonnigen Tagen verzögern | aus | weniger Abregelung zu Mittag, Reserve 30 % |

**Module eintragen.** Unter der Tabelle der Dachflächen lässt sich je Fläche „Module“ aufklappen. „Modul suchen“ durchsucht eine mitgelieferte
Liste mit über 21.000 Typen (Quelle: kalifornische Energiebehörde CEC) und füllt die Felder aus. Europäische Typen fehlen
teilweise, dann die Werte vom Datenblatt eintragen. Alle Felder sind freiwillig.

| Feld | Leer bedeutet | Wirkung auf die Prognose |
|---|---|---|
| Anzahl Module und Leistung je Modul | kWp von Hand | kWp = Anzahl × Leistung |
| Modulwirkungsgrad | 20 % | gering: er steckt schon in den kWp, bessere Module bleiben nur etwas kühler |
| Temperaturkoeffizient Pmax | −0,40 % je °C | an heißen Tagen am wichtigsten |
| Zelltemperatur NOCT / NMOT | 45 °C | je niedriger, desto weniger Verlust durch Wärme |
| Inbetriebnahme und Leistungsverlust je Jahr | keine Alterung | senkt die kWp jedes Jahr um diesen Anteil |

So rechnet das EMS je Stunde und Fläche:

- Zelltemperatur = Lufttemperatur + Einstrahlung ÷ 800 × (NOCT − 20)
- Leistung = kWp × Einstrahlung ÷ 1000 × Systemwirkungsgrad × (1 + Temperaturkoeffizient × (Zelltemperatur − 25))

Beispiel: 10 kWp, volle Sonne (1000 W/m²), 25 °C Luft, NOCT 45 °C. Die Zellen haben 56 °C. Mit −0,40 % je °C ergeben sich
7,5 kW, mit −0,29 % je °C 7,8 kW.

**Prognose und Messung vergleichen.** Die Karte „Prognose und Messung“ zeigt die letzten 30 Tage, eine Woche, einen Monat oder
ein Jahr. Der Verlauf je Stunde öffnet sich, wenn in „Werte je Tag“ ein Tag gewählt wird, am Computer auch per Klick ins Diagramm.

| Linie | Bedeutung |
|---|---|
| Gemessen | PV-Erzeugung aller eingebundenen Erzeuger |
| Vortagsprognose | was das EMS am Vorabend erwartet hat |
| Kurzfristprognose | letzter Stand vor Beginn der Stunde |
| Modell | Rechnung mit dem Wetter, das wirklich eingetreten ist |

Weicht nur die Vortagsprognose ab, lag es am Wetter. Weicht auch das Modell ab, stimmt die Beschreibung der Dachflächen nicht,
ein Wechselrichter fehlt im EMS oder die Anlage wurde abgeregelt. Verglichen wird ab dem Tag, an dem die Prognose eingeschaltet
wurde. Die Werte bleiben fünf Jahre gespeichert.

### 5.8 Netzbetreiber

Hier kommen Befehle des Netzbetreibers über Kontakte an, zum Beispiel vom Rundsteuerempfänger oder vom Relais im Smart Meter.
**Ist die Funktion eingeschaltet, hat sie immer Vorrang.**

| Einstellung | Standard | Wirkung |
|---|---|---|
| Eingänge | – | jeder EMS-Wert, auch ein Logik-Baustein. „Öffner“ kehrt den Kontakt um |
| Stufen | – | Muster der Eingänge. Die erste passende Stufe gilt |
| je Stufe | – | Leistung in % oder W, Bezugsgrenze, Verbraucher sperren, „Laden max. W“ |
| Wirkleistungsgrenze gilt für | Einspeisung | oder Erzeugung |
| Anlagenleistung (Bezug für %) | leer | leer = Summe der Wechselrichter |
| Eingang stabil für | 2 s | |
| Lockerung erst nach | 0 s | strengere Stufen gelten sofort |
| Wenn ein Eingang nicht lesbar ist | letzte Stufe halten | oder Ersatzstufe, oder freigeben |
| Melden, wenn Grenze überschritten länger als | 60 s | |

Vorlagen gibt es für „Rundsteuerempfänger 4 Relais“ und „Smart-Meter-Relais (geschlossen = 0 %)“. Unter „Status“ lässt sich jede
Stufe zur Prüfung für 5 Minuten erzwingen.

### 5.9 Netzanschluss (NAK) und Hüllkurve

Die Werte aus dem Netzanschlusskonzept eintragen oder als PDF einlesen. Das EMS prüft dann laufend:

- Summe der Wechselrichter gegen die Maximalkapazität. Bis 30,0 kVA ohne, ab 30,1 kVA mit zentralem NA-Schutz, ohne Toleranz.
- eingestellte Einspeisegrenze gegen die netzwirksame Leistung
- Verhalten bei Ausfall von EMS und Netzzähler
- Abschaltkontakt, Ladeeinrichtungen, Unterlagen

Die **Hüllkurve** begrenzt die Einspeisung nach Tages- und Jahreszeit: vor *a* und ab *d* volle Leistung, von *b* bis *c* die
Tagesleistung, dazwischen gleitend. Das **Prüfprotokoll** liest die Netzeinstellungen der Wechselrichter nur aus und ändert nichts.

### 5.10 Externe Vorgaben

| Einstellung | Standard | Wirkung |
|---|---|---|
| Vorgabe gilt für | 120 s | danach greift das Rückfallverhalten |
| Rückfallverhalten | feste Werte verwenden | oder letzten Wert halten, oder freigeben |

Externe Vorgaben wirken nur in der Betriebsart „Externe Vorgabe“.

---

## 6. Logik & Regeln: alle Bausteine

**Regelung → Logik & Regeln** ist für alles, was die automatische Verteilung nicht abdeckt. Eine Regel ist eine Kette:

```
Messwert  →  Baustein(e)  →  Ausgang (Gerät, Meldung oder Wert)
```

![Logik & Regeln mit einer Regel für den Heizstab](bilder/anleitung-logik.png)

### 6.1 Grundregeln

- Jeder Eingang ist ein **Messwert**, eine **feste Zahl** bzw. „immer EIN/AUS“ oder der **Ausgang eines anderen Bausteins**.
- Zahlen und Ein/Aus lassen sich mischen: 0 = aus, alles andere = ein.
- Je Gerät ist nur **ein** Ausgangsbaustein erlaubt. Das Gerät nimmt dann nicht mehr an der automatischen Verteilung teil.
- Geschrieben wird nur, wenn beim Gerät die **Regelung freigegeben** ist.
- Netzbetreibervorgaben und die Abschaltung im Inselbetrieb gehen immer vor.
- Fehlt ein Messwert, halten Schwellwert und Überschuss-Schalter ihren Zustand, und Ausgänge schreiben nichts.
- Jeder Baustein zeigt seinen aktuellen Wert und oft einen Hinweis, z. B. „Mindestlaufzeit noch 120 s“.

**Lastmanagement:** Die Lastgrenzen am Zähler und die Bezugsgrenze gelten auch für Geräte mit Logik-Ausgang. Bei Überlast drosselt oder
schaltet das EMS sie nach ihrer Priorität ab, auch wenn der Baustein „ein“ sagt. Der Grund steht beim Ausgangsbaustein. Nach dem
Abschalten gilt eine Sperrzeit: beim Schalter die Mindest-Ausschaltzeit, bei der Wallbox die Startverzögerung, bei der Wärmepumpe
die Mindestdauer je Zustand. Schalter ohne „Darf bei Überlast abgeschaltet werden“ bleiben ein.

**Neustart und Update:** Diese Zustände bleiben erhalten:

- Speicher (Setzen/Rücksetzen), Stromstoß, Schwellwert, Überschuss-Schalter, Stufenschaltung und Mindestlaufzeit
- Laufzeitzähler und Energiezähler
- Verbraucherstart: „heute erledigt“ und die Restlaufzeit
- Legionellenschutz: Tage seit dem letzten Aufheizen
- Handwert, Handschalter und Automatik/Hand

Laufende Verzögerungen, Impulse, Taktgeber, Mittelwerte und der PI-Regler beginnen neu. Bei einem Stromausfall des EMS kann bei
Zählern bis zu eine Minute fehlen. Um einen Zähler auf null zu setzen, den Baustein löschen und neu anlegen.

### 6.2 Messwerte als Eingang

| Gruppe | Beispiele |
|---|---|
| **Anlage** | PV-Überschuss (für Verbraucher verfügbar), PV-Überschuss nach automatischer Verteilung, PV-Überschuss gesamt, Einspeisung (Netzbezug negativ), Netz-, PV- und Speicherleistung, Ladestand, Verbrauch |
| **Geräte** | alle Messwerte jedes Geräts, Online-Status |
| **Zeit** | Stunde, Minute, Minute des Tages, Wochentag (0 = Montag), Tag, Monat |
| **Preise** | Strompreis Bezug jetzt, Einspeisevergütung jetzt (aus „Strompreise“) |
| **Logik-Bausteine** | Ausgänge aller anderen Bausteine |

**Welcher Überschuss?** „PV-Überschuss (für Verbraucher verfügbar)“ rechnet geregelte Verbraucher und den Speicher ein (Kapitel 5.1).
Er wird negativ, solange der Speicher Vorrang hat und noch mehr aufnehmen könnte. „PV-Überschuss gesamt“ ist die PV-Leistung über dem
übrigen Verbrauch, egal ob sie in den Speicher, zu Verbrauchern oder ins Netz geht. „Einspeisung“ ist nur das, was gerade wirklich ins Netz geht. Soll ein Gerät erst nach allen anderen kommen, „nach automatischer Verteilung“ wählen.

### 6.3 Vergleich & Logik

#### Vergleich
Ein, wenn Wert A und Wert B die Bedingung erfüllen.

| Feld | Standard | Bedeutung |
|---|---|---|
| Vergleich | größer | größer, größer gleich, kleiner, kleiner gleich, gleich, ungleich |

*Beispiel:* Strompreis < 15 ct → Gerät ein. Für schwankende Messwerte besser den nächsten Baustein nehmen.

#### Schwellwert mit Hysterese
Schaltet bei einem Wert ein und erst bei einem anderen wieder aus. Das verhindert ständiges Hin- und Herschalten.

| Feld | Standard | Bedeutung |
|---|---|---|
| Ein ab | 1000 | Einschaltpunkt |
| Aus unter | 500 | Ausschaltpunkt |

*Beispiel Speicher:* ein ab 90 %, aus unter 80 %. *Beispiel Temperatur:* „Ein ab“ 45, „Aus unter“ 55. Ist „Ein ab“ kleiner, gilt es
umgekehrt: ein bei 45 °C oder weniger, aus über 55 °C.

#### UND
Ein, wenn **alle** belegten Eingänge ein sind (bis zu 4). *Beispiel:* Überschuss vorhanden UND Zeitplan aktiv.

#### ODER
Ein, wenn **mindestens ein** Eingang ein ist (bis zu 4). *Beispiel:* Überschuss ODER günstiger Strompreis.

#### Exklusiv-ODER
Ein, wenn **genau einer** von zwei Eingängen ein ist.

#### NICHT
Kehrt den Eingang um: ein wird aus, aus wird ein.

#### Speicher (Setzen/Rücksetzen)
Bleibt nach einem Impuls auf „Setzen“ ein, bis „Rücksetzen“ kommt.

| Feld | Standard | Bedeutung |
|---|---|---|
| Vorrang bei beiden | Rücksetzen | was gilt, wenn beide Eingänge gleichzeitig ein sind |

*Beispiel:* Setzen bei 6 Uhr, Rücksetzen bei erreichter Temperatur.

#### Stromstoß (Umschalten)
Jeder neue Impuls schaltet um, wie ein Taster im Stiegenhaus.

#### Flankenimpuls
Macht aus einer Änderung einen kurzen Impuls.

| Feld | Standard | Bedeutung |
|---|---|---|
| bei | Einschalten | Einschalten, Ausschalten oder beiden |
| Impulsdauer (s) | 1 | mindestens so lang wie das Regelintervall wählen |

### 6.4 Zeit

#### Einschaltverzögerung
Schaltet erst ein, wenn der Eingang so lange **ununterbrochen** ein war.

| Feld | Standard |
|---|---|
| Verzögerung (s) | 60 |

#### Ausschaltverzögerung
Bleibt nach dem Ausschalten des Eingangs noch so lange ein. *Beispiel:* Lüfter läuft nach.

| Feld | Standard |
|---|---|
| Nachlauf (s) | 60 |

#### Mindestlaufzeit / Mindestpause
Schützt Geräte vor häufigem Schalten. Eine Änderung wird erst nach Ablauf der Zeit übernommen.

| Feld | Standard |
|---|---|
| Mindestens ein (s) | 300 |
| Mindestens aus (s) | 300 |

#### Taktgeber
Schaltet bei Freigabe abwechselnd ein und aus.

| Feld | Standard |
|---|---|
| Ein (s) | 60 |
| Aus (s) | 60 |

*Beispiel Zirkulationspumpe:* 300 s ein, 1.500 s aus.

#### Wochen-Zeitplan
Ein zu den eingetragenen Zeiten, auch über Mitternacht. Der zweite Ausgang „Wert“ liefert eine Zahl, z. B. eine Leistung.

| Feld | Standard | Bedeutung |
|---|---|---|
| Zeiten | Mo–Fr 06:00–22:00, Wert 1 | bis zu 20 Zeilen mit Tagen, von, bis und Wert. Bei Überschneidung gilt die oberste |
| Wert außerhalb | 0 | |

#### Laufzeitzähler
Zählt die Stunden, in denen der Eingang ein war: heute und gesamt.

### 6.5 Rechnen

#### Formel
Rechnet mit den Eingängen `a`, `b`, `c`, `d`.

| Schreibweise | Bedeutung |
|---|---|
| `a - b`, `a * 2`, `a / 1000` | Grundrechenarten |
| `min(a, b)`, `max(a, b)`, `abs(a)`, `round(a)` | kleinster, größter Wert, Betrag, Rundung |
| `clamp(a, 0, 3000)` | auf einen Bereich begrenzen |
| `nz(a, 0)` | Ersatzwert, wenn der Messwert fehlt |
| `3 if a else 2` | Auswahl nach Bedingung |
| `a > 500 and b < 60` | Vergleiche verknüpfen |

Standard ist `a - b`. Zahlen in Formeln mit Punkt schreiben, z. B. `0.8`.

#### Minimum / Maximum / Mittelwert
Fasst bis zu 4 Eingänge zusammen. Funktion: Größter (Standard), Kleinster, Mittelwert, Summe, Median.

#### Gleitender Mittelwert
Glättet schwankende Werte, z. B. den Überschuss bei Wolken.

| Feld | Standard |
|---|---|
| Zeitraum (s) | 300 |

#### Umrechnen (linear)
Rechnet einen Bereich in einen anderen um.

| Feld | Standard |
|---|---|
| Eingang von / Eingang bis | 0 / 100 |
| Ausgang von / Ausgang bis | 0 / 10 |
| auf Bereich begrenzen | ein |

*Beispiel:* Ladestand 50–100 % auf 0–3.000 W: Bei 75 % kommen 1.500 W heraus.

#### Begrenzen / Filtern
Fängt Ausreißer ab.

| Feld | Standard | Bedeutung |
|---|---|---|
| Minimum / Maximum | leer | leer = keine Grenze |
| außerhalb | auf Grenze setzen | oder letzten gültigen Wert halten, oder als ungültig behandeln |

#### Energiezähler (W → kWh)
Zählt aus einer Leistung die Energie: heute und gesamt.

#### Handwert
Ein fester Wert, der sich direkt in der Liste ändern lässt, z. B. eine Preisgrenze.

#### Handschalter
Ein Schalter in der Liste, von Hand ein oder aus.

#### Automatik / Hand
Überbrückt eine Automatik.

| Feld | Standard | Bedeutung |
|---|---|---|
| Betrieb | Automatik | Automatik, Hand: ein, Hand: aus, Hand: Wert |
| Handwert | 0 | gilt bei „Hand: Wert“ |

### 6.6 Energie

#### Überschuss-Schalter
Der wichtigste Baustein für Steckdosen, Relais und Pumpen. Er schaltet ein, wenn genug Überschuss da ist, und rechnet im Betrieb
die eigene Leistung wieder dazu.

| Feld | Standard | Bedeutung |
|---|---|---|
| Überschuss (W) | PV-Überschuss | Eingang |
| Freigabe | immer EIN | aus = Gerät geht aus, die Mindestlaufzeit gilt weiter |
| Leistung des Verbrauchers (W) | 1000 | echte Leistung des Geräts |
| Einschalten ab (W) | leer | leer = Leistung des Verbrauchers. Höher = startet erst später |
| Einschaltverzögerung (s) | 60 | so lange muss der Überschuss anstehen |
| Ausschaltverzögerung (s) | 120 | so lange darf er fehlen |
| Mindestlaufzeit (s) | 300 | |
| Mindestpause (s) | 120 | |
| Halten bis (% der Leistung) | 80 | aus, wenn weniger verfügbar ist |

*Beispiel mit 1.000 W:* ein nach 60 s mit mindestens 1.000 W. Im Betrieb gilt „verfügbar = Überschuss + 1.000 W“. Aus, wenn das
120 s lang unter 800 W liegt, also wenn mehr als 200 W fehlen.

> „Netzleistung“ passt hier nicht als Eingang: Bei ihr ist Bezug positiv, der Baustein würde bei Netzbezug einschalten. Richtig ist
> „PV-Überschuss“ oder „Einspeisung (Netzbezug negativ)“.

#### Stufenschaltung
Wählt je nach verfügbarer Leistung die Stufe für bis zu 3 Relais.

| Feld | Standard | Bedeutung |
|---|---|---|
| Stufen (W, kommagetrennt) | 1000, 2000, 3000 | Leistung **je Relais** |
| binär kombinieren | aus | aus = Relais kommen nacheinander dazu. Ein = jede Kombination ist möglich |
| Wechsel frühestens nach (s) | 60 | |

*Beispiel Heizstab 3 × 1 kW:* „1000, 1000, 1000“ eintragen → 1, 2 oder 3 kW. *Beispiel 1 kW + 2 kW:* „1000, 2000“ mit „binär“
→ 1, 2 oder 3 kW.

> Der Standardwert bedeutet drei Relais mit 1, 2 und 3 kW. Ohne „binär“ ergibt das zusammen 1, 3 und 6 kW. Bitte an den eigenen
> Heizstab anpassen.

#### Leistungsregler (PI)
Hält einen Messwert auf dem Sollwert, z. B. die Netzleistung auf 0 W mit einem stufenlosen Heizstab.

| Feld | Standard | Bedeutung |
|---|---|---|
| Istwert / Sollwert | Netzleistung / 0 | Eingänge |
| Freigabe | immer EIN | aus = Ausgang auf Minimum |
| Verstärkung P | 0,5 | sofortige Reaktion auf die Abweichung |
| Nachstellung I (1/s) | 0,05 | gleicht eine bleibende Abweichung aus. Größer = schneller, aber unruhiger |
| Ausgang min / Ausgang max | 0 / 3000 | Bereich des Stellwerts |
| umgekehrt (Ausgang steigt, wenn der Istwert über dem Soll liegt) | aus | z. B. zum Kühlen |

*Pendelt die Leistung,* zuerst I halbieren, dann P.

#### Verbraucherstart (Programm)
Startet einmal am Tag bei Überschuss und läuft die eingestellte Zeit durch, auch wenn die Sonne weg ist.

| Feld | Standard | Bedeutung |
|---|---|---|
| Leistung (W) | 800 | so viel Überschuss braucht der Start |
| Laufzeit (min) | 120 | |
| Spätester Start | 17:00 | ab dann startet er auch ohne Überschuss |
| Überschuss mindestens (s) | 120 | |
| Tage | alle | |

Ausgänge: „läuft“ und „heute erledigt“.

#### Legionellenschutz
Fordert das Aufheizen an, wenn das Wasser zu lange nicht heiß genug war. Hat die PV es schon geschafft, zählt das mit.

| Feld | Standard | Bedeutung |
|---|---|---|
| Zieltemperatur (°C) | 60 | |
| spätestens alle (Tage) | 7 | |
| halten (min) | 30 | so lange muss die Temperatur gehalten werden |
| Start ab | 13:00 | früheste Uhrzeit |

> Beim ersten Einschalten zählen die Tage ab diesem Zeitpunkt. Der Baustein ersetzt nicht den Legionellenschutz der Heizungsanlage.

### 6.7 Ausgänge

#### Gerät schalten

| Gerät | Ein | Aus |
|---|---|---|
| Schalter / Relais | ein | aus |
| Heizstab | volle Leistung bzw. alle Stufen | 0 W |
| Wallbox | lädt mit Mindeststrom | lädt nicht |
| Wärmepumpe | SG-Ready 3 | SG-Ready 2 |

#### Leistung vorgeben
Für Heizstab und Wallbox, in Watt. Beim Heizstab höchstens die maximale Leistung. Bei der Wallbox rechnet das EMS in Ampere um und
rundet ab. Unter dem Mindeststrom lädt sie nicht.

#### Wärmepumpe SG-Ready
Zustand 1 = Sperre, 2 = Normal, 3 = Einschaltempfehlung, 4 = Anlaufbefehl.

#### Meldung
Trägt beim Einschalten ein Ereignis ein. „Alarm“ und „Störung“ gehen auch als Benachrichtigung hinaus, „Information“ steht nur im
Protokoll.

| Feld | Standard |
|---|---|
| Text | Logik ausgelöst |
| Art | Information |

#### Wert bereitstellen
Stellt einen Wert für Modbus-Server, Anzeigen und Alarme bereit. Feld: Einheit.

### 6.8 Vorlagen

| Vorlage | Was sie anlegt |
|---|---|
| Shelly / Relais bei PV-Überschuss | Überschuss-Schalter → Gerät schalten |
| Heizstab stufenlos: Überschuss statt Einspeisung | Leistungsregler → Leistung vorgeben, auf Wunsch mit Temperaturgrenze (60/65 °C) |
| Heizstab mit Relais-Stufen | Stufenschaltung (3 × 1.000 W) → bis zu 3 Geräte schalten |
| Wärmepumpe SG-Ready bei Überschuss | Überschuss-Schalter → Formel → SG-Ready |
| Gerät nach Zeitplan | Wochen-Zeitplan → Gerät schalten |
| Gerät einmal täglich laufen lassen (Pool-Pumpe) | Verbraucherstart → Gerät schalten |
| Legionellenschutz Warmwasser | Legionellenschutz → Gerät schalten |
| Gerät bei günstigem Strompreis | Handwert (15 ct) → Vergleich → Gerät schalten |
| Meldung bei hohem Netzbezug | Schwellwert 5 kW → Verzögerung 5 min → Meldung |

### 6.9 Beispiele zum Nachbauen

**Pumpe nur bei Sonne und nur tagsüber**

```
Überschuss-Schalter (400 W) ─┐
                             ├─ UND ─→ Gerät schalten: Pumpe
Wochen-Zeitplan 08–18 Uhr ───┘
```

**Boiler: Sonne oder günstiger Strom, aber höchstens 60 °C**

```
Überschuss-Schalter (2000 W) ─┐
                              ├─ ODER ─┐
Vergleich: Preis < 15 ct ─────┘        ├─ UND ─→ Gerät schalten: Heizstab
Schwellwert: ein ab 55, aus unter 60 ──┘
```

Beim Schwellwert ist „Ein ab“ kleiner als „Aus unter“, deshalb heizt er unter 55 °C und stoppt über 60 °C.

**Schalter mit Handbetrieb:** beliebige Automatik → *Automatik / Hand* → *Gerät schalten*.

---

## 7. Kosten und Vergütungen: so wird gerechnet

### 7.1 Auf einen Blick

![Vom Messwert zum Vorteil](bilder/kostenrechnung.svg)

| Betrag | Formel | Preis |
|---|---|---|
| **Bezugskosten** | Netzbezug × Bezugspreis | Tarif des Tages, je Stunde |
| **Einspeiseerlös** | Einspeisung × Vergütung | Gutschrift bzw. Tarif des Monats |
| **Ersparnis Eigenverbrauch** | (Verbrauch − Netzbezug) × Bezugspreis | vermiedener Einkauf |
| **Kosten ohne Anlage** | Verbrauch × Bezugspreis | als käme alles aus dem Netz |
| **Vorteil** | Kosten ohne Anlage − Bezugskosten + Einspeiseerlös | |

Anders geschrieben: **Vorteil = Ersparnis Eigenverbrauch + Einspeiseerlös**.

Gerechnet wird mit den gemessenen kWh **jeder Stunde** und dem Preis, der in dieser Stunde galt. Danach wird summiert. Der
Verbrauch enthält auch Wallboxen und Heizstäbe. Fehlt der gemessene Verbrauch, gilt: Netzbezug + PV − Einspeisung − Laden + Entladen.

**Nicht im Vorteil** sind Beträge, die mit und ohne Anlage gleich anfallen: Grundgebühr, Messentgelt und
Erneuerbaren-Förderpauschale.

**Alles wird rückwirkend gerechnet.** Kommt eine Gutschrift, eine Rechnung oder ein Tarif später dazu, ändern sich auch die
Beträge vergangener Monate.

### 7.2 Bezugspreis

Für jeden Tag gilt der Tarif, dessen Zeitraum passt. Bei Überschneidung gilt der später begonnene. Ohne Tarif gelten die Preise
unter „Strompreise“.

| Tarifart | Preis je kWh |
|---|---|
| Manueller Preis | eingetragener Wert, brutto |
| Börsenpreis AT/DE je Stunde | Börsenpreis × Faktor + Aufschlag |
| Tarifseite (Link) | gelesener Preis × Faktor + Aufschlag |
| wie unter „Strompreise“ | Preis von dort |

**Netzentgelte und Abgaben** kommen auf einem dieser Wege dazu. Bitte nur einen verwenden:

| Weg | Wann |
|---|---|
| **„+ Netzentgelte & Abgaben automatisch“** | Der Tarif ist nur der Energiepreis. Das EMS addiert je Stunde den Netzanteil. |
| **„Preis enthält Netzentgelte & Abgaben“** | Der Tarif ist der Gesamtpreis, z. B. aus einer eingelesenen Rechnung. |
| von Hand im „Aufschlag“ | Sonderfälle |

```
Netzanteil je kWh = (Netznutzung + Netzverlust + Abgaben) × (1 + USt.)
```

*Beispiel Steiermark 2026:* (8,82 + 0,336 + 0,72) × 1,20 = **11,85 ct**. Mit 15,00 ct Energiepreis ergibt das **26,85 ct/kWh**.

**Amtliche Werte im Programm** (Netzebene 7, nicht gemessen, netto, Beispiel Steiermark):

| Jahr | Netznutzung | Netzverlust | Abgaben | Summe inkl. USt. | Pauschale |
|---|---|---|---|---|---|
| 2024 | 6,64 ct | 0,793 ct | 0,10 ct | 9,04 ct | 36 €/Jahr |
| 2025 | 9,13 ct | 0,444 ct | 2,296 ct | 14,24 ct | 48 €/Jahr |
| 2026 | 8,82 ct | 0,336 ct | 0,72 ct | 11,85 ct | 54 €/Jahr |
| 2027 (Entwurf, Übergangszeit) | 8,31 ct | 0,336 ct | 0,72 ct | 11,24 ct | 82,80 €/Jahr |

Vor 2024 gelten die Werte von 2024. Für 2027 sind die Werte ein Begutachtungsentwurf, die Abgaben sind wie 2026 angenommen.

**Aus Stromrechnungen** entsteht der Gesamtpreis so:

```
(Energiepreis + Netznutzung + Netzverlust + Abgaben je kWh) × (1 + USt.)
```

Grundgebühr, Pauschalen, Rabatte, Boni und Stromkostenzuschuss zählen nicht. Tarife aus Rechnungen ersetzen im selben Zeitraum
Tarife aus Tarifdateien. Von Hand eingetragene bleiben.

### 7.3 Einspeisevergütung

Für jeden Monat gilt der **erste** Wert, der vorhanden ist:

| Rang | Quelle | Bemerkung |
|---|---|---|
| 1 | von Hand eingetragener, ausbezahlter Wert | je Monat mit ✎ |
| 2 | OeMAG-Gutschrift (eingelesener Beleg) | Zeiträume über mehrere Monate werden nach Tagen aufgeteilt |
| 3 | eigener Einspeisetarif | fest, Marktpreis, Börse oder Tarifseite |
| 4 | **60 % vom Marktpreis** der E-Control | vorläufig, ab der ersten OeMAG-Gutschrift |
| 5 | 0 ct | mit Hinweis |

*Beispiel Rang 4:* Quartals-Marktpreis 10,00 ct → vorläufig **6,00 ct/kWh**. Sobald die Gutschrift eingelesen ist, gilt deren Wert.
Ist für ein Quartal noch kein Marktpreis veröffentlicht, gilt der letzte bekannte.

Die Einspeisevergütung kommt absichtlich nicht aus „Strompreise“.

### 7.4 Energiegemeinschaften

Ein Teil der Einspeisung geht an die Gemeinschaft, ein Teil des Bezugs kommt aus ihr. Diese kWh zählen mit den Preisen der
Gemeinschaft, der Rest mit dem Tarif.

**Einspeisung an die Gemeinschaft**

```
Gutschrift = (kWh − verschenkte kWh)
             × (Vergütung × (1 + USt. auf Vergütung) − Servicegebühr × (1 + USt.))
Vorteil    = Gutschrift + Zero-Ertrag − kWh × durchschnittliche Tarifvergütung des Monats
```

**Bezug aus der Gemeinschaft**

```
Kosten  = kWh × (Preis + Servicegebühr) × (1 + USt.)
Vorteil = kWh × Energiepreis des Lieferanten + kWh × Netzentgelt-Ersparnis − Kosten
```

Steht ein Betrag auf der Abrechnung, gilt immer dieser statt der Formel. Der *Energiepreis des Lieferanten* ist der Bezugspreis ohne
Netzentgelte, Abgaben und Aufschlag.

**Netzentgelt-Ersparnis je kWh** (Feld leer lassen = automatisch):

```
(Netznutzung × Reduktion + entfallende Abgaben) × (1 + USt.)
```

| Art | Reduktion bis 2026 | ab 2027 (Entwurf) | Abgaben entfallen |
|---|---|---|---|
| EEG lokal | 57 % | 49 % | ja |
| EEG regional | 28 % | 22 % | ja |
| BEG | keine | je nach gewähltem Netz-Bereich | nein |

*Beispiel EEG regional, Steiermark 2026:* (8,82 × 28 % + 0,72) × 1,20 = **3,83 ct/kWh**.

**Verschenkte Energie (Zero):** bringt keine Gutschrift. Ist ein Zero-Tarif für den Empfänger eingetragen, zählt kWh × Zero-Tarif als
Ertrag.

**Zeitpunkt:** Gemeinschaften liefern nur Monatswerte, oft verspätet. Bis dahin zählt alles zum Tarif, und der Monat ist als vorläufig
gekennzeichnet. Danach rechnet das EMS rückwirkend neu.

| Wo | Gemeinschaften eingerechnet? |
|---|---|
| Energie: Monat, Jahr | ja |
| Energie: Tag, Woche | nein, nur Tarif |
| Vergleich & Analyse | ja, in ganzen Kalendermonaten |
| Wirtschaftlichkeit | ja |
| Ladevorgänge | ja, nur beim Netzbezug |

### 7.5 Kostenstellen

Eine Kostenstelle, z. B. „Heizung“, nimmt Geräte aus der Ersparnis heraus. Der Grund: Ein Heizstab verheizt Überschuss, der sonst
eingespeist worden wäre. Diese kWh haben keinen Netzstrom zum vollen Preis ersetzt.

```
Netzanteil der Stunde = Netzbezug / Verbrauch (höchstens 100 %)
Kosten                = PV-kWh × Einspeisevergütung + Netz-kWh × Bezugspreis
Änderung am Vorteil   = − PV-kWh × (Bezugspreis − Einspeisevergütung)
```

Ohne „PV-Anteil gutschreiben“ zählt der PV-Anteil im Vorteil gar nicht. Die Änderung ist dann − PV-kWh × Bezugspreis. Der Netzanteil
ändert nichts, weil er mit und ohne Anlage gleich viel kostet.

Kostenstellen wirken nur in der Wirtschaftlichkeit, nicht auf der Energie-Seite.

### 7.6 Ladevorgänge

```
Kosten = PV-kWh × Einspeisevergütung + Netz-kWh × Bezugspreis
```

- **PV-Überschuss** zählt immer nur mit dem Einspeisetarif bzw. der OeMAG-Vergütung, nie mit dem Preis der Gemeinschaft.
- **Netzbezug** zählt mit dem Bezugspreis. Kam im Monat ein Teil des Bezugs aus einer Gemeinschaft, wird deren Vorteil anteilig
  abgezogen.
- **PV-Anteil** = 1 − Netzbezug / Ladeleistung, laufend gemessen. Strom aus dem Hausspeicher zählt deshalb als PV-Strom.

### 7.7 Netzentgelte und Leistungspreis

Der Teil je kWh steckt schon im Bezugspreis. Zusätzlich vergleicht das EMS je Monat den **Leistungsanteil** mit und ohne Anlage:

| Zeitraum | Leistungsanteil | Ersparnis durch die Anlage |
|---|---|---|
| bis 2026 und Übergangszeit ohne Leistungsmessung | Pauschale je Zählpunkt | keine, Pauschale ist gleich |
| neue Netzentgelte | höchste Viertelstunde × Leistungspreis, mindestens 2 kW, über 10 kW teurer | ja, bei niedrigerer Spitze |

*Beispiel Steiermark, Entwurf 2027 nach der Übergangszeit:* Leistungspreis 3,21 €/kW und Monat netto. Spitze ohne Anlage 6,0 kW =
23,11 €, mit Anlage 2,5 kW = 9,63 €. Ersparnis **13,48 € im Monat** inkl. USt.

Ist weder „automatisch“ noch „Preis enthält Netzentgelte“ gesetzt, zählt das EMS die gesamte Netzentgelt-Ersparnis zusätzlich und
zeigt einen Hinweis. Enthält der Preis die Netzentgelte bereits, wäre das doppelt.

### 7.8 Durchgerechnetes Beispiel

Ein erfundener Monat 2026, Netzbereich Steiermark. Bezugspreis 26,85 ct (15,00 ct Energie + 11,85 ct Netz), Einspeisetarif 6,00 ct.

| Gemessen | kWh |
|---|---|
| PV-Erzeugung | 900 |
| Einspeisung | 500 |
| Netzbezug | 200 |
| Verbrauch | 600 |

**Schritt 1: nur mit Tarif**

| | Rechnung | Betrag |
|---|---|---|
| Kosten ohne Anlage | 600 × 26,85 ct | 161,11 € |
| Bezugskosten | 200 × 26,85 ct | − 53,70 € |
| Einspeiseerlös | 500 × 6,00 ct | + 30,00 € |
| **Vorteil** | | **137,40 €** |

**Schritt 2: Gemeinschaft (EEG regional)** mit 200 kWh Einspeisung zu 10 ct und 50 kWh Bezug zu 10 ct, je 1 ct Servicegebühr, ohne USt.

| | Rechnung | Betrag |
|---|---|---|
| Einspeisung | 200 × (10 − 1) ct − 200 × 6 ct | + 6,00 € |
| Bezug | 50 × (15,00 + 3,83 − 11) ct | + 3,91 € |
| **Vorteil neu** | Bezug 49,79 €, Erlös 36,00 € | **147,32 €** |

**Schritt 3: Kostenstelle „Heizung“** mit 100 kWh Heizstab, davon 90 kWh PV und 10 kWh Netz

| | Rechnung | Betrag |
|---|---|---|
| Kosten der Heizung | 90 × 6,00 ct + 10 × 26,85 ct | 8,09 € |
| Änderung am Vorteil | − 90 × (26,85 − 6,00) ct | − 18,77 € |
| **Vorteil in der Wirtschaftlichkeit** | 147,32 − 18,77 | **128,55 €** |

**Schritt 4: Ladevorgang** mit 20 kWh, davon 15 kWh PV

| | Rechnung | Betrag |
|---|---|---|
| Bezugspreis mit Gemeinschaft | 26,85 ct − 3,91 € / 200 kWh | 24,89 ct |
| **Kosten** | 15 × 6,00 ct + 5 × 24,89 ct | **2,14 €** |

Kleine Abweichungen in der letzten Stelle entstehen durch Runden.

### 7.9 Amortisation und Rendite

```
Rückfluss     = Summe aller Monatsvorteile + „Vorteil vor der Aufzeichnung“
                − laufende Kosten − Mitgliedsbeiträge
Jahresvorteil = Vorteil der letzten 365 Tage (oder „Erwarteter Vorteil je Jahr“)
Rendite p. a. = (Jahresvorteil − laufende Kosten je Jahr) / (Investitionen − Förderungen)
```

Der Monatsvorteil enthält Eigenverbrauch, Einspeisung, Gemeinschaften, Leistungsanteil der Netzentgelte und Kostenstellen. Für die
Zukunft schreibt das EMS den Jahresvorteil fort, auf Wunsch mit einer jährlichen Strompreisänderung. **Amortisiert** ist die Anlage ab
dem Tag, ab dem Rückfluss minus Investitionen dauerhaft nicht mehr negativ ist. Erweiterungen zählen ab ihrem Datum.

*Beispiel:* 20.000 € Kosten − 2.000 € Förderung, 1.500 € Vorteil und 100 € laufende Kosten im Jahr → 18.000 / 1.400 = **12,9 Jahre**,
Rendite **7,8 %**.

Mit weniger als einem Jahr Messdaten ist die Hochrechnung von der Jahreszeit abhängig. Ein eingetragener „Erwarteter Vorteil je Jahr“
hilft im ersten Jahr und nach einer Erweiterung.

### 7.10 Warum zwei Seiten verschiedene Beträge zeigen können

| Seite | Rechnet mit |
|---|---|
| **Energie** | Tarif, in Monat und Jahr auch Gemeinschaften |
| **Vergleich & Analyse** | wie Energie, Gemeinschaften in ganzen Monaten |
| **Wirtschaftlichkeit** | zusätzlich Kostenstellen, Leistungsanteil der Netzentgelte, laufende Kosten und Mitgliedsbeiträge |

Auch die eigene Stromrechnung weicht ab: Sie enthält Grundgebühr, Pauschalen, Rabatte und Zuschüsse.

---

## 8. Einstellungen der Wirtschaftlichkeit

### Schnell eingerichtet

1. **Investitionen:** Erstanlage und jede Erweiterung mit Datum, Kosten und Förderung.
2. **Netzentgelte:** Berechnung einschalten und den Netzbereich ermitteln.
3. **Bezug:** Stromrechnungen unter *Belege* einlesen oder einen Tarif mit Zeitraum anlegen.
4. **Einspeisung:** OeMAG-Gutschriften einlesen oder einen Einspeisetarif anlegen.
5. **Gemeinschaften:** anlegen und mit Portal oder Abrechnungs-PDF verbinden.
6. **Kostenstellen:** nur, wenn Geräte wie ein Heizstab nicht als Ersparnis zählen sollen.

### Investitionen

| Einstellung | Standard | Wirkung |
|---|---|---|
| Investition: Datum, Art, Kosten, Förderung | – | Datum in der Zukunft = geplant |
| Laufende Kosten je Jahr | 0 € | Wartung, Versicherung, Rücklage |
| Vorteil vor der Aufzeichnung | 0 € | Ersparnis aus der Zeit vor dem EMS |
| Erwarteter Vorteil je Jahr | leer | leer = aus den letzten 365 Tagen |
| Strompreisänderung je Jahr | 0 % | für die Prognose |
| Betrachtungszeitraum | 20 Jahre | |

### Strompreise & Tarife

| Einstellung | Wirkung |
|---|---|
| von / bis | Zeitraum des Tarifs, „bis“ leer = unbefristet |
| Tarif / Portal | Art des Tarifs (Kapitel 7.2) |
| Faktor | z. B. 1,2, wenn die Quelle ohne USt. angibt |
| Aufschlag | z. B. Händleraufschlag, wird zum Preis addiert |
| + Netzentgelte & Abgaben automatisch | Netzanteil aus *Netzentgelte* dazurechnen |
| Preis enthält Netzentgelte & Abgaben | Tarif ist ein Gesamtpreis |
| davon Energiepreis | für die Rechnung mit Gemeinschaften |
| Links prüfen alle | Standard 6 h |

Löschen oder Ändern von Tarifen fragt nach und zeigt vorher alle Änderungen.

### Einspeisevergütung

Zeigt je Monat Tarif, Marktpreis, Gutschrift und den verwendeten Wert. **✎** in der Zeile trägt den ausbezahlten Wert ein. ⚠ erscheint,
wenn die kWh der Gutschrift um mehr als 5 % von der Messung abweichen.

### Gemeinschaften

| Einstellung | Wirkung |
|---|---|
| Art | EEG lokal, EEG regional, BEG, andere |
| Mitglied von / bis | Zeitraum |
| Preis und Servicegebühr für Bezug / Einspeisung | wie auf der Abrechnung, netto |
| USt. / USt. auf Vergütung | getrennt einstellbar |
| Netzentgelt-Ersparnis | leer = automatisch |
| Mitgliedsbeitrag je Jahr | zählt zu den laufenden Kosten |
| Monatswerte | kWh und Beträge, von Hand, aus PDF oder Portal |
| Zero-Tarif / Weiterverrechnung | Preis für verschenkte Energie mit Zeitraum und Empfänger |

### Kostenstellen

Name, Geräte und „PV-Anteil gutschreiben“ (Standard ein). Ein Gerät gehört zu höchstens einer Kostenstelle.

### Netzentgelte

| Einstellung | Standard | Wirkung |
|---|---|---|
| Netzbereich | leer | aus der Postleitzahl oder von Hand |
| Neue Netzentgelte gelten bereits | aus | erst anhaken, wenn die Netzrechnung den Leistungspreis zeigt |
| gilt ab | leer | leer = Ende der Übergangszeit |
| Übergangszeit: Zähler mit Leistungsmessung | aus | sonst gilt die Pauschale |
| Nieder-Arbeitspreis ab 2027 | ein | Sommer 10–16 Uhr, Winter 23–5 Uhr |
| 2026: Sommer-Nieder-Arbeitspreis beantragt | aus | gab es nur auf Antrag |
| Mein Bezugspreis enthält die Netzentgelte je kWh schon | aus | dann zählt nur der Leistungsanteil zusätzlich |
| Umsatzsteuer | 20 % | |
| Messentgelt je Monat | 0 € | ändert die Ersparnis nicht |
| Abgaben je kWh | laut Tabelle | nur bei Abweichung eintragen |
| Tarifwerte automatisch aktualisieren | ein | holt neue amtliche Werte |
| Eigene Werte von der Netzrechnung | leer | haben Vorrang vor der Tabelle |

### Belege

Stromrechnungen, OeMAG-Gutschriften und Abrechnungen von Gemeinschaften als PDF einlesen, mehrere auf einmal. Das EMS erkennt die Art
und übernimmt die Preise. **Löschen eines Belegs nimmt auch die übernommenen Werte zurück.**

---

## 9. Auswertung, Alarme und System

### Kennzahlen auf der Energie-Seite

| Kennzahl | Formel |
|---|---|
| **Autarkie** | 1 − Netzbezug / Verbrauch |
| **Eigenverbrauchsquote** | 1 − Einspeisung / PV-Erzeugung |
| **Bilanzabweichung** | Verbrauch − Netzbezug − (PV − Einspeisung − Laden + Entladen) |

Die Bilanzabweichung sollte nahe 0 sein. Ist sie groß, fehlen Werte oder sie stammen aus verschiedenen Quellen.

### Datenimport

Ältere Werte kommen aus Solar.web, vom Netzbetreiber, aus CSV/Excel oder InfluxDB. Vorhandene gemessene Werte haben Vorrang. Jeder Import
lässt sich rückgängig machen.

### Alarme

**Alarme → + Alarm:** Messwert wählen, „größer als“ oder „kleiner als“, Grenzwert, Hysterese und Verzögerung (Standard 60 s).
Benachrichtigung über ntfy, Telegram, E-Mail oder Webhook. „Testnachricht senden“ prüft den Weg. Offline-Meldungen kommen nach 300 s.

### System

| Funktion | Wo |
|---|---|
| **Datensicherung** herunterladen | System. Enthält Zugangsdaten, nicht weitergeben |
| **Tägliche Sicherung** | läuft von selbst, die letzten 3 liegen unter `/var/lib/ems/auto-backups`. Gegen einen defekten Datenträger hilft nur eine heruntergeladene Sicherung |
| **Analyse-Export** zur Fehlersuche | System. Ohne Passwörter und Schlüssel, aber mit Ihren Messwerten und Preisen |
| **Update** und Rückkehr zu einer früheren Version | System → Update. Die Datenbank wird vorher gesichert |
| **Verläufe aufbewahren** | Standard 730 Tage, Energiewerte unbegrenzt |
| **MQTT / Home Assistant** | System |
| **REST-API, Modbus-Server, Loxone** | API |

Während eines Updates ist das EMS 1 bis 3 Minuten nicht erreichbar. Die Geräte arbeiten in dieser Zeit selbst weiter.

---

## 10. Störungen und was das EMS dann macht

| Störung | Verhalten |
|---|---|
| **Gerät antwortet nicht** | nach 3 Versuchen offline. Neuer Versuch alle 5–15 s, danach wird die Vorgabe erneut geschrieben |
| **Netzzähler fällt aus** | PV geht auf die sichere Grenze, Speicher auf den Ersatzwert. Automatisch geregelte Überschussverbraucher schalten ab, der Logik-Überschuss-Schalter hält seinen Zustand |
| **Speicher lädt von selbst aus dem Netz** (Tiefentladeschutz) | Die anderen Speicher senken den Bezug, eine Meldung erscheint ([Kapitel 5.4](#54-speicher)) |
| **Externe Vorgabe bleibt aus** | nach 120 s gilt das Rückfallverhalten |
| **Eingang des Netzbetreibers nicht lesbar** | letzte Stufe bleibt, auch über einen Neustart des EMS hinweg |
| **Unmögliche Messwerte** (z. B. 9 GW) | werden wie eine fehlende Antwort behandelt: nicht geregelt, nicht aufgezeichnet |
| **Auto voll oder lädt mit weniger Leistung** | nach 60 s bekommen die nächsten Verbraucher den ungenutzten Überschuss, der Speicher lädt sofort damit |
| **Stromausfall mit Inselbetrieb** | PV- und Speichervorgaben werden freigegeben, Wallboxen und Heizstäbe gehen aus, eine Meldung erscheint |
| **EMS wird beendet** | Vorgaben werden freigegeben bzw. die sichere Grenze gesetzt |
| **EMS verliert den Strom oder stürzt ab** | Die Geräte behalten die letzte Vorgabe, bis das EMS wieder läuft oder ihre eigene Zeitüberwachung greift. Nach dem Start regelt das EMS weiter. Reste, die keine Funktion mehr braucht, gibt es frei (spätestens nach 30 s) |
| **Regelung hängt** | systemd startet das EMS nach spätestens 2 Minuten neu |
| **Uhr geht nach dem Einschalten falsch** | geregelt wird sofort, aufgezeichnet erst, wenn die Uhrzeit nicht mehr vor dem letzten Messwert liegt (höchstens 1 Stunde Wartezeit). Zeitabhängige Regeln brauchen die richtige Uhrzeit |
| **Speicherplatz voll** | Die Regelung läuft weiter, Messwerte werden nachgeholt, sobald wieder Platz ist. Unter 200 MB kommt eine Warnung |
| **Datenbank beschädigt** | Beim Start wird die letzte gute Sicherung eingesetzt, sonst alles Lesbare gerettet. Es erscheint eine Meldung, die beschädigte Datei bleibt liegen |
| **Stromausfall während eines Updates** | Das Update läuft nach dem Einschalten von selbst weiter (Internet nötig) |
| **Tarifseite nicht erreichbar** | der letzte bekannte Preis gilt weiter |

Damit das EMS bei Stromausfall weiterläuft, müssen EMS, Netzwerk und Gateways am Notstromkreis hängen.

---

## 11. Häufige Fragen

**Ein Gerät reagiert nicht auf die Regelung.**
Der Reihe nach prüfen: Steht es auf „Energiefluss“? Ist die Regelung freigegeben? Fehlt ein Pflichtfeld? Ist die Steuerung im Gerät selbst
erlaubt? Steuert ein Logik-Baustein das Gerät?

**Die Wallbox startet nicht, obwohl eingespeist wird.**
Dreiphasig braucht sie mindestens 4.140 W. Dazu kommen die Startverzögerung und der Vorrang des Speichers in Phase 1.

**Der Heizstab läuft nicht.**
Der Ladestand liegt noch unter „Speicher zuerst laden bis SOC“, der Regel-Offset ist zu hoch, oder die Temperaturgrenze ist erreicht.

**Mein Logik-Baustein schaltet bei Netzbezug statt bei Einspeisung.**
Als Eingang ist „Netzleistung“ gewählt. „PV-Überschuss“ oder „Einspeisung (Netzbezug negativ)“ nehmen.

**Der Einspeiseerlös ist 0 €.**
Für den Zeitraum fehlt ein Einspeisetarif oder eine Gutschrift.

**Ein vergangener Monat hat sich geändert.**
Das ist richtig, wenn eine Gutschrift, Rechnung oder Abrechnung dazugekommen ist.

**Der Hausverbrauch stimmt nicht.**
Meist fehlt ein Wechselrichter im Energiefluss oder zählt doppelt. Unter *Geräte → Zuordnung* prüfen.

---

## 12. Begriffe

| Begriff | Bedeutung |
|---|---|
| **BEG / EEG** | Bürgerenergiegemeinschaft / Erneuerbare-Energie-Gemeinschaft |
| **Hysterese** | Abstand zwischen Ein- und Ausschaltpunkt, verhindert Flattern |
| **Marktpreis** | Preis der E-Control je Quartal (§ 41 ÖSG), Grundlage der OeMAG-Vergütung |
| **NAK** | Netzanschlusskonzept des Netzbetreibers |
| **Offset** | Leistung, die absichtlich weiter ins Netz geht |
| **Peak Shaving** | Bezugsspitzen begrenzen |
| **SG-Ready** | Schnittstelle mit 4 Zuständen für Wärmepumpen |
| **SNAP / WiNAP** | Sommer- bzw. Winter-Nieder-Arbeitspreis |
| **SOC** | Ladestand des Speichers in % |
| **Totband** | Änderungen darunter werden nicht geschrieben |
| **Überschuss** | PV-Leistung, die für Verbraucher frei ist |
| **Zero** | an die Gemeinschaft verschenkte Energie |
