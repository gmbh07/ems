# EMS – herstellerunabhängiges Energie-Management-System

Regelt PV-Wechselrichter, Hybrid-Wechselrichter, Batteriespeicher, Wallboxen, Heizstäbe und schaltbare Verbraucher
verschiedener Hersteller **gemeinsam** – mit einer kompletten Weboberfläche, Langzeitstatistik und Lastmanagement.
Läuft als Dienst in einer Ubuntu-VM, z. B. unter Proxmox.

**[Betriebsanleitung](docs/Betriebsanleitung.md)** – Bedienung, alle Einstellungen, alle Regelbausteine und die Berechnung von Kosten und
Vergütungen.

![Übersicht](docs/uebersicht.png)

![Energie-Dashboard](docs/energie.png)

## Funktionen

**Bedienung ohne Konsole**
- Weboberfläche für alle Einstellungen: Geräte, Regelung, Lastgrenzen, Alarme, Benutzer, System
- Benutzer mit **Berechtigungsmodellen**: je Menüpunkt und Unterpunkt kein Zugriff, lesen oder ändern (am Server geprüft);
  Benutzer ohne Passwort (nur lesen); „Passwort vergessen“ per E-Mail-Code oder Wiederherstellungscode
- **Geräte-Assistent**: gespeicherte Netzliste mit Checkboxen (das Netz des Servers ist vorab eingetragen, weitere
  Netze/VLANs lassen sich anlegen), automatische Suche (SunSpec, Herstellerprofile, Shelly, go-e, Fronius), mehrere
  gefundene Geräte auf einmal hinzufügen – bereits eingerichtete sind markiert und werden nicht doppelt angelegt;
  alternativ Auswahl aus der Liste nach Gerätetyp und Hersteller, Verbindungstest mit Live-Werten
- Geräte jederzeit hinzufügen, ändern, **ersetzen** oder entfernen, ohne Neustart und ohne Lücke in der Aufzeichnung

**Statistik**
- Integrierte Datenbank (SQLite): Energie je Stunde unbegrenzt, Verläufe als 5-Minuten-Werte (Standard: 2 Jahre)
- **Energie-Dashboard** wie in Home Assistant: Tag, Woche, Monat, Jahr; Herkunft des Verbrauchs, Einspeisung,
  Speicher, Autarkie und Eigenverbrauchsquote, Werte je Gerät
- **Archiv**: Ersetzt man ein Gerät, übernimmt das neue die Messreihe. Gelöschte Geräte bleiben mit ihren Daten
  in der Gesamtstatistik.
- Verlauf beliebiger Messwerte, z. B. Wechselrichter-Temperatur, Ladezustand, Phasenströme; Zeitraum von
  **1 h, 6 h, 12 h** (30-s-Auflösung, aktualisiert sich selbst) bis Tag, Woche, Monat und Jahr
- **Netzdienliches Laden**: Speicher lädt vormittags erst ab einer Uhrzeit (Mittagsspitze statt Morgen)
- **Dynamischer Stromtarif** (aWATTar AT/DE oder feste Niedertarifzeiten): Speicher in den günstigsten Stunden aus dem Netz laden
- **Wärmepumpen über SG-Ready** (zwei Relais) und **Schwellwert-Schalter** (z. B. ab 90 % SOC einschalten)
- Messwerte als Kacheln auf der Übersicht, **Grenzwert-Alarme** mit Hysterese und Verzögerung,
  Offline-Meldungen; Benachrichtigung per ntfy (Push), Telegram, E-Mail oder Webhook

**Regelung**
- PV: feste Grenze, externe Vorgabe (W oder %) oder Einspeisebegrenzung bzw. Nulleinspeisung am Netzanschluss
- Speicher über alle Hybrid-WR hinweg: Eigenverbrauch, feste Leistung, externe Vorgabe, Peak Shaving
- **Wallboxen** mit den Lademodi Aus, PV (nur Überschuss), Min+PV, Sofort;
  Start- und Stoppverzögerung, automatische 1p/3p-Umschaltung, Prioritäten, Speicher-Vorrang (`priority_soc`)
  und „Speicher darf Auto stützen“ (`buffer_soc`)
- **Fahrzeuge & Ladekarten:** Fahrzeugprofile (Priorität, Modus, Strom, Ziel-/Mindest-SOC), RFID-Karten, Autocharge,
  eMAID (Plug & Charge), Ladevorgänge mit Kosten und CSV-Export; ISO-15118-Daten des Fahrzeugs über OCPP 2.0.1
- **Heizstäbe** (z. B. Fronius Ohmpilot, my-PV AC•THOR, Relais-Heizstäbe in Stufen): PV-Überschuss oder Ein,
  Abschalten bei Temperatur
- **Schalter/Relais** (Modbus-Coil, Shelly): Einschalten bei Überschuss mit Mindestlaufzeiten
- **Logik & Regeln**: 34 frei verknüpfbare Bausteine (Vergleich, Hysterese, UND/ODER, Zeitglieder, Zeitpläne,
  Formeln, Mittelwert, Stufenschaltung, PI-Regler, Verbraucherstart, Legionellenschutz …) mit Ausgängen auf Shelly,
  Relais, Heizstäbe, Wallboxen, Wärmepumpen, Meldungen und den Modbus-Server – mit Vorlagen wie
  „Shelly bei PV-Überschuss“
- **Lastmanagement** für den Netzanschluss und beliebige **Unterzähler** (Siemens PAC2200, Janitza UMG, Eastron …):
  Grenze in W und/oder A je Phase; bei Überlast werden Verbraucher nach Priorität gedrosselt bzw. abgeschaltet
- Herstellerunabhängige Aufteilung, Failsafe bei Ausfall des Netzzählers, Verfall externer Vorgaben,
  Freigabe aller Vorgaben beim Beenden

**Schnittstellen:** Home Assistant (MQTT Discovery, Werte und Vorgaben), REST-API mit API-Key (`/api/docs`, nach Anmeldung), MQTT,
Modbus-TCP-Server (Relay mit Vorlagen für Loxone, ioBroker, Home Assistant), Prometheus `/metrics`

## Unterstützte Geräte

| Typ | Geräte |
|---|---|
| Wechselrichter / Hybrid | **Fronius Symo/Primo/Eco** (Datamanager) und **Symo/Primo GEN24 Plus** mit Speicher – SunSpec float oder int+SF; SunSpec mit Auto-Erkennung (SolarEdge, SMA, Kostal, KACO, ABB/FIMER …), Huawei SUN2000, Sungrow SH/SG, SMA nativ, GoodWe ET/EH, **Solinteg MHT/MHS/Integ ONE** (GEN3, auch M-TEC/Wattsonic), Victron GX, Deye/Sunsynk |
| Weitere Wechselrichter und Speicher (72 Registerkarten) | A-Tronix, Ads-tec, Afore, Alpha ESS, Ampere, Anker, Atmoce, Axitec, Bosswerk, CHINT, Deye, EcoFlow, FENECON, Ferroamp, FoxESS, Ginlong/Solis, GoodWe, Growatt, Hager, Huawei, IBC Solar, INTILION, KACO, M-TEC, Marstek, OpenEMS, Plexlog, Powerdog, Qcells, Roche Energy, SAJ, SAX, Senergy, Sermatec, Siemens Junelight, Sigenergy, SMA, SofarSolar, Solakon, SolarEdge, Solarlog, SolarMax, Solax, Solinteg, Solplanet, Strong Energy, SunEnergyBox, Sungrow, Sunsynk, Sunways, Tepto, VARTA, Victron, Wattsonic, ZCS Azzurro – dazu SunSpec-Voreinstellungen für Fronius Argeno/Verto Plus, Kostal Plenticore, SolarEdge und Enphase |
| Mikrowechselrichter | **OpenDTU** (Hoymiles/TSUN): Modbus TCP/SunSpec (Unit 125, Summe aller WR) oder Web-API |
| Zähler | Siemens SENTRON PAC2200, Janitza UMG, Eastron SDM630/SDM120, Carlo Gavazzi EM300/EM100, CHINT DTSU666/DDSU666, KDK 2PUCT, B+G e-tech DRT428M, B-control EM300, Hager ECR380D, Phoenix Contact EEM-MA, Fronius Smart Meter (über den Wechselrichter, Unit 200 bzw. 240, Unterzähler ab 201 bzw. 241), SunSpec-Zähler, Shelly Pro 3EM/EM, SHRDZM Smartmeter-Modul (Kundenschnittstelle des Smart Meters, REST) |
| Wallboxen | Alfen Eve, KEBA P30, **KEBA P40 / P40 Pro**, Mennekes AMTRON, Webasto/Vestel, **Webasto Next / Ampure Unite**, **Spelsberg Smart Pro**, Phoenix Contact EM-CP, Heidelberg (über Gateway), **go-eCharger (HTTP, MQTT, Modbus TCP, OCPP)**, **jede OCPP-Wallbox (1.6J und 2.0.1)** (ABB, ABL, Compleo, EVBox, Hardy Barth, Schneider, Wallbox u. a.) |
| Heizstäbe | Fronius Ohmpilot (Modbus TCP), my-PV AC•THOR/ELWA, **Askoma AHIR/ASHP**, Relais-Heizstab mit Stufen; Ohmpilot-Anzeige über Solar API |
| Wärmepumpen | SG-Ready über zwei Modbus-Relais (Coils) oder Shelly (zwei Kanäle) |
| Schalter | Modbus-Relais (Coil), Shelly Gen1/Gen2 |

**Kompatibilitätsprüfung:** Beim Anlegen oder Bearbeiten eines Geräts liest „Kompatibilität prüfen“ Modell, Softwarestand
und Funktionen aus und zeigt, was das EMS damit kann (bei KEBA z. B. Zähler, Phasenumschaltung, Ausfallsicherung). Es wird
nur gelesen; die Steuerung selbst wird dabei nicht ausprobiert.

**Speicherdaten der Hybrid-Wechselrichter:** Neben SOC und Leistung werden, soweit das Gerät sie per Modbus liefert,
Batteriespannung, -strom, Temperatur, Gesundheitszustand (SOH), Kapazität, Zellspannungen und die Energiezähler
(geladen/entladen gesamt) gelesen – u. a. bei Fronius GEN24 (SunSpec 124/160), GoodWe ET/EH, Sungrow SH, Huawei SUN2000,
SMA, SolarEdge, Solinteg, Sigenergy, Deye und Victron GX. Sie stehen in der Geräteansicht unter „Speicher (Batterie / BMS)“,
im Verlauf und in Home Assistant. Liefert ein Gerät die BMS-Register nicht, bleibt es trotzdem online
(diese Register sind als optional markiert und werden dann nur alle 10 min erneut versucht).

**Wirkungsgrad je Speicher:** Unter „Wirkungsgrad Laden → Entladen“ zeigt jede Speicherkarte entladene ÷ geladene Energie
für die letzten 30 Tage, 12 Monate und gesamt, mit Lade-/Entladeverlusten in kWh. Mit eingetragener Speicherkapazität wird
die Änderung des Ladestands zwischen Anfang und Ende des Zeitraums herausgerechnet. Liefert das Gerät eigene Gesamtzähler,
steht deren Verhältnis zusätzlich darunter.

**Sigenergy (SigenStor, Sigen Hybrid, PV Max):** Registerkarte nach dem Herstellerdokument „Modbus Protocol“ V2.10.
Anlagenwerte kommen von Adresse 247 (Input-Register, Funktionscode 0x04), BMS-Details vom Wechselrichter (Adresse 1).
Die Batteriesteuerung nutzt „Remote EMS“ (40029/40031) mit den Lade-/Entladegrenzen 40032/40034; beim Freigeben
übernimmt wieder das Sigen-EMS. Modbus TCP muss der Installateur in der mySigen-App freischalten.

Alle Herstellerprofile außer dem Simulator sind **noch nicht am echten Gerät bestätigt** (Hinweis in der Oberfläche).
Die Registerkarten stammen aus Herstellerdokumentationen und Community-Vorlagen. Firmware-Stände unterscheiden sich.
Vor dem Freischalten der Steuerung deshalb mit der aktuellen Modbus-Dokumentation abgleichen.
Der **Fronius Ohmpilot** wird wie in einer von Anwendern erprobten Loxone-Konfiguration angesteuert: Leistungsvorgabe
in Register 40599 (int32, W) plus aktuelle Unixzeit in 40399 (uint64), beides per FC16 und alle 5 s wiederholt.
Vom Hersteller ist das nicht dokumentiert. Eine parallele Ohmpilot-Regelung durch den Fronius-WR muss aus sein.
Die Gerätesuche prüft seine Kennung zuerst und meldet ihn, wenn sein Netz angehakt ist, er eingeschaltet ist und Port 502
erreichbar ist. Erscheint er trotzdem nicht: „Manuell aus Liste wählen“ → Fronius Ohmpilot, Unit-ID 1.

### Verbindungsarten

Viele Geräte lassen sich auf mehreren Wegen anbinden. Welcher passt, hängt oft vom Netzwerk ab: z. B. Wallbox in
einem anderen VLAN, nur MQTT freigegeben, oder die Wallbox soll sich selbst verbinden. Beim Hinzufügen zeigt die
Geräteliste deshalb je Eintrag die Verbindungsart und „Auch möglich über …“. Zusätzlich gibt es einen Filter
„Alle Verbindungen“. In den Einstellungen des Geräts lässt sich die **Verbindung** jederzeit umstellen.

| Verbindung | Adresse im Feld „Host“ | Hinweise |
|---|---|---|
| Modbus TCP / SunSpec | IP des Geräts | Port und Unit-ID je Gerät |
| HTTP (lokale API) | IP des Geräts | go-e: „Lokale HTTP-API v2“ in der App aktivieren |
| MQTT | IP des **Brokers** (z. B. Mosquitto) | go-e: in der App Broker eintragen, MQTT und **„Schreiben erlauben“** einschalten. Seriennummer leer lassen = erste gemeldete Wallbox |
| OCPP 1.6J / 2.0.1 | **Ladepunkt-ID** | Die Wallbox verbindet sich zum EMS: als OCPP-Server `ws://<EMS-IP>:8080/ocpp/<Ladepunkt-ID>` eintragen |

**OCPP:** Das EMS ist selbst die OCPP-Zentrale (Central System / CSMS) für OCPP 1.6J und 2.0.1; die Version
wird beim Verbindungsaufbau ausgehandelt (2.0.1 bevorzugt). Es liest alle Messgrößen, die die Wallbox meldet, und stellt den Ladestrom über `SetChargingProfile`
ein: TxDefaultProfile in Ampere, 0 A pausiert die Ladung. Wenn die Wallbox es kann, schaltet es auch die Phasen über
`numberOfPhases`. Steckt ein Auto, startet es den Ladevorgang per `RemoteStartTransaction`. Verbundene Wallboxen
erscheinen in der Gerätesuche. Eine Wallbox kann nur mit **einem** OCPP-Backend verbunden sein, ein Cloud-Backend
des Herstellers ist dann aus. Optional schützt ein Passwort (Basic-Auth, Benutzer = Ladepunkt-ID) die Verbindung.
Der OCPP-Port ist der Port der Weboberfläche. Bei Zugriff über einen Reverse-Proxy muss dieser WebSockets durchreichen.

**go-e Charger** (laut go-e API v2):

| | Einstellung in der go-e App | Steuerung |
|---|---|---|
| HTTP | Internet → Erweiterte Einstellungen → Lokale HTTP-API v2 | `frc`, `amx`, `psm` über `/api/set` |
| MQTT | Internet → Erweiterte Einstellungen → MQTT: Broker, aktivieren, Schreiben erlauben | `go-eCharger/<Seriennr.>/frc/set` usw. |
| Modbus TCP | Internet → Erweiterte Einstellungen → Modbus (oder `/api/set?men=true`), Port 502 | Register 299 (Strom), 332 (Phasen), 337 (frc), nur FC16 |
| OCPP | Internet → OCPP: Server-URL wie oben | Ladeprofil in Ampere |

**OpenDTU:** Es gibt zwei Wege, die OpenDTU als Erzeuger anzubinden. Mit einer Firmware mit Modbus-Server liefert
sie die Summe aller Wechselrichter unter **Unit-ID 125** als SunSpec-Wechselrichter (Modell 113, float). Dazu in der
OpenDTU unter Einstellungen → Modbus „Modbus TCP“ aktivieren, Port 502. Standardmäßig ist nur ein Modbus-Client
erlaubt. Mit jeder Firmware funktioniert die Variante „Web-API“ über `/api/livedata/status`. Die Gerätesuche findet die OpenDTU
auf beiden Wegen.

**Leistung begrenzen** geht auf zwei Wegen.

*Web-API* (jede Firmware): Admin-Passwort der OpenDTU
am Gerät eintragen und die Regelung freigeben. Das EMS rechnet die Vorgabe in Prozent der Nennleistung um und schickt
allen Wechselrichtern denselben Wert über `/api/limit/config` – nicht dauerhaft, also ohne den Speicher des
Wechselrichters abzunutzen. Der Befehl geht per Funk und wirkt erst nach einigen Sekunden; bestätigt ein
Wechselrichter ihn nicht, wird er wiederholt und am Gerät gemeldet. Beim Beenden hebt das EMS die Begrenzung auf
(oder setzt die sichere Grenze). Stürzt es ab, bleibt sie bis zum nächsten Neustart des Wechselrichters bestehen.

*Modbus* (nur eine Firmware mit Schreibzugriff): in der OpenDTU unter Einstellungen → Modbus „Leistungsbegrenzung über
Modbus erlauben“ einschalten. Die OpenDTU bietet dann zusätzlich die SunSpec-Modelle 120 und 123 an; das EMS erkennt das
innerhalb einer Minute. Verteilung, Mindestabstand und Wiederholung über Funk übernimmt die Firmware. Meldet sich das EMS
nicht mehr, hebt sie die Begrenzung nach der Rückfallzeit (`revert_timeout_s`, Standard 300 s) selbst auf. Modbus kennt
kein Passwort: Jedes Gerät im Netzwerk könnte begrenzen. Nur einen der beiden Wege zum Regeln verwenden.

### SHRDZM Smartmeter-Modul (Smart Meter des Netzbetreibers)

Das Modul hängt an der Kundenschnittstelle des österreichischen Smart Meters und liefert die Werte über
`http://<IP>/getLastData?user=<Benutzer>&password=<Passwort>` als JSON. Eintrag in der Geräteliste:
**SHRDZM · Smartmeter-Modul (REST)**, Adresse = IP des Moduls, Benutzer und Passwort wie im Webinterface des Moduls
(nicht die Zugangsdaten des Netzbetreibers). Voraussetzung: Der Schlüssel des Netzbetreibers ist im Modul eingetragen
und dort werden Werte angezeigt. Rolle *Netzanschlusspunkt* wählen.

| OBIS | Wert im EMS |
|---|---|
| 1.7.0 − 2.7.0 (ersatzweise 16.7.0) | Netzleistung (positiv = Bezug) |
| 1.8.0 / 2.8.0 | Zählerstand Bezug / Einspeisung (Wh) |
| 32.7.0 / 52.7.0 / 72.7.0 | Spannung L1–L3 |
| 31.7.0 / 51.7.0 / 71.7.0 | Strom L1–L3 |
| 13.7.0 | Leistungsfaktor |
| 3.7.0 / 4.7.0 | Blindleistung Bezug / Lieferung (var) |

Alternativ über **Modbus TCP** (Eintrag *SHRDZM · Smartmeter-Modul (Modbus TCP)*, Port 502, Unit-ID 1; Modbus im
Webinterface des Moduls aktivieren). Holding-Register ab 0: 0 Gültigkeit, 1/3 Bezug/Einspeisung W, 5 Summe W
(vorzeichenbehaftet), 7/9 Zählerstände Wh, 11–16 Spannungen in mV, 17–22 Ströme in mA, 23/25 Blindleistung var –
jeweils 32 Bit, niederwertiges Wort zuerst. Meldet Register 0 „ungültig“, bleiben alle Werte leer.

Welche Kennzahlen vorkommen, hängt vom Zähler ab; fehlende bleiben leer. Smart Meter liefern nur alle paar Sekunden
neue Werte, die Regelung ist damit entsprechend träger als mit einem eigenen Modbus-Zähler.

### Blindleistung und Leistungsfaktor (cos φ)

Beide Werte stehen beim Gerät und als Quelle für Modbus-Server, Loxone und MQTT bereit; aufgezeichnet werden sie, wenn das
beim Gerät unter Sensoren eingeschaltet ist. Das EMS liest sie nur und verstellt am cos φ der Wechselrichter nichts.

* **Vom Gerät gelesen:** SunSpec-Wechselrichter und -Zähler (Fronius u. a.), Siemens PAC2200, Janitza, Eastron, CHINT, Carlo
  Gavazzi, Hager, Phoenix Contact, KDK, TQ/B-control, SHRDZM, smart1, Huawei, SMA, Sungrow, GoodWe ET, Sofar G3, Solis Hybrid,
  Sigenergy, Fox ESS H3 Smart/Pro und Avocado, Growatt TL-X(H), Deye String, SolaX Hybrid ab G4. Kennt ein Gerät die
  Register nicht, bleiben die Felder leer, alles andere läuft weiter.
* **Nur Leistungsfaktor, aus Wirk- und Scheinleistung berechnet:** Solinteg, Fox ESS H1/H3, Growatt Hybrid (SPH),
  Deye Hybrid, Speicher- und Mikrowechselrichter, SolaX G3, X3-MIC G2 und Hybrid G2, Shelly 3EM und
  Zähler, die Spannung, Strom und Leistung je Phase liefern. Die Richtung (induktiv/kapazitiv) ist daraus nicht erkennbar.
* Der Leistungsfaktor ist immer 0…1; die Richtung zeigt das Vorzeichen der Blindleistung, wie es das Gerät meldet. Bei
  sehr kleiner Leistung ist er wenig aussagekräftig.
* Misst der **Netzzähler** Blindleistung, rechnet die Einspeisegrenze in kVA damit statt mit dem angenommenen cos φ.

### smart1 local (Energiemanager, Modbus TCP)

In der smart1-Konfiguration unter System → Kommunikation → Modbus den TCP-Modbus-Server einschalten und
„Auto-Address“ ausführen (Port 502). Das Profil liest die Datenpunkte ab Register 20000 in 100er-Schritten
(Input-Register, Gleitkommazahl): Einspeisung, Bezug, PV gesamt, Lade-/Entladeleistung und SOC der Speicher,
Ohmpilot, Spannungen, Ströme, Leistungen je Phase, Netzfrequenz, Temperaturen u. a. – alle mit Namen und Einheit in
der Geräteansicht (auch als Kachel für die Übersicht wählbar). Das Gerät erscheint als eigene Art
„Energiemanager (Fremd-EMS)“ – es ist kein Wechselrichter, sondern ein zweites EMS, dessen Messwerte übernommen
werden. Mit „Netzanschlusspunkt“ dient seine Netzleistung als Netzmessung des EMS. Für die Anlage zählen PV-Erzeugung, Speicher und SOC;
sind Wechselrichter oder Speicher schon als eigenes Gerät eingebunden, „PV übernehmen“ bzw. „Speicher übernehmen“ auf
0 stellen. Die automatische Suche erkennt das Gerät an seiner Modbus-Kennung. Weicht die Adresszuordnung in der
smart1-Konfiguration ab, das Profil kopieren und die Adressen anpassen. Nur lesen, keine Steuerung.

**Alternativ: smart1 Local API (XML-RPC, Port 20000).** Ohne Modbus-Einrichtung nutzbar (ab smart1-Firmware 1.19,
standardmäßig aktiv). Passwort ist der Unlock Key, falls in der smart1-Konfiguration nicht geändert. Das EMS liest alle
Sensoren, Zähler und Regelungen (`getAllCurrentLinearValues`) und zeigt sie mit ihrem Namen und ihrer Einheit an. PV,
Bezug, Einspeisung, Speicher-Lade-/Entladeleistung und SOC werden über den Namen des Elements zugeordnet (Vorgabe wie
in der Modbus-Liste, z. B. „PV gesamt“, „Bezug“; „-“ = nicht verwenden). Nur lesen.
Zusätzlich (jede Minute): Firmware, Seriennummer, Hardware und Systemstatus (Geräteinfo in der Gerätekarte),
Heute-/30-Tage-/Jahreswerte der Zähler, Schaltzustand und -modus der Regelungen sowie je Wechselrichter AC-/DC-Leistung
und je String Spannung, DC-Leistung und Temperatur aus der PV-Konfiguration. Meldungen – Systemstatus ungleich „info“,
Wechselrichter mit Konfigurationsfehler, Elemente ohne gültigen Wert – erscheinen in der Gerätekarte und als Ereignis
(mit Benachrichtigung); verschwinden sie, wird „behoben“ eingetragen. Aktive **Alarme des smart1** (`getAlertList`, sofern die Firmware den Aufruf kennt) erscheinen ebenso als Meldung „smart1-Alarm: …“.

**Übernahme-Assistent:** In der Gerätekarte „Aus smart1 übernehmen“ liest den smart1 einmal komplett aus und zeigt
Geräteinfo, alle Sensoren/Zähler/Regelungen, die Zählerstände (heute, 30 Tage, Jahr) und die Wechselrichter der
PV-Konfiguration. Für PV, Netz und Speicher wird eine Zuordnung aus den Namen der Elemente vorgeschlagen (prüfen,
bei Bedarf ändern). Je Element lässt sich eine eigene Bezeichnung vergeben und wählen, ob das EMS es aufzeichnet
(Verlauf, Alarme) und auf der Übersicht zeigt. „Übernehmen“ speichert das im Gerät – am smart1 wird nichts verändert.

**smart1-Konfiguration übernehmen:** „smart1-Konfiguration“ in der Gerätekarte liest die komplette Konfiguration über die
Local API (bzw. Geräte → „smart1-Konfiguration …“ mit einer im Konfigurationsprogramm gespeicherten Sicherung `.s1conf`).
Nur lesen – am smart1 wird nichts geändert, Passwörter und Lizenzen werden nicht übernommen. Vorgeschlagen werden:
- **Speicher** mit passendem EMS-Profil (z. B. Fronius → GEN24, M-TEC → Solinteg-Profil) inkl. Kapazität,
  Lade-/Entladeleistung und SOC-Grenzen; zugehörige PV-Wechselrichter werden zusammengeführt
- **PV-Wechselrichter** (Fronius Symo/GEN24) mit Nennleistung und Adresse
- **Zähler** (Siemens PAC2200, Janitza, Eastron …) – misst der Zähler im smart1 Einspeisung/Bezug, wird er
  Netzanschlusspunkt
- **Remote-IO-Geräte** wie Ohmpilot (mit Leistung), my-PV, KEBA, go-e, Shelly
- **Dynamic-Modbus-Geräte** (frei definierte Register) als **eigenes Profil** (Register, Datentyp, Faktor, Einheit);
  eine OpenDTU wird erkannt und bekommt das fertige Profil
- **PV-Felder** als Dachflächen der PV-Prognose (kWp aus den Strings, Neigung, Ausrichtung – bitte prüfen, 0° = Süd)
- **Regelungen**: Handwerte werden als Logik-Baustein „Handwert“ angelegt; für die anderen Regelungstypen zeigt die
  Liste den passenden Baustein unter Regelung → Logik & Regeln
Bereits vorhandene Geräte (gleiche Adresse und gleiches Profil) sind markiert und abgewählt. Neue Geräte starten mit
„nur lesen“. Geräte ohne IP-Adresse in der Konfiguration (RS485, über Seriennummer verbunden) werden aufgeführt und
lassen sich mit dem Geräte-Assistenten suchen.

### Fronius (Symo, GEN24 Plus)

| | Symo / Primo / Eco (Datamanager) | Symo / Primo GEN24 Plus |
|---|---|---|
| Einstellung am Gerät | Datamanager → Modbus: *Datenausgabe über Modbus* = TCP, Port 502, *SunSpec Model Type* = **float**, *Wechselrichter-Steuerung über Modbus* ein | Web-Interface → Kommunikation → Modbus: *Slave als Modbus TCP* ein, Port 502, Zähleradresse 200, *SunSpec Model Type* = **float**, *Wechselrichter-Steuerung* erlauben |
| Eintrag in der Geräteliste | Fronius · Symo / Primo / Eco (Unit-ID = WR-Nummer, meist 1) | Fronius · Symo GEN24 Plus / Primo GEN24 Plus (Unit-ID 1) |
| Smart Meter | Fronius · Smart Meter, Unit-ID **240** | Fronius · Smart Meter, Unit-ID **200** |
| Weitere Smart Meter (Unterzähler am RS485-Bus) | Unit-ID **241, 242 …** | Unit-ID **201, 202 …** |
| Werte | AC-/PV-Leistung, Zählerstand, Ströme, Spannungen, Frequenz, Status, Temperatur (falls geliefert) | dazu Speicherleistung (Modell 160), Ladestand und Ladegrenzen (Modell 124) |
| Steuerung | Leistungsbegrenzung (Modell 123) | Leistungsbegrenzung, Speicher laden/entladen (Modell 124); Laden aus dem Netz nur mit Freigabe im Assistenten |

Im Float-Modus sind nur das Wechselrichter- (111–113) und das Zählermodell (211–213) float, die Modelle 120–124 und
160 bleiben int+SF; beides wird automatisch erkannt. Die automatische Suche ordnet Fronius-Geräte selbst zu.

**Unterzähler:** Weitere Fronius Smart Meter am RS485-Bus des Wechselrichters (z. B. für Stockwerke oder Nebengebäude)
gibt der Wechselrichter über Modbus TCP unter eigenen Unit-IDs weiter. Antwortet an einer Adresse ein Fronius-Gerät,
prüft die Gerätesuche zusätzlich die Unit-IDs 201–209 und 241–249 und meldet jeden gefundenen Zähler einzeln – mit
Seriennummer und, wenn die Solar API des Wechselrichters erreichbar ist, mit dem dort eingestellten Einbauort
(Einspeisepunkt, Verbrauchszweig, Erzeuger, Unterverbraucher). Unterzähler werden als eigene Zähler mit der Rolle
„Unterverteilung“ angelegt und nicht als Netzanschlusspunkt verwendet.

## Installation auf Proxmox (automatisch, mit Menü)

In der **Shell des Proxmox-Hosts** (als root) ausführen:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/gmbh07/ems/main/proxmox/ems-vm.sh)"
```

Das Skript führt durch ein Menü (Standard oder Erweitert: VM-ID, Ubuntu-Version, CPU, RAM, Disk, Netzwerk, VLAN,
feste IP, Benutzer, Port, Demo-Modus …). Es lädt das offizielle Ubuntu-Cloud-Image, prüft die Prüfsumme, legt die VM an
und installiert das EMS per Cloud-Init. Am Ende zeigt es die **Adresse der Weboberfläche** an.
Probelauf ohne Änderungen: `EMS_DRY_RUN=1 bash ems-vm.sh`.

**Danach alles im Browser:** Beim ersten Aufruf legt man das Administrator-Konto an. Danach startet der
**Einrichtungsassistent**: Anlagenname, Zeitzone und Adresse (Standort für die PV-Prognose, Netzbereich für die
Netzentgelte), Geräte, Modulflächen, Energiegemeinschaften (auch EG-Austria / eg.info) und Investitionen – jeder
Schritt lässt sich überspringen, der Assistent ist unter **System → Einrichtung** jederzeit wieder aufrufbar.
Geräte suchen (im Assistenten oder später): unter **Geräte → Gerät hinzufügen** die zu durchsuchenden Netze anhaken (weitere VLANs dort anlegen), suchen, die
gefundenen Geräte anhaken und mit **Ausgewählte hinzufügen** übernehmen – oder Geräte aus der Liste wählen.

**Konsole in Proxmox (xterm.js):** Die VM hat eine serielle Konsole (`serial0`), daher öffnet *VM → Console*
xterm.js. Nach dem Öffnen ggf. einmal **Enter** drücken, dann mit dem Benutzer aus dem Installer anmelden (Standard
`ems`, nicht root). Bleibt das Fenster leer:
1. In der VM per SSH `sudo ems-setup` → **Proxmox-Konsole (xterm.js) einrichten**, danach `sudo reboot`
   (passiert bei jedem EMS-Update auch automatisch).
2. Auf dem Proxmox-Host prüfen, dass die VM `serial0: socket` und `vga: serial0` hat
   (`qm config <ID>`, sonst `qm set <ID> --serial0 socket --vga serial0`). Nach einer Änderung die VM
   **herunterfahren und neu starten** – ein Neustart aus der VM heraus übernimmt neue Hardware nicht.
3. Lieber die grafische Konsole (noVNC)? `qm set <ID> --vga std`, VM aus- und wieder einschalten.

### Manuelle Installation (jedes Ubuntu 22.04/24.04, auch LXC)

```bash
curl -fsSL https://raw.githubusercontent.com/gmbh07/ems/main/deploy/install.sh | sudo bash -s -- --unattended
```

Optionen: `--demo`, `--no-demo`, `--port N`, `--update`, `--status`, `--uninstall [--purge]`.
Wartungsmenü in der VM: `sudo ems-setup` (Update, Demo-Modus, Port, Administrator-Passwort zurücksetzen, Log).

| Pfad | Inhalt |
|---|---|
| `/etc/ems/config.yaml` | Startkonfiguration: nur Port und Datenbankpfad |
| `/var/lib/ems/ems.db` | Geräte, Einstellungen, Benutzer, Statistik (Sicherung unter **System → Datensicherung**) |
| `/var/lib/ems/auto-backups/` | tägliche Sicherungen der Datenbank (die letzten 3), werden nach einem Schaden automatisch eingesetzt |

**Analyse-Export** (System → „Analyse-Export herunterladen“): gzip-komprimierte Kopie der Datenbank zum
Weitergeben, etwa zur Fehlersuche. Energie, Verläufe, Preise, Importe, Gemeinschaften, Gutschriften, Einstellungen und
Geräte bleiben vollständig; Sitzungen werden gelöscht, Passwort-Hashes geleert, Benutzernamen ersetzt und Passwörter,
Tokens, API-Schlüssel, Cookies sowie Zugangs-Benutzer und -E-Mails entfernt. Die wirksame Konfiguration (ohne
Geheimnisse) steht in der Tabelle `export_info`. „ohne Verläufe“ lässt die 5-Minuten-Werte weg und ist deutlich
kleiner. Die normale Datensicherung enthält dagegen auch die Zugangsdaten und gehört nicht weitergegeben.

Ältere Installationen (0.1) werden beim Update übernommen: Geräte und Einstellungen aus `config.yaml` landen
beim ersten Start in der Datenbank.

## Update

**In der Oberfläche:** **System → Update** (eigener Unterpunkt neben *Allgemein* und *Farben*): „Nach Updates suchen“ zeigt den neuesten Stand im Repository,
„Jetzt aktualisieren“ öffnet ein Fenster mit allen Änderungen, die installiert werden, und startet das Update.
Das Fenster zeigt den Fortschritt und danach das Ergebnis mit der Liste der Änderungen (bei einer Rückkehr: welche
Änderungen entfallen). Es bleibt auch über den Neustart des EMS offen, bis es geschlossen wird – so lässt sich das
Update in Ruhe prüfen. Wurde das Update aus einer älteren Oberfläche gestartet, erscheint das Ergebnis beim nächsten
Aufruf (innerhalb einer Stunde). Das EMS ist dabei 1–3 Minuten nicht erreichbar (die Geräte regeln währenddessen
selbst), das Protokoll erscheint direkt auf der Seite, danach lädt die Seite neu. Einstellungen, Geräte und Statistik
bleiben erhalten.

Technisch legt das EMS (ohne Root-Rechte) nur `/var/lib/ems/update-request` an; die systemd-Einheit
`ems-update.path` startet daraufhin `ems-update.service`, das `deploy/update.sh` als root ausführt (neuesten Stand
holen, Installer starten). Protokoll: `/var/lib/ems/update.log`.

**Frühere Version wiederherstellen:** Macht ein Update Probleme, lässt sich unter **System → Update → „Frühere Version
wiederherstellen“** ein älterer Stand installieren – entweder ein zuvor installierter (aus dem Verlauf) oder ein
beliebiger älterer Stand aus dem Repository. Vor jedem Update und jeder Rückkehr
- sichert `update.sh` die Datenbank nach `/var/lib/ems/backups/` (die 5 neuesten bleiben erhalten) und
- merkt sich den bisherigen Stand in `/var/lib/ems/update-history.json`.

Optional lässt sich bei der Rückkehr auch die Datenbank auf die Sicherung vor dem damaligen Update zurücksetzen – nur
nötig, wenn ein Update Daten oder Einstellungen beschädigt hat; Messwerte und Änderungen seit der Sicherung gehen dabei
verloren. „Jetzt aktualisieren“ führt jederzeit wieder auf den neuesten Stand. Hinweis: Stände vor Einführung dieser
Funktion haben selbst noch keine Rückkehr-Funktion in der Oberfläche; von dort geht es mit „Jetzt aktualisieren“ zurück.

**Auf der Konsole:** `sudo ems-setup` → „Aktualisieren“, oder ohne Menü
`curl -fsSL https://raw.githubusercontent.com/gmbh07/ems/main/deploy/install.sh | sudo bash -s -- --update --unattended`.
Installationen vor dieser Version einmalig so aktualisieren – danach steht der Knopf in der Oberfläche bereit.

## Sicherheit

Das EMS ist für das Heimnetz gedacht. **Nicht per Portfreigabe ins Internet stellen**, für unterwegs ein VPN verwenden
(z. B. WireGuard).

| Schutz | Wirkung |
|---|---|
| Anmeldung | Passwörter als scrypt-Hash. Nach 5 Fehlversuchen wächst die Wartezeit je Gegenstelle von 5 Sekunden bis 15 Minuten. Dazu kommt eine Meldung in den Ereignissen. Bestehende Anmeldungen laufen weiter. |
| Fremde Webseiten | Schreiben nur mit eigener Kopfzeile, strenge Content-Security-Policy, kein Einbetten in fremde Seiten, OCPP lehnt Verbindungen fremder Webseiten ab |
| Fremder Rechnername | Unter einem Internet-Namen gehen Ersteinrichtung, Anmeldung ohne Passwort und offene Metriken nicht (Schutz vor DNS-Rebinding). IP-Adresse, `ems`, `ems.local`, `ems.fritz.box` usw. funktionieren immer. |
| Eingaben aus dem Netzwerk | Begrenzte Anfragegröße (ohne Anmeldung 64 KB), begrenzte Zahl unbekannter OCPP-Ladepunkte und Modbus-Verbindungen, keine ungültigen Zahlen (NaN, unendlich) in Vorgaben |
| Rechte | Alle Datenabfragen prüfen die Berechtigung im Server. Mailserver, Benutzer, API-Keys und Datensicherung sind dem Administrator vorbehalten. |
| Betrieb | Der Dienst läuft als Benutzer `ems` ohne Root-Rechte und kann das eigene Programm nicht ändern (es gehört root). |
| Update | „Zurückkehren“ nimmt nur Versionen an, die wirklich zum Zweig dieses Projekts gehören. Das Update-Skript prüft das zusätzlich selbst. |

### HTTPS (System → HTTPS)

Einschalten genügt, das EMS erstellt sein Zertifikat selbst und erneuert es automatisch, auch wenn sich seine IP-Adresse ändert.

1. **HTTPS einschalten** und speichern. Die Oberfläche läuft dann zusätzlich unter `https://<IP-Adresse>/` (Port 443, änderbar).
2. **Zertifikat herunterladen** und einmal auf jedem Handy und PC installieren. Eine Anleitung je Gerät steht auf der Seite.
   Ohne diesen Schritt warnt der Browser, verschlüsselt ist die Verbindung trotzdem.
3. Über `https://` öffnen, anmelden und dort **Oberfläche nur noch über HTTPS** einschalten. Der Schalter erscheint nur auf
   einer HTTPS-Seite, damit sich niemand aussperrt.

- **HTTP bleibt für Geräte und Programme in Betrieb:** Wallboxen (OCPP), Loxone, Home Assistant, API-Keys und Metriken brauchen
  keine Umstellung. OCPP geht auch über `wss://`.
- **Das Stammzertifikat gilt nur im Heimnetz** (private IP-Adressen, `.local`, `.lan`, `.fritz.box` usw. und die Namen aus
  `trusted_hosts`). Für andere Webseiten nehmen Browser es nicht an, auch wenn jemand den Schlüssel stiehlt. Es liegt in
  `/var/lib/ems/tls` und ist nicht in der Datensicherung.
- **Läuft HTTPS nicht** (z. B. Port belegt), ist die Oberfläche wieder über HTTP erreichbar und es gibt eine Meldung in den
  Ereignissen.
- **Notausstieg am Gerät:** `sudo ems-setup` → „HTTPS ein-/ausschalten“.

### Eigener Name und Reverse-Proxy

Eigener Name hinter einem Reverse-Proxy, in `/etc/ems/config.yaml`:

```yaml
api:
  trusted_hosts: [ems.example.org]
```

### Was das EMS nicht verhindern kann

- Modbus kennt kein Passwort. Wer im selben Netz ist, kann Geräte direkt ansprechen, auch am EMS vorbei. Wechselrichter,
  Speicher und Wallboxen gehören deshalb in ein eigenes Netz (VLAN) ohne Gäste und ohne Internet. Schreiben über den
  Modbus-Server des EMS nur freigeben, wenn es gebraucht wird.
- Ohne HTTPS geht das Passwort unverschlüsselt durchs Heimnetz. Geräte und Programme sprechen auch danach über HTTP mit dem EMS.
- Updates kommen aus diesem GitHub-Projekt. Das Konto dort braucht ein starkes Passwort und eine Zwei-Faktor-Anmeldung.
- OCPP-Wallboxen ohne Passwort kann ein Gerät im selben Netz nachahmen. In den Geräteeinstellungen ein Passwort setzen,
  wenn die Wallbox das unterstützt.

## Demo-Modus

Ein eingebauter Simulator stellt eine Beispielanlage bereit: 10-kW-PV-WR (SunSpec), Hybrid-WR mit 10-kWh-Speicher,
Netzzähler, Unterverteilung „Garage“ (PAC2200-Registerlayout, Grenze 25 A), Wallbox mit Phasenumschaltung und
Heizstab (Ohmpilot-Registerlayout). Ein- und ausschalten unter **System → Demo-Modus**. Beim Ausschalten werden die
Demo-Geräte und die im Demo-Modus aufgezeichneten Werte gelöscht.

## Inbetriebnahme – wichtig

**Eingaben sind gesperrt:** Gespeicherte Einstellungen, Tarife, Investitionen, Gemeinschaften usw. stehen schreibgeschützt
da, damit nichts versehentlich verändert wird. „✎ Ändern“ rechts neben der Überschrift gibt die Karte frei; nach „Speichern“ oder „Verwerfen“ ist sie
wieder gesperrt („🔒 Sperren“ sperrt ohne Änderung). Listen (Investitionen, Tarife, Energiegemeinschaften) sperren je
Zeile: neue Einträge gehen jederzeit, ✎ gibt eine einzelne gespeicherte Zeile frei, geänderte Zeilen bleiben bis zum
Speichern offen. Reine Aktionen wie „jetzt
abrufen“ bleiben auch gesperrt bedienbar, ebenso Schalter für den laufenden Betrieb (Lademodus, Betriebsart).

1. **Erst nur lesen**: Regelung bleibt aus (**Regelung → PV-Begrenzung / Speicher: Betriebsart „Aus“**). In der Geräteübersicht prüfen, ob alle
   Werte plausibel sind und die Vorzeichen stimmen (Netz: + Bezug, Speicher: + Laden). Falls nicht, beim Zähler
   „Vorzeichen umdrehen“ wählen. Geräte mit noch nicht am echten Gerät geprüftem Profil zeigen einen Hinweis;
   stimmen die Werte, mit **„Werte stimmen – bestätigen“** quittieren (gilt je Gerät, bis das Profil gewechselt wird).
2. **Netzanschlusspunkt**: Für Einspeisebegrenzung, Eigenverbrauch und Überschussladen braucht es einen Zähler mit
   Einbauort „Netzanschlusspunkt“. Das kann auch der Zähler eines Hybrid-WR sein.
3. **Steuerung am Gerät freischalten**:
   - Fronius: Modbus TCP und „Wechselrichter-Steuerung über Modbus“ aktivieren.
   - SMA: Netzsystemdienste auf „Wirkleistungsvorgabe über Kommunikation“ stellen.
   - Huawei: Zugriff „uneingeschränkt“ einstellen.
   - Solinteg: per LAN mit Unit-ID 255; über RS485 einen Modbus-TCP-Gateway (9600 8N1) mit der Display-Adresse. Bei Batterievorgabe schaltet das EMS in den Modus „EMS Batteriesteuerung“ und beim Beenden zurück auf „General“.
   - Alfen: Active Load Balancing auf „Energy Management System“ stellen.
4. **Konflikte vermeiden**: Herstellereigene Überschussregelungen abschalten oder nur als Rückfallebene nutzen
   (Ohmpilot-Regelung im Fronius-WR, Einspeisebegrenzung im WR, Lastmanagement der Wallbox).

## Regelung im Detail

**Ausgefallene Geräte:** Antwortet ein Gerät dreimal hintereinander nicht (längstens rund 12 s), gilt es als offline. Es
wird im Hintergrund alle 5–15 s neu versucht und hält die übrige Regelung nicht auf. Ist es zurück, schreibt das EMS die
aktuelle Vorgabe erneut. Lehnt ein Gerät Vorgaben dreimal hintereinander ab, folgt der nächste Versuch nach 10 s.

**Ausfall des Netzzählers:** Getrennt für PV (Betriebsart Einspeisebegrenzung) und Speicher (Eigenverbrauch) einstellbar:

| | Nach der Wartezeit | Standard |
|---|---|---|
| PV | sichere Grenze setzen oder letzten Wert halten | sofort die sichere Grenze (leer = Einspeisegrenze) |
| Speicher | Ersatzwert (+ laden / − entladen) oder letzten Wert halten | sofort 0 W |

In der Wartezeit bleibt der letzte Wert bestehen. Sie beginnt, sobald der Zähler als offline gilt. Ohne letzten Wert (z. B.
nach einem Neustart) gilt sofort der sichere Wert. Eine Netzbetreibervorgabe wartet nie. Verlangt das NAK eine
Einspeisebegrenzung, gehören PV auf „Sichere Grenze“ und die Wartezeit auf 0 s – die NAK-Prüfung weist darauf hin.
Verbraucher im Überschussmodus schalten wie bisher sofort ab.

**Stromausfall mit Inselbetrieb (Notstrom):** Das EMS erkennt ihn an der Meldung des Wechselrichters (Solinteg) oder an
einer Frequenz von 52–57 Hz (Fronius GEN24 arbeitet im Notstrombetrieb laut Anleitung mit 53 Hz). Ein Wechselrichter
im Inselbetrieb kann nicht einspeisen: PV-Begrenzung und Speichervorgabe werden für ihn freigegeben, damit er
das Haus selbst versorgt; Überschussladen ist aus, und eine Meldung nennt den Wechselrichter, der tatsächlich Leistung abgibt (ein zweiter im selben
Notstromkreis misst die 53 Hz nur mit). Nur eine *Erzeugungs*grenze des Netzbetreibers
gilt weiter. Wallboxen und Heizstäbe mit freigegebener Regelung werden abgeschaltet, auch in „Sofort“, „Min+PV“ und „Ein“
(abschaltbar unter Regelung → Übersicht → Anlage); nach der Rückkehr des Netzes gelten wieder ihre Betriebsarten. Schalter und
Wärmepumpen in „Ein“ laufen weiter. EMS, Netzwerk und Gateways
müssen aus dem Notstromkreis versorgt sein – sonst bleibt je nach Gerät die letzte Vorgabe stehen.

**Abstände:** Gelesen wird im Regelintervall (Standard 2 s). Geschrieben wird nur bei einer Änderung – Leistungen ab dem
Totband (PV und Speicher 50 W, Heizstab 20 W), Ladestrom, Ein/Aus und Betriebsarten immer – und zur Wiederholung, wenn
das Gerät eine Zeitüberwachung hat. Zwischen zwei Befehlen liegt ein Mindestabstand: Wallboxen 5 s, KEBA P40 5,5 s
(Hersteller: über 5 s), OCPP 10 s; beim Gerät mit „Mindestabstand Regelbefehle“ änderbar. Abschalten, Freigeben, das
Absenken einer Leistung und das Drosseln durch Lastmanagement, Bezugsgrenze oder Netzbetreiber warten nicht darauf. Eine kürzere
Wiederholzeit des Geräts geht vor.

**Speicher mit Betriebsarten-Steuerung** kennen nur Betriebsarten statt Watt-Vorgaben (Normal, Entladen sperren,
Laden aus dem Netz, teils Entladen). Das EMS nutzt sie so: Bei *Eigenverbrauch* regelt der Wechselrichter selbst;
das EMS sperrt nur das Entladen, wenn das Auto nicht aus dem Hausspeicher geladen werden soll. Bei *fester* oder
*externer* Vorgabe gilt: positiv = Laden aus dem Netz, 0 = halten, negativ = Entladen (falls das Gerät es kann,
sonst Normalbetrieb). Mindest- und Höchst-SOC werden beachtet. Bei diesen Registerkarten wirkt die Leistungsbegrenzung
auf die Einspeisung.

**Überschuss** für Wallboxen, Heizstäbe und Schalter =
Einspeisung + aktuelle Leistung der steuerbaren Verbraucher + Ladeleistung des Speichers (ab `priority_soc`)
+ abgeregelte PV-Leistung (nur bei Einspeisebegrenzung, eine feste Grenze gibt nicht mehr her) − **Regel-Offset**. Verteilt wird nach Priorität (höher zuerst).

**Wallboxen (Regelung → Wallboxen):** Alle Wallboxen auf einer Seite – Leistung, geplante Leistung, erkanntes Fahrzeug,
Lademodus per Klick, Einstellungen (Strom, Phasen, Priorität, Start/Stopp-Schwellen und -Verzögerungen), Freigabe der
Regelung und Lastmanagement.

**Mehrere Wallboxen:** Pflichtanteile kommen immer zuerst (Sofort = Höchststrom, Min+PV = Mindeststrom, nur mit
angestecktem Fahrzeug). Den restlichen Überschuss bekommt die Wallbox mit der höchsten Priorität bis zu ihrem
Höchststrom, erst dann die nächste. **Gleiche Priorität = gleichmäßig teilen:** Laden mehrere Fahrzeuge mit gleicher
Priorität (PV oder Min+PV), bekommt jedes zuerst seinen Mindestanteil und der Rest wird gleich aufgeteilt; wer den
Höchststrom erreicht oder noch auf den Start wartet, gibt den Rest an die anderen ab. Reicht der Überschuss nicht für
alle, laden so viele wie möglich – bereits ladende behalten Vorrang, sonst die zuerst angelegte. Beispiel: 11 kW
Überschuss, zwei Autos mit gleicher Priorität → je 8 A dreiphasig. Beim Lastmanagement wird umgekehrt zuerst die
niedrigste Priorität gedrosselt (bis zum Mindeststrom) und dann abgeschaltet.

**Lastmanagement – Min/Max je Tag:** Unter jeder Grenze (Strom höchste Phase, Leistung) stehen Minimum und Maximum des
heutigen Tages mit Uhrzeit des Höchstwerts; „Tageswerte“ zeigt die letzten 31 Tage, Überschreitungen der Grenze sind
rot. Aufgezeichnet werden dafür bei Zählern die Ströme und Leistungen je Phase sowie der höchste Phasenstrom, bei
Hybrid-Wechselrichtern die Speicher- und Netzleistung je Gerät – im Verlauf mit Minimum und Maximum je 5 Minuten,
z. B. um kurze Netzbezugsspitzen eines Speichers zu finden.

### Fahrzeuge & Ladekarten (Geräte → Fahrzeuge & Ladekarten)

- **Fahrzeugprofile:** Name, Kennzeichen, Akkukapazität und wie geladen wird: Lademodus, Priorität, Mindest- und
  Höchststrom, Phasen, **Mindest-SOC** (bis dahin sofort laden) und **Ziel-SOC** (dann Stopp). Leere Felder
  übernehmen die Einstellung der Wallbox. Das Profil gilt, solange das Fahrzeug an einer Wallbox erkannt ist; die
  Priorität wirkt wie oben beschrieben (gleiche Priorität = gleichmäßig teilen).
- **Erkennung:** über die Kennung, mit der an der Wallbox gestartet wurde: Ladekarte (RFID-UID), Autocharge-Kennung
  (`VID:…`, wenn die Wallbox sie durchreicht) oder Vertrags-ID (eMAID) bei Plug & Charge. Ohne Kennung lässt sich
  das Fahrzeug je Wallbox von Hand zuweisen; das gilt bis zum Abstecken.
- **Ladekarten/Kennungen:** erlauben, sperren, befristen, einem Fahrzeug zuordnen. Freigabe „Jede Karte darf laden“
  oder „Nur bekannte Karten“ (dann startet das EMS auch keine Ladung mehr selbst). Unbekannte Karten werden gemerkt
  und lassen sich mit einem Klick übernehmen. Die Prüfung läuft über OCPP (`Authorize`, `StartTransaction`,
  `TransactionEvent`); Wallboxen mit eigener Kartenliste (Modbus/HTTP) prüfen selbst.
- **Ladevorgänge:** jede Ladung an jeder Wallbox mit Dauer, Energie, PV-Anteil, Kosten (Netzbezug zum Bezugspreis,
  PV zum entgangenen Einspeisetarif; Tarife der Wirtschaftlichkeit; Energiegemeinschaften zählen beim Netzbezug mit ihrem
  Anteil am Bezug des Monats, PV-Überschuss immer nur mit dem Einspeisetarif; auch rückwirkend, wenn Tarif, Abrechnung oder Gutschrift erst später eingetragen werden), SOC Beginn/Ende, Kennung und Stoppgrund. Filter nach Zeitraum und Fahrzeug,
  Summen je Fahrzeug, **CSV-Export** (z. B. für die Abrechnung eines Dienstwagens).

**ISO 15118 – was das EMS liest:** Bei OCPP 2.0.1 meldet die Wallbox die Ladewünsche des Fahrzeugs
(`NotifyEVChargingNeeds`): Energiebedarf, Abfahrtszeit, SOC, Akkukapazität, minimaler/maximaler Strom, maximale
Spannung und Leistung, Ladeart (AC/DC). Das EMS speichert sie als Messwerte der Wallbox (sichtbar in der
Geräteansicht und unter Fahrzeuge & Ladekarten). Bei OCPP 1.6 kommen Plug-&-Charge-Nachrichten über `DataTransfer`
(`org.openchargealliance.iso15118pnc`); die eMAID wird wie eine Ladekarte geprüft. Alle weiteren Messgrößen der
Wallbox (Angebotene Leistung, Rückspeisung, Frequenz, Leistungsfaktor, Temperatur, SoC, je Phase …) werden ebenfalls
übernommen, dazu Hersteller, Modell, Seriennummer, Firmware und Fehlercodes.

**Grenze Plug & Charge:** Vollständiges Plug & Charge braucht Vertragszertifikate aus einer V2G-PKI (Mobilitätsanbieter,
Zertifikatsdienst). Das EMS stellt keine Zertifikate aus und beantwortet entsprechende Anfragen mit „abgelehnt“. Ist
das Vertragszertifikat bereits im Fahrzeug installiert und prüft die Wallbox es selbst, erkennt das EMS das Fahrzeug
an der gemeldeten eMAID.

**Ablauf bei PV-Überschuss** (Regelung → Übersicht → Anlage):

| Phase | Bedingung | Verhalten |
|---|---|---|
| 1 · Speicher zuerst | SOC unter „Speicher zuerst laden bis SOC“ | Der Speicher lädt allen Überschuss. Geregelt wird auf den **Regelpunkt** von 20 W Einspeisung (einstellbar 10–30 W), damit kein Netzbezug entsteht. Verbraucher bekommen nur, was der Speicher nicht mehr aufnehmen kann (Ladelimit). Kein Offset. |
| 2 · Verbraucher | SOC erreicht; zurück in Phase 1 erst unter SOC − Hysterese (2 %) | Der Regel-Offset wird aktiv, die Verbraucher bekommen den Überschuss nach Priorität: Wallbox (5, mit 1p/3p-Umschaltung) vor Heizstab (3) vor Schaltern (1). Den Rest lädt weiter der Speicher. |

**Regel-Offset (Mindesteinspeisung, ab Phase 2):** Unter Regelung → Übersicht → Anlage für alle Verbraucher oder je Heizstab einstellbar.
Beispiel 1000 W: Bei 2500 W Überschuss gehen weiter 1000 W ins Netz, der Heizstab bekommt 1500 W. Der globale
Offset gilt auch für den Hausspeicher im Eigenverbrauch. Der Speicher lädt dann nur den Überschuss über dem Offset
und wird dafür nicht entladen.

**Feinregelung stufenloser Heizstäbe** (Ohmpilot, AC•THOR):

| Einstellung | Wirkung |
|---|---|
| Totband (Standard 20 W, vorher fest 50 W) | Eine neue Vorgabe wird erst gesendet, wenn sie um mehr als diesen Wert von der zuletzt gesendeten abweicht. So wird der Heizstab nicht bei jedem kleinen Rauschen der Messung neu verstellt. |
| Regelschritt | Die Vorgabe wird auf diese Schrittweite gerundet, z. B. 10 W. |
| Regelgeschwindigkeit (0,05–1) | Je Regelzyklus wird nur dieser Anteil der Abweichung ausgeglichen. Kleinere Werte regeln ruhiger, z. B. bei träger Leistungsmessung. |

| Wallbox-Modus | Verhalten |
|---|---|
| Aus | lädt nicht |
| PV | startet, wenn der Überschuss für den Mindeststrom reicht (nach Startverzögerung), regelt den Strom nach und stoppt nach der Stoppverzögerung |
| Min+PV | lädt immer mit Mindeststrom, bei Überschuss mehr |
| Sofort | lädt mit Maximalstrom |

**Wärmepumpe (SG-Ready):** Zustand 1 Sperre, 2 Normal, 3 Einschaltempfehlung, 4 Anlaufbefehl. In der Betriebsart
PV gibt das EMS ab „Einschaltempfehlung ab Überschuss“ Zustand 3 und ab „Anlaufbefehl ab Überschuss“ Zustand 4.
Jeder Zustand gilt mindestens „Mindestdauer je Zustand“ (Standard 600 s), damit der Verdichter nicht taktet.

**Schwellwert-Schalter:** Schaltet nach Speicher-SOC, PV-Überschuss, Einspeisung, Netzbezug oder PV-Leistung ein
(„Einschalten ab“) und erst unter „Ausschalten unter“ wieder aus.

**Netzdienliches Laden** (Regelung → Speicher): Bis zur eingestellten Uhrzeit (z. B. 11:00) lädt der
Speicher nur, was über der eingestellten Einspeisung liegt (z. B. 70-%-Grenze); der Rest geht ins Netz bzw. an die
Verbraucher. Unter „nur verzögern ab SOC“ wird sofort geladen.

**Dynamischer Tarif:** Mit aWATTar (Börsenpreis, ohne Aufschläge) lädt der Speicher in den N günstigsten Stunden
der nächsten 24 h oder unter einer Preisgrenze mit der eingestellten Leistung aus dem Netz bis zum Ziel-SOC.
Mit festen Niedertarifzeiten (z. B. `22:00-06:00`) wird in diesen Zeiten geladen. Der aktuelle Preis erscheint
als Kachel auf der Übersicht. Die aWATTar-Abfrage ist ohne Live-Test umgesetzt (Format nach öffentlicher API-Doku).

**Neue Geräte starten als „Nur Monitoring“:** Jedes neu hinzugefügte Gerät (auch aus der Suche, der
smart1-Konfiguration oder als Ersatz für ein altes) wird zuerst nur gelesen und aufgezeichnet. Es zählt nicht im
Energiefluss und wird nicht geregelt – so lassen sich Werte und Verbindung in Ruhe prüfen. Danach unter Geräte:
1. **„In Energiefluss aufnehmen“** – die Werte zählen in Übersicht, Statistik und Regelung,
2. **„Regelung freigeben“** – erst jetzt gibt das EMS dem Gerät etwas vor („Regelung sperren“ nimmt es sofort zurück).

**Pflichtfelder:** Was die Regelung braucht und das Gerät nicht selbst meldet, ist beim Anlegen und Bearbeiten als
„Pflichtfeld“ markiert: bei steuerbaren Speichern die max. Lade- und Entladeleistung, bei begrenzbaren Wechselrichtern die
Nennleistung, bei Heizstäben die maximale Leistung sowie einzelne Optionen je Profil. Fehlt etwas, lässt sich das Gerät
anlegen und lesen, die Regelung aber nicht freigeben. Geräte, deren Regelung schon freigegeben war, laufen weiter; unter
Geräte erscheint ein Hinweis auf die fehlenden Angaben. Eigene Profile: `required: true` bei einem Eintrag unter `params`.

Beim Ersetzen fehlen die Werte des alten Geräts im Energiefluss, bis das neue aufgenommen ist (z. B. Netzzähler).
Bestehende Geräte, die Demo-Geräte und Geräte aus einer `config.yaml` beim ersten Start behalten ihre Einstellung.

**Übersicht (neue Ansicht):** Drei Bilder zur Wahl, je Benutzer gespeichert (`PUT /api/auth/design {picture: haus|strom|schiene}`):
*Haus* (gezeichnete Anlage mit Erdkabeln, Himmel nach Uhrzeit), *Energiestrom* (Bänder von den Quellen zu den Verbrauchern;
Zuordnung gerechnet: Sonne, dann Speicher, dann Netz) und *Stromschiene*, ein Einlinienschema mit Kupferschiene – oben PV, Netz und Speicher, unten die Verbraucher mit ihrer
Betriebsart. Leitungsbreite = Leistung, Pfeil = Richtung, Klick auf ein Symbol zeigt Geräte und Messwerte. Darunter Grenzen und
Autarkie sowie das Tagesbild mit Erzeugung, Prognose und Verbrauch. Unten im Menü wechselt jeder Benutzer zur **klassischen Ansicht**
und zurück (`PUT /api/auth/design {design: neu|klassisch}`). Der Stand vor dem Umbau liegt im Branch `design-klassisch`.

**Energiefluss der klassischen Ansicht:** Sternansicht mit den Gruppen PV, Netz, Speicher, Wallboxen, Heizung und
Verbraucher. Die Punkte auf der Linie laufen in Flussrichtung, bei mehr Leistung schneller. Grüner Ring: Erzeugung,
Einspeisung, Laden; oranger Ring: Verbrauch, Netzbezug, Entladen; grau: Ruhe. Ein doppelter Kreis steht für mehrere Geräte.
- **Klick auf eine Gruppe** zeigt ihre Geräte einzeln mit Leistung (z. B. jeden Wechselrichter), **Klick auf ein
  Gerät** alle Messwerte. „‹ Zurück“ führt zur Gesamtansicht. Ab sieben Geräten erscheint eine Liste.
- Liefert ein anderer Energiemanager nur eine Summe, werden die darin enthaltenen Wechselrichter mit „Nur Monitoring“
  einzeln gezeigt, der Rest als „(übrige)“. Passen die Einzelwerte nicht zur Summe, bleibt es bei der Summe.
- Zähler mit der Rolle „Unterverteilung“ oder „Einzelverbraucher“ erscheinen unter Verbraucher, abzüglich der Geräte,
  die dahinter schon einzeln gemessen werden. Was übrig bleibt, steht als „Übriger Verbrauch“.

**Geräte → Zuordnung:** Hier steht gesammelt, welcher Datenpunkt zu welcher Funktion gehört.
- **Netzanschluss, PV-Erzeugung, Speicher, Verbraucher:** Das Häkchen bestimmt, ob ein Gerät für diese Funktion zählt. Ist es
  nirgends angehakt, steht das Gerät auf „Nur Monitoring“. Ein Fremd-EMS kann so z. B. nur für den Speicher zählen.
- **Datenpunkt:** „Automatisch“ nimmt den Wert des Geräteprofils. Stattdessen lässt sich jeder Datenpunkt desselben Geräts wählen,
  bei Netz und Speicher mit einem zweiten zum Abziehen (Bezug − Einspeisung, Laden − Entladen). kW und MW werden umgerechnet.
  Liefert ein gewählter Datenpunkt nichts, bleibt der Wert leer, es gibt keinen stillen Ersatz.
- Außerdem: Vorzeichen, Einbauort und übergeordneter Zähler, „Nicht in dieser Summe enthalten“, Aufzeichnung und Kacheln je
  Datenpunkt sowie die Zähler des smart1-Portals für die Energiestatistik.
- Bei einem anderen Geräteprofil oder Ersatzgerät werden die gewählten Datenpunkte zurückgesetzt, weil sie dort anders heißen.

**Funktion im EMS – Energiefluss oder nur Monitoring:** Jedes Gerät hat eine Funktion (Geräte → Karte bzw.
Geräte → Zuordnung):
- **Energiefluss**: Die Werte zählen in den Anlagenwerten – Übersicht, Energiestatistik,
  Wirtschaftlichkeit, Regelung und Logik-Bausteine mit Anlagenwerten. Steuerbare Geräte können geregelt werden.
- **Nur Monitoring** (Standard bei neuen Geräten): Das Gerät wird gelesen und aufgezeichnet (Geräteseite, Verlauf, eigene Energiezähler,
  Modbus-Server, Prüfprotokoll), zählt aber nirgends mit und bekommt keine Vorgaben.

Typischer Fall: Ein anderer Energiemanager (z. B. smart1) liefert bereits die Gesamterzeugung, und dieselben
Wechselrichter sind zusätzlich direkt eingebunden. Dann entweder die Wechselrichter auf „Nur Monitoring“ stellen
oder beim anderen Energiemanager bzw. Hybrid-Wechselrichter unter Geräte → Zuordnung das Häkchen bei PV-Erzeugung entfernen
(Netz und Speicher zählen weiter). Erkennt das EMS eine mögliche Doppelzählung, weist es auf der Übersicht und
unter Geräte darauf hin.

Fehlt ein Wechselrichter in der PV-Summe des anderen Energiemanagers, wird der Hausverbrauch zu niedrig. Dann den
Wechselrichter als eigenes Gerät in den Energiefluss aufnehmen und beim Energiemanager unter Geräte → Zuordnung
**„Nicht in dieser Summe enthalten“** ankreuzen: Er zählt zusätzlich, ohne Warnung vor Doppelzählung.
Steht er noch auf „Nur Monitoring“, meldet das EMS die fehlende Erzeugung. Beim Ersetzen des Wechselrichters geht die
Zuordnung auf das neue Gerät über.

**Strompreise, Kosten und Ersparnis** (Wirtschaftlichkeit → Strompreise & Tarife): Bezugs- und Einspeisepreis je als
- fester Preis (ct/kWh brutto),
- **Link zur Tarifseite**, z. B. eines Floater-Tarifs mit monatlichem Preis: Das EMS ruft die Seite alle N Stunden ab
  und nimmt den ersten Preis in ct/kWh bzw. €/kWh, optional nach einem Suchtext (z. B. „Energiepreis“). Für
  JSON-Adressen `json:pfad.zum.wert`, für Sonderfälle ein regulärer Ausdruck.
  **Mehrere Tarife auf einer Seite:** „Preise auf der Seite anzeigen und auswählen“ listet alle gefundenen Preise mit
  Tarifname und Beschriftung; den eigenen Tarif anklicken und speichern. Das EMS merkt sich Tarifname und
  Beschriftung (nicht nur die Position) und findet den Preis so auch nach dem monatlichen Wechsel wieder.
  Verschwindet der Tarif von der Seite, meldet es einen Fehler statt einen falschen Preis zu nehmen.
  Erkannt werden Preise mit „/kWh“ sowie „Cent“-Angaben mit kWh-Beschriftung davor („Energiepreis pro kWh 33,77
  Cent“); Beträge pro Monat/Tag werden übergangen. Bei Preistabellen steht die Spalte (z. B. „exkl./inkl. 20% USt.“)
  in Klammern. Enthält die Seite ein Preisdiagramm (Monatswerte), erscheint es als „Preisverlauf“: Damit werden alle
  Monatswerte übernommen, jeder gilt ab seinem Monatsersten – auch rückwirkend für vergangene Monate.
  Faktor (z. B. 1,2 für USt.) und Aufschlag (Netzentgelte, Abgaben) werden dazugerechnet.
  *Beispiel SteirerStrom Flex:* unter „SteirerStrom Flex“ den „Energiepreis pro kWh“ (inkl. USt.) oder den
  „Preisverlauf (flex)“ wählen. Das ist nur der Energiepreis; Netzkosten und Abgaben je kWh als Aufschlag eintragen,
  die Grundpauschale (€/Monat) ist nicht enthalten,
- Börsenpreis je Stunde (aWATTar) mit Faktor und Aufschlag.

Jeder Preis wird mit dem Tag gespeichert, ab dem er gilt; vergangene Tage behalten ihren Preis, auch wenn der Link
später nicht erreichbar ist. Fehlende Monate lassen sich unter „Preisverlauf“ nachtragen. Die Energie-Seite zeigt
für jeden Zeitraum Stromkosten, Einspeiseerlös, Ersparnis durch Eigenverbrauch und den Vorteil gegenüber „ohne Anlage“.
Gerechnet wird dort mit denselben Tarifen wie in der Wirtschaftlichkeit (Bezugstarif, OeMAG-Gutschrift bzw. Einspeisetarif des
jeweiligen Monats; ohne Bezugstarif gelten die Strompreise). Unter den Beträgen stehen der Durchschnittspreis und die Herkunft
der Vergütung. In der Monats- und Jahresansicht sind Energiegemeinschaften eingerechnet (Einspeisung, Bezug und Ersparnis bei den
Netzentgelten) und werden rückwirkend korrigiert, sobald Werte oder Gutschrift eintreffen; fehlende Monate werden genannt. Tag
und Woche rechnen nur mit den Tarifen, weil die Gemeinschaften ihre Werte je Monat liefern.

**Wirtschaftlichkeit** (eigene Seite mit Unterpunkten): *Übersicht* (Amortisation, Rendite, aktueller Bezugspreis aufgeteilt in Energiepreis + Netzentgelte & Abgaben
mit Netznutzung, Netzverlust und Abgaben laut Wirtschaftlichkeit → Netzentgelte, Verlauf, Netzentgelte
der letzten 6 Monate mit Diagramm, Tabelle je Jahr), *Investitionen* (Investitionen, laufende Kosten, Annahmen), *Strompreise & Tarife* (laufende
Strompreise, Einspeise- und Stromtarife mit Zeitraum, Lastprofil), *Einspeisevergütung* (Online-Abruf, OeMAG-Gutschriften, Vergütung je Monat) und
*Energiegemeinschaften* (Aufteilung je Monat, Gemeinschaften mit Preisen und Monatswerten, EG-Austria/eg.info,
Zero-Weiterverrechnung), *Kostenstellen* (Verbrauch, der nicht zur Amortisation zählt, siehe unten), *Netzentgelte* (Netzbereich, Tarifwerte, laufende Viertelstunde und Auswertung je Monat, siehe unten) und *Belege* (Belegimport und Belegarchiv,
siehe unten). Jeder Unterpunkt speichert für sich; ungespeicherte Änderungen gehen beim Wechseln verloren.
Unter *Investitionen* die Investitionen mit Datum, Art, Kosten und Förderung eintragen – die Erstanlage
und jede spätere Erweiterung (Speicher, Wallbox, zweites PV-Feld …) als eigene Zeile; ein Datum in der Zukunft gilt
als geplante Investition. Dazu laufende Kosten je Jahr, ein Vorteil aus der Zeit vor der Aufzeichnung, optional ein
erwarteter Jahresvorteil und eine jährliche Strompreisänderung.
- **Kostenstellen:** Unter *Wirtschaftlichkeit → Kostenstellen* frei benannte Kategorien (z. B. Heizung) anlegen und
  Geräte zuordnen. Ihr Verbrauch zählt nicht mehr als Ersparnis zum Strompreis, sondern steht je Monat als Kosten da:
  PV-Anteil zum Einspeisetarif des Monats, Netzanteil zum Bezugspreis der Stunde. Der Netzanteil ist der Anteil des
  Netzbezugs am Verbrauch der Stunde. Der PV-Anteil wird der Anlage zum Einspeisetarif gutgeschrieben (Standard, je Kostenstelle abschaltbar). Ältere
  Verbrauchswerte eines Geräts (Energie, Leistung oder Zählerstand, z. B. CSV aus der Loxone-App) lassen sich unter
  *Energie → Datenimport* dem Gerät zuordnen.
- **Tarife mit Zeitraum (von – bis):** Für Einspeisung und Bezug beliebig viele Tarife, jeder mit Zeitraum und
  einer Auswahl im Menü – Online-Portale oder manueller Preis. Sie lassen sich mischen, z. B. 4 Monate OeMAG,
  2 Monate Börse, 1 Monat Fixpreis. Ein neuer Tarif beendet einen unbefristeten am Vortag; überschneiden sich
  Zeiträume, gilt der später begonnene.
  - Einspeisung: *Manueller Preis*, *OeMAG – Marktpreis E-Control je Quartal*, *Börsenpreis AT/DE je Stunde*
    (Börse × Faktor + Aufschlag, Stundenpreise werden automatisch nachgeladen) oder *Tarifseite* (Link, täglich
    gelesen). Der Einspeisetarif wird bewusst *nicht* aus „Strompreise“ übernommen; Zeiten ohne Tarif zählen 0 ct
    (mit Hinweis).
  - Bezug: *wie unter Strompreise*, *Manueller Preis*, *Börsenpreis AT/DE*, *Tarifseite* (z. B. E-Steiermark);
    optional mit dem reinen Energiepreis, gegen den Bezug aus einer Energiegemeinschaft gerechnet wird.
- **Marktpreis (E-Control):** Das EMS liest den Ökostrom-Marktpreis (§ 41 ÖSG) – aktueller und voriger Wert aus dem
  Text, alle früheren Quartale aus den eingebundenen Diagrammdaten – und prüft zyklisch (Standard alle 24 h).
  Gerechnet wird mit dem Anteil des Tarifs (Standard 60 %, Mindestvergütung). Die Tabelle „Einspeisevergütung je
  Monat“ zeigt für jeden Monat den gültigen Tarif und den Rechenwert; der **tatsächlich ausbezahlte** Wert lässt sich
  je Monat mit „✎ Ändern“ in der Zeile eintragen (z. B. einmal im Jahr laut Abrechnung) und ersetzt den Rechenwert – die Rechnung läuft
  rückwirkend neu. Dasselbe gilt für eine eingelesene OeMAG-Gutschrift. Monate ohne eigenen Tarif und noch ohne
  Gutschrift zählen ab der ersten Gutschrift immer mit 60 % vom Marktpreis. Ist für ein Quartal noch kein Marktpreis veröffentlicht, gilt der letzte bekannte.
- **Netzentgelte:** Unter *Wirtschaftlichkeit → Netzentgelte* je Monat (letzte 12 Monate, ein Jahr oder alle) das
  Netzentgelt mit Anlage und ohne PV/Speicher als Diagramm und Tabelle, aufgeschlüsselt in Arbeitspreis, Leistung
  (Leistungspreis bzw. Pauschale), Netzverlust und Abgaben, Messentgelt und Reduktion für Bezug aus Energiegemeinschaften,
  dazu Ersparnis und der davon im Vorteil gezählte Teil, mit Summen. Darunter die **Fixgebühren laut Stromrechnungen**
  (Grundgebühr, Leistungs- und Messpauschalen …) je Jahr und Position, bei Rechnungen über den Jahreswechsel nach Tagen
  aufgeteilt. Fixgebühren fallen mit und ohne Anlage gleich an und zählen deshalb nicht zum Vorteil der Anlage.
- **Lastprofil für den Tarifkalkulator:** Unter *Wirtschaftlichkeit → Strompreise & Tarife* ein Jahr Viertelstundenwerte als CSV im
  Format der E-Control herunterladen (Netzbezug oder Verbrauch ohne PV und Speicher; letzte 12 Monate, ein Kalenderjahr
  oder ab einem frei gewählten Tag). Das Format folgt der Vorlage der E-Control: Ende der Viertelstunde in Ortszeit mit
  Versatz (`2025-01-01T00:15+01:00`), `QH`, `KWH`, kWh mit Dezimalkomma, Zeitumstellung im März und Oktober, 355–375 Tage.
  Fehlt eine Viertelstunde, wird der Stundenwert aufgeteilt, sonst 0 kWh; der Anteil gemessener, aufgeteilter und
  fehlender Werte wird vor dem Download angezeigt. Die Datei im Tarifkalkulator der E-Control beim Vergleich mit
  Smart-Meter-Produkten hochladen – so werden auch zeitvariable Tarife mit dem eigenen Verbrauchsverlauf gerechnet.
- **Belege (Belegimport und Belegarchiv):** Unter *Wirtschaftlichkeit → Belege* Stromrechnungen der Energie
  Steiermark, Gutschriften der OeMAG und Abrechnungen von Energiegemeinschaften als PDF einlesen – mehrere auf einmal,
  die Art wird am Inhalt erkannt.
  Aus einer **Stromrechnung** (Monats-, Zwischen- oder Jahresabrechnung) entsteht je Tag der Gesamtpreis für Netzbezug:
  (Energiepreis + Netznutzung Arbeit + Netzverlust + arbeitsabhängige Abgaben) × (1 + USt.). Gestufte Energiepreise
  werden nach Menge gemittelt; Grundgebühr, Leistungs- und Messpauschalen, Rabatte, Boni und Stromkostenzuschuss zählen
  nicht, ebenso Netzentgelte für Bezug aus einer Energiegemeinschaft und der Sommer-Niedrigpreis. Die Preise werden als
  Bezugstarife „Rechnung Energie Steiermark“ mit „Preis enthält Netzentgelte & Abgaben“ eingetragen; die Fixgebühren
  der Rechnung werden je Position festgehalten (siehe *Netzentgelte*), eine
  Einspeisegutschrift auf der Rechnung (steirerSONNE/AgrarStrom Sonne) als Einspeisetarif (Betrag ÷ Menge). Im Zeitraum
  der Rechnung ersetzen sie Tarife aus Tarifdateien und früheren Rechnungen; von Hand eingetragene Tarife bleiben.
  „Alle Rechnungen neu auswerten und übernehmen“ wertet alle archivierten Rechnungen neu aus und wendet sie noch einmal an (z. B. nach dem Import einer
  Tarifdatei). Eine **OeMAG-Gutschrift** wird wie unter *Einspeisevergütung* übernommen, die **Abrechnung einer
  Energiegemeinschaft** wie unter *Energiegemeinschaften* (Monatswerte und Preise; die Gemeinschaft wird nach Namen
  zugeordnet oder angelegt). Jeder Beleg landet im **Belegarchiv** – auch die unter *Einspeisevergütung* und
  *Energiegemeinschaften* eingelesenen. Das Archiv gliedert je Jahr (Beginn des Abrechnungszeitraums) in die Gruppen
  „Stromrechnungen“, „OeMAG-Gutschriften“ und je Energiegemeinschaft, darin nach Abrechnungszeitraum sortiert, mit
  Öffnen, Herunterladen und Löschen (Löschen nimmt auch die übernommenen Tarife, Gutschriften bzw. Monatswerte zurück).
  Oben gibt es eine **Suche** (Nummer, Zeitraum, Betrag, Gemeinschaft …), Auswahl nach Jahr und Art sowie eine
  **Schnellauswahl** (letzte 12 Monate, Jahre, Gruppen). **Herunterladen als ZIP:** alle Belege, die gefilterte
  Auswahl, ein Jahr oder eine Gruppe – im ZIP geordnet nach Jahr/Art/Zeitraum. Dieselbe Datei
  wird nicht doppelt abgelegt, ein erneut zugestellter Beleg mit gleicher Nummer ersetzt den bisherigen. Die PDFs liegen
  in der Datenbank (in der Datensicherung enthalten, im Analyse-Export nicht).
- **OeMAG-Gutschriften einlesen:** Unter „OeMAG-Gutschriften“ die PDF-Belege aus den E-Mails „Einspeiseentgelt Nr. …“
  hochladen (mehrere auf einmal, auch Jahresabrechnungen). Je Monat gilt dann der Tarif laut Gutschrift; Zeiträume über
  mehrere Monate werden nach Tagen aufgeteilt (in der Tabelle mit * markiert). Reihenfolge: von Hand eingetragen →
  OeMAG-Gutschrift → Tarif. Neben dem Tarif stehen die kWh laut Gutschrift und die vom EMS gemessene Einspeisung; weichen
  sie in einem ganzen Monat um mehr als 5 % ab, erscheint ⚠ (verglichen wird die Messung abzüglich der Einspeisung an
  Energiegemeinschaften, die nicht über die OeMAG läuft). Gespeichert werden nur Beleg-Nr., Zeiträume, kWh, Tarif
  und Beträge – keine Namen, Anschrift, Zählpunkt oder Bankdaten; die PDF selbst nicht. Dieselbe Gutschrift nochmals
  hochladen ersetzt sie; einzelne lassen sich wieder entfernen.
- **Energiegemeinschaften (EEG/BEG):** beliebig viele, je mit Mitgliedszeitraum, Preisen wie auf der Abrechnung
  (Einspeisung, Bezug, Servicegebühr je kWh, USt.), Netzentgelt-Ersparnis und Mitgliedsbeitrag. Je Monat werden
  Einspeisung an die Gemeinschaft (davon verschenkt, Tarif „Zero“), Gutschrift, Bezug und Kosten erfasst – von Hand
  oder per **„Abrechnungen (PDF) einlesen“**: erkannt werden Monatsabrechnungen (Gutschrift bzw. Rechnung, z. B.
  EG-Austria) und Sammelabrechnungen mit Zeilen „an EG“/„von EG“ je Monat (z. B. Quartalsabrechnungen mit
  13 % pauschalierter USt. auf die Vergütung nach § 22 UStG – dafür gibt es das Feld „USt. auf Vergütung“);
  übernommen werden nur Monat, kWh, Preise, Beträge und Belegnummer (keine Namen, Adressen oder Zählpunkte; die
  PDF wird nicht gespeichert). Die gemessene Einspeisung bzw. der Bezug teilt sich auf: die Mengen der
  Gemeinschaften zählen mit deren Preisen, der Rest über den Tarif. Die Seite zeigt die Aufteilung je Monat und den
  Vorteil jeder Gemeinschaft gegenüber dem Tarif.
- **EG-Austria-Portal (automatisch):** In der Karte „EG-Austria-Portal“ das Sitzungs-Cookie `portal.jwtToken` aus dem
  Browser (oder einen Zugangstoken `ecapi_…`) einfügen. Aus dem Cookie erstellt das EMS auf Wunsch einen
  Zugangstoken, der nur lesen darf und ein Jahr gilt. Danach holt es regelmäßig (Standard alle 24 h) für jede
  Gemeinschaft die Monatswerte (an die Gemeinschaft eingespeist, aus ihr bezogen) und die abgerechneten Beträge;
  Gemeinschaften werden bei Bedarf angelegt. Monate aus einer PDF-Abrechnung oder von Hand bleiben unverändert.
  Zu jeder Buchung lädt es außerdem den Beleg (Gutschrift bzw. Rechnung als PDF) und liest daraus die genauen kWh,
  die verschenkten Zero-kWh, Preis, Gebühr, Umsatzsteuer und die Belegnummer; die Preise der Gemeinschaft folgen dem
  neuesten Beleg. Jeder Beleg wird nur einmal geladen (höchstens 60 je Abgleich), Vorschauen werden übersprungen.
  Die Übernahme der Werte ist abschaltbar mit „Werte aus den Belegen (PDF) übernehmen“. Die PDFs landen in jedem Fall
  im **Belegarchiv** (Gruppe = Name der Gemeinschaft im Portal) – auch rückwirkend: Belege, die vor dem Belegarchiv
  schon ausgewertet wurden, lädt der nächste Abgleich einmal neu und legt sie ab.
  Token, Mitgliedsnummer und Zählpunkte bleiben in der lokalen Datenbank und werden nie angezeigt oder geloggt.
  Die Schnittstelle ist nicht offiziell dokumentiert (Beschreibung aus dem MIT-Projekt ha-eg-austria, kein Code
  übernommen, siehe THIRD_PARTY_NOTICES.md) und kann sich ändern.
- **Verschenkte Energie (Zero) weiterverrechnen:** Je Energiegemeinschaft unter „Zero-Tarif / Weiterverrechnung“
  den Empfänger und den Preis je kWh mit Zeitraum (von – bis, mehrere hintereinander; ohne Umsatzsteuer) eintragen.
  Die Karte „Verschenkte Energie (Zero) – Weiterverrechnung“ zeigt je Monat die Zero-kWh (laut Abrechnung, PDF-Zeile
  „Zero“, sonst aus der Gutschrift geschätzt), den Anteil an der Einspeisung, den gültigen Zero-Tarif, den Betrag und
  zum Vergleich die entgangene Vergütung. Der Betrag zählt als Ertrag in der Wirtschaftlichkeit (Spalte „Zero-Ertrag“).
  Export als CSV für Excel und als druckbare Aufstellung für den Empfänger. Mit dem Häkchen „Bezahlt“ werden bereits
  bezahlte Monate abgehakt. Das Zahlungsdatum ist änderbar; ohne Eintrag gilt der Tag des Abhakens, ein eingetragenes
  Datum markiert den Monat gleich als bezahlt; die Summe zeigt den noch offenen Betrag, CSV und Ausdruck enthalten den Status.
- **Schutz vor versehentlichem Ändern:** Löschen eines Tarifs (Einspeisung, Bezug, Zero) fragt nach; beim Speichern
  listet eine Sicherheitsabfrage alle geänderten oder gelöschten Tarife und Gemeinschaftspreise auf.
- **eg.info (energiegemeinschaft.info, automatisch):** Für Gemeinschaften, die über die Plattform eg.info abrechnen,
  in der Karte „eg.info“ E-Mail und Passwort eintragen. Das EMS meldet sich regelmäßig an (Standard alle 24 h),
  holt die Tageswerte je Zählpunkt (an die Gemeinschaft geliefert, aus ihr bezogen) und summiert sie je Monat. Neue
  Rechnungen lädt es als PDF und übernimmt daraus je Monat kWh, Preise und Bruttobeträge (gelesene Rechnungen werden
  nicht erneut geladen) und legt die PDF im **Belegarchiv** ab; früher gelesene Rechnungen holt der nächste Abgleich
  dafür einmal nach (höchstens 60 je Abgleich). Zugangsdaten bleiben in der lokalen Datenbank und werden nie angezeigt oder geloggt;
  Zwei-Faktor-Anmeldung wird nicht unterstützt. Die Schnittstelle ist nicht offiziell dokumentiert und kann sich ändern.

Vorteil = Verbrauch ohne Anlage × Bezugspreis − (Bezug × Bezugspreis − Einspeisung × Einspeisetarif). Bis heute zählen
die Messwerte, danach der Vorteil der letzten 365 Tage. Die Seite zeigt Rückfluss bis heute, Einspeiseerträge bis heute (Erlös aller Einspeisungen seit der ersten Investition: Einspeisetarif bzw. OeMAG/tatsächlich ausbezahlt plus Gutschriften der Energiegemeinschaften, mit kWh und Durchschnittspreis), Amortisationsdatum,
Rendite p. a. und internen Zinsfuß über den Betrachtungszeitraum, ein Diagramm Investition gegen Rückfluss und eine
Tabelle je Jahr. Eine Erweiterung erhöht die Investitionslinie ab ihrem Datum und verschiebt die Amortisation.

**Lastmanagement:** Am Zähler (Netzanschluss oder Unterverteilung) eine Grenze in W bzw. A je Phase eintragen und
die Verbraucher über „Hängt hinter Zähler“ zuordnen. Bei Überlast werden Verbraucher mit der niedrigsten Priorität
zuerst gedrosselt: Wallbox bis zum Mindeststrom, dann aus; Heizstab herunter; abschaltbare Schalter aus
(mit Sperrzeit).

| PV-Regelung | Wirkung |
|---|---|
| Aus | keine Begrenzung |
| Feste Grenze | Gesamtgrenze, aufgeteilt auf alle steuerbaren WR |
| Externe Vorgabe | per REST/MQTT/Modbus TCP (`pv_limit_w` oder `pv_limit_pct`), Rückfall nach Timeout |
| Einspeisebegrenzung | Regelung auf die Einspeisegrenze am Netzanschluss (0 = Nulleinspeisung) |

| Speicher-Regelung | Wirkung |
|---|---|
| Aus | Speicher regeln selbst |
| Eigenverbrauch | alle Speicher gemeinsam auf den **Netzregelpunkt** (Regelung → Speicher; negativ = Einspeisung, Standard −20 W = Regelpunkt der Anlage; das ⓘ zeigt ein Rechenbeispiel mit aktuellen Werten) |
| Feste Leistung | + laden / − entladen |
| Externe Vorgabe | per REST/MQTT/Modbus TCP (`battery_power_w`) |

**Speicher, die ihre Vorgabe nicht erreichen** (eigene Leistungsgrenze, fast voll, kalt, gesperrt): Bleibt ein Speicher 30 s
deutlich hinter der Vorgabe, rechnet das EMS mit seiner wirklichen Leistung und gibt den Rest an die anderen Speicher. Nimmt er
wieder mehr, wächst die Vorgabe mit. Reagiert er gar nicht, steht das in der Übersicht, und er bekommt alle 10 Minuten einen neuen Versuch.
Lädt ein Speicher von selbst aus dem Netz (Tiefentladeschutz des Wechselrichters), zählt er wie ein Verbraucher: Die anderen
Speicher senken den Bezug, statt mitzuladen, und es erscheint eine Meldung.

**Notstromfähiger Speicher:** Versorgt ein Hybrid-Wechselrichter das Haus bei Stromausfall, unter Geräte → Bearbeiten
„Notstromfähig“ ankreuzen. Das EMS schont dann diesen Speicher:

- **Entladen:** Er liefert nur den „Anteil Notstromspeicher beim Entladen“ (Regelung → Speicher, Standard 20 %; 0 = andere
  zuerst ganz entladen). Sind die anderen Speicher leer oder an ihrer Leistungsgrenze, übernimmt er den Rest.
- **Laden:** Unter der Reserve wird er zuerst mit voller Leistung geladen. Darüber bekommt er bis 90 % Ladestand zuerst 70 % seiner
  Ladeleistung, der Rest geht in die anderen Speicher. Ab 90 % verteilt das EMS dynamisch auf alle. Beide Werte sind einstellbar.
  Vorher kommen nur andere Speicher dran, die fast leer sind (bis 5 % über ihrer Entladegrenze, einstellbar): So lädt sie ihr
  Tiefentladeschutz nicht aus dem Netz.
- **Notstromreserve (Ladestand):** Darunter entlädt ihn das EMS bei vorhandenem Netz nicht. Ist die Reserve schon im Wechselrichter eingestellt, im EMS denselben Wert eintragen.
- **Empfehlung:** Verbrauch der nächsten Nacht von Sonnenuntergang bis Sonnenaufgang – aus den Messwerten der Jahreszeit (ohne
  Wallboxen und Heizstäbe, wenn sie im Inselbetrieb abgeschaltet werden, plus 10 %). Am Tag danach versorgt die PV dieses
  Wechselrichters das Haus und lädt den Speicher wieder auf; wie gut, sagt die Wetterprognose (mit Sicherheitsanteil). Was bis dahin
  oder den ganzen Tag fehlt, kommt dazu. Ohne Prognose gilt ein eher trüber Tag, aus Messwerten oder aus Sonnenstand, Dachflächen
  und Leistung geschätzt. Importierte Tagessummen bekommen den Tagesverlauf der letzten Messwochen; Tage ohne jeden
  Nachtverbrauch gelten als unvollständig. Dazu gibt es eine Übersicht je Monat (nur die Nacht). Der eingetragene Wert ändert sich
  nicht von selbst.
- **Automatik:** Mit „Reserve automatisch der Empfehlung anpassen“ übernimmt das EMS die Empfehlung innerhalb der Grenzen
  „mindestens“ und „höchstens“ (Standard 30 und 80 %). Es rechnet stündlich, hebt sofort an und senkt höchstens einmal am Tag ab;
  Änderungen stehen in den Ereignissen. Die Reserve im Wechselrichter ändert das EMS nicht – sie darf nicht über „mindestens“ liegen.

Speicher, die nur Betriebsarten kennen, halten die Reserve ein, lassen sich aber nicht anteilig entladen.

### Netzentgelte & Peak Shaving (Wirtschaftlichkeit → Netzentgelte)

Ab 01.01.2027 gilt in Österreich die neue Systemnutzungsentgelte-Grundsatzverordnung (SNE-G-V, BGBl. II Nr. 299/2026). Für Haushalte (Netzebene 7) zählt dann:

- **Leistungspreis je Monat** auf die **höchste Viertelstunde** des Netzbezugs (15-Minuten-Mittelwert), zweistufig bis 10 kW / darüber, mindestens 2 kW.
- **Arbeitspreis** je kWh mit **Nieder-Arbeitspreis** im Sommer 10–16 Uhr (April–September) und im Winter 23–5 Uhr (Oktober–März), dazu das Netzverlustentgelt.
- **Übergangszeit** je Netzbereich (Kärnten bis 30.06.2027, Salzburg bis 30.09.2027, Kleinwalsertal bis 30.06.2028, sonst bis 31.12.2027 – laut Entwurf der Novelle): nicht leistungsgemessene Kunden zahlen eine Pauschale je Zählpunkt, leistungsgemessene einen einheitlichen Leistungspreis.

Im EMS:

- **Netzbereich aus der Adresse**: „Netzbereich ermitteln“ nimmt die Postleitzahl (Standard: Adresse der PV-Prognose) und ordnet sie dem Netzbereich zu (Bundesland bzw. Stadtnetze Graz, Linz, Innsbruck, Klagenfurt). Grenzgebiete bitte mit der Netzrechnung vergleichen.
- **Häkchen „Neue Netzentgelte gelten bereits“**: Nicht jeder Netzbetreiber stellt sofort um. Erst anhaken, wenn die Netzrechnung den zweistufigen Leistungspreis zeigt; „gilt ab“ leer = Ende der Übergangszeit des Netzbereichs.
- **Tarifwerte**: `ems/data/netzentgelte.json`, derzeit aus dem **Begutachtungsentwurf der SNE-T-V 2027** (E-Control, 29.10.2026). Mit „automatisch aktualisieren“ holt das EMS täglich die Tabelle aus diesem Repository – sobald die endgültigen Werte eingetragen sind, kommen sie ohne Update. Eigene Werte von der Netzrechnung haben Vorrang.
- **15-Minuten-Messung**: Der Netzbezug (und zum Vergleich der Verbrauch) wird je Viertelstunde (00/15/30/45) gemittelt und dauerhaft gespeichert (Verlauf: „Netzbezug 15-min-Mittel“).
- **Peak Shaving**: Mit einer Bezugsgrenze (Regelung → Übersicht → Anlage) und „als 15-Minuten-Mittelwert“ rechnet das EMS laufend aus, wie viel in der aktuellen Viertelstunde noch bezogen werden darf. Kurze Spitzen sind erlaubt; reicht es nicht, entlädt der Speicher, lädt nicht aus dem Netz, und Wallboxen, Heizstäbe und Schalter werden nach Priorität gedrosselt. „Auf Monatsspitze anheben“ hebt die Grenze auf die bisher höchste Viertelstunde des Monats – darunter zu drosseln spart nichts mehr.
- **Frühere Jahre**: Hinterlegt sind die amtlichen Netzentgelte und Abgaben ab 2024 (Netzebene 7, nicht gemessen, alle Netzbereiche). Für ältere Tage gelten die Werte von 2024.
- **Netzentgelte automatisch im Bezugspreis**: Beim Bezugstarif (Wirtschaftlichkeit → Strompreise & Tarife) „+ Netzentgelte & Abgaben automatisch“ anhaken. Dann kommt je Stunde Netznutzung (in SNAP/WiNAP der Nieder-Arbeitspreis), Netzverlust, Abgaben und USt. des eingestellten Netzbereichs dazu – auch rückwirkend mit den Werten 2025 (SNE-V 2018 – Novelle 2025, BGBl. II Nr. 370/2024) und 2026 (Novelle 2026, BGBl. II Nr. 305/2025). Der Sommer-Nieder-Arbeitspreis 2026 galt nur auf Antrag (eigenes Häkchen). Im „Aufschlag“ dann nur noch einen Händleraufschlag eintragen. Doppeltarifzähler (bis 31.03.2026) werden mit dem Einfachtarif gerechnet.
- **Gesamtpreis mit Netzentgelten**: Ist der Bezugspreis eines Tarifs der Gesamtpreis je kWh wie auf der Rechnung (Energie, Netznutzung, Netzverlust, Abgaben, USt.), beim Tarif „Preis enthält Netzentgelte & Abgaben“ anhaken. Dann steckt die arbeitsabhängige Netzentgelt-Ersparnis schon in der Ersparnis durch Eigenverbrauch; die Wirtschaftlichkeit zählt nur noch den Leistungsanteil dazu, und beim Bezug aus einer Energiegemeinschaft wird nur der Energieanteil ersetzt. Ohne Häkchen erscheint ein Hinweis, sobald eine Netzentgelt-Ersparnis zusätzlich zu einem festen Tarif gezählt wird. Beim Import von Preisspalten ist die Option „Bezugspreise sind Gesamtpreise“ vorausgewählt. Eine neue Tarifdatei ersetzt die Tarife früherer Importe, die ganz in ihrem Zeitraum liegen (z. B. eine bis heute erweiterte Fassung derselben Rechnungsdaten); von Hand eingetragene Tarife bleiben.
- **Energiegemeinschaften**: Die Netzentgelt-Ersparnis je kWh aus der Gemeinschaft wird automatisch gerechnet (Feld leer lassen): reduzierter Netznutzungs-Arbeitspreis – bis 2026 EEG lokal 57 %, regional 28 % (SNE-V 2018 § 5 Abs. 1a); ab 2027 laut Entwurf SNT-V 2027 § 9 lokal 49 %, regional 22 %, Standortbereich 100 %, dann für alle Formen gemeinsamer Energienutzung inkl. BEG (Netz-Bereich je Gemeinschaft wählbar) – plus bei EEG die entfallenden Abgaben. Die Monatswerte der Gemeinschaften kommen verzögert: Monate ohne Werte sind „vorläufig“ (ganzer Bezug zum Tarif) und werden automatisch nachgerechnet, sobald EG-Austria bzw. eg.info sie liefert. Der Abgleich holt dafür bei eg.info die letzten 4 Monate neu, bei EG-Austria alle Monate.
- **Was zählt in Kosten und Ersparnis**: Alles, was je kWh anfällt – Energiepreis, Netznutzung, Netzverlust, Elektrizitätsabgabe, Erneuerbaren-Förderbeiträge Arbeit/Verlust, USt. – geht über den Bezugspreis (bei Tarifseite/Börse über den „Aufschlag“) bzw. das Feld „Abgaben je kWh“ ein. Feste Monatsbeträge (Grundgebühr des Lieferanten, Messentgelt, Erneuerbaren-Förderpauschale, Förderbeitrag Leistung) sind mit und ohne Anlage gleich und ändern die Ersparnis nicht. Die Netz-Pauschale bzw. ab 2027 der Leistungspreis hängt dagegen von der höchsten Viertelstunde ab und wird hier gerechnet. Für Energiegemeinschaften gilt je kWh die Netzentgelt-Ersparnis (EEG lokal 57 %, regional 28 % des Netznutzungs-Arbeitspreises plus die dort entfallenden Abgaben; BEG keine).
- **Wirtschaftlichkeit**: Je Monat werden die Netzentgelte mit Anlage und „ohne PV/Speicher“ (gesamter Verbrauch aus dem Netz, dessen höchste Viertelstunde) verglichen. Die Ersparnis fließt in Rückfluss und Jahresvorteil ein. Enthält der eigene Bezugspreis die Netzentgelte je kWh schon, zählt nur der Leistungsanteil zusätzlich.

### Vorlage „Netzspitze 2027“ (Regelung → Netzspitze)

Ein Klick auf **Vorlage einschalten** begrenzt den Netzbezug im Viertelstundenmittel und hält im Speicher eine Reserve
für Lastspitzen. Vorgabewerte (alle änderbar): Grenze 2 kW, Reserve ab 15 %, Nachladen ab 12 %, Entladegrenze 10 %.

- **Über der Reserve**: normaler Eigenverbrauch; Netzbezug über der Grenze deckt ohnehin der Speicher.
- **An der Reserve (15 %)**: Das Haus läuft bis zur Grenze aus dem Netz, der Speicher deckt nur noch, was darüber liegt.
- **Nachladen (ab 12 % bis 15 %)**: aus dem Netz mit höchstens Grenze − Verbrauch (900 W Verbrauch → 1,1 kW Ladeleistung).
  PV-Überschuss lädt jederzeit.
- **Entladegrenze (10 %)**: Tiefer geht der Speicher auch bei Spitzen nicht; dann bleiben nur drosselbare Verbraucher.
- **Elektroauto**: Lädt eine Wallbox, wird zuerst sie gedrosselt, der Speicher deckt nur den Rest über der Grenze.
- **Viertelstunde**: Kurz darf der Bezug über der Grenze liegen, wenn der Mittelwert sie noch einhält.
- **Voraussetzungen** prüft die Seite selbst: steuerbarer Speicher in „Eigenverbrauch optimieren“, Netzzähler, Laden aus
  dem Netz erlaubt (beim Gerät und im Wechselrichter). Speicher, die nur Betriebsarten kennen, halten die Reserve, laden
  aber nicht begrenzt nach.
- **Welche Grenze passt?** rechnet mit den gemessenen Viertelstunden Ersparnis und Reichweite der Reserve je Grenze aus
  (`GET /api/peak`, Einstellungen `PUT /api/settings/peak`).
- **Netzspitzen im Überblick** zeigt die höchste Viertelstunde je Jahr, Monat (mit Vorjahr) und Tag sowie die zehn höchsten
  eines Monats mit Verbrauch und Speicherleistung (`GET /api/peak/history`, je Monat mit `?month=JJJJ-MM`). Gerechnet wird nur
  mit Viertelstundenwerten (eigene Messung oder Smart-Meter-Import), nicht mit Stunden- oder Tageswerten.

### Netzbetreibervorgaben (Regelung → Netzbetreiber)

Leistungsvorgaben des Netzbetreibers, die über **digitale Eingänge** kommen – typisch die Relais eines Rundsteuerempfängers (0 / 30 / 60 / 100 %) oder ein einzelner Sperrkontakt. **Ist die Funktion eingeschaltet, hat sie immer die höchste Priorität**: Keine Betriebsart, keine externe Vorgabe (REST/MQTT), kein Logik-Baustein und keine Überschussregelung kann die Grenze der aktiven Stufe lockern.

- **Eingänge**: Jeder EMS-Wert kann ein Eingang sein – der Digitaleingang eines Geräts (Modbus-Discrete-Input oder Coil im Geräteprofil, Shelly-/Relais-Eingang, smart1-Eingang), der Online-Status eines Geräts oder ein Logik-Baustein. Wert ≠ 0 bedeutet „Kontakt geschlossen“; „Öffner“ kehrt das um.
- **Stufen**: Je Stufe ein Muster der Eingänge (ein / aus / egal). Die erste passende Stufe gilt, passt keine, gibt es keine Einschränkung. Vorlage „Rundsteuerempfänger 4 Relais“ legt K1 = 100 %, K2 = 60 %, K3 = 30 %, K4 = 0 % an (strengste Stufe zuerst).
- **Vorgaben je Stufe**:
  - *Wirkleistung* in % der Anlagenleistung oder als feste Grenze in W. Wahlweise für die **Einspeisung am Netzanschluss** (die Wechselrichter werden so abgeregelt, dass die Einspeisung die Grenze nicht übersteigt, Eigenverbrauch bleibt möglich; der Speicher entlädt nicht über die Grenze ins Netz) oder für die **Erzeugung** der Wechselrichter. Nicht steuerbare Wechselrichter werden von der erlaubten Leistung abgezogen. Ohne Netzzähler gilt die Grenze sicherheitshalber für die Erzeugung. Bezugsgröße für % ist die eingestellte Anlagenleistung, sonst die Summe der Wechselrichter-Nennleistungen.
  - *Bezugsgrenze* am Netzanschluss: Der Speicher entlädt bzw. lädt nicht aus dem Netz, Verbraucher werden nach Priorität gedrosselt (wie beim Peak Shaving, die strengere Grenze gilt).
  - *Verbraucher sperren* (EVU-Sperre): Wallboxen aus, Heizstäbe 0 W, Schalter aus, Wärmepumpen SG-Ready 1 – auch Geräte, die ein Logik-Baustein steuert. Auf Wunsch nur ausgewählte Verbraucher.
- **Entprellung und Lockerung**: Ein Wechsel gilt erst, wenn die Eingänge „stabil für“ unverändert sind. Strengere Stufen gelten sofort, Lockerungen auf Wunsch erst nach einer Wartezeit.
- **Eingang nicht lesbar** (Gerät offline): letzte Stufe halten (Standard), eine Ersatzstufe aktivieren oder freigeben.
- **Überwachung**: Jeder Stufenwechsel wird als Ereignis protokolliert und gemeldet. Liegt die Einspeisung bzw. Erzeugung länger als die eingestellte Zeit deutlich über der Grenze, kommt eine Fehlermeldung. Fehlt ein steuerbarer Wechselrichter, weist die Seite darauf hin (Gerät: Regelung und PV-Begrenzung freigeben).
- **Inbetriebnahme**: Unter „Status“ lässt sich jede Stufe für 5 Minuten erzwingen, um die Abregelung zu prüfen; danach gelten wieder die Eingänge.
- **API**: `GET /api/grid_operator` (Status, Eingänge, aktive Stufe), `POST /api/grid_operator/test` `{"stage": 0, "minutes": 5}` (Admin). Einstellungen über `PUT /api/settings/grid_operator`.

Mehrere Wechselrichter und Speicher:

- Als Eingang gilt auch ein Rohwert eines Geräts, das nur im Monitoring läuft (z. B. der Schaltkontakt an einem anderen Energiemanager).
- Bei SunSpec-Hybriden wirkt die Begrenzung auf die AC-Abgabe; ein DC-gekoppelter Speicher lädt dabei weiter.
- Nicht regelbare Erzeuger werden bei Ausfall des Netzzählers von der sicheren Grenze abgezogen. Bei 0 % speisen sie weiter ein –
  für eine vollständige Abschaltung muss jeder Erzeuger geregelt werden.
- Meldet ein Speicher keine Lade-/Entladeleistung, muss sie am Gerät eingetragen werden, sonst wird er nicht geregelt (Hinweis im Energiefluss).

### Netzanschlusskonzept prüfen (Regelung → Netzanschluss (NAK))

Die Werte aus dem Netzanschlusskonzept des Netzbetreibers eintragen: Gültigkeit, Maximalkapazität, netzwirksame
Leistung (kVA oder kW), Kennlinienwerte und ob der Netzbetreiber eine Abschaltung über einen Kontakt verlangt. Das EMS
prüft dann:

* **Maximalkapazität** – Summe der Nennscheinleistungen aller eingebundenen Wechselrichter (auch der nur zum
  Monitoring eingebundenen) gegen den Wert im NAK, gerundet auf 0,1 kVA. Es gilt die strenge Grenze ohne Toleranz:
  bis 30,0 kVA ohne, ab 30,1 kVA mit zentralem NA-Schutz (bzw. die Grenze aus den eingelesenen Anschlussregeln);
  eine statische Begrenzung ändert daran nichts. Ist die Maximalkapazität nicht größer als die netzwirksame Leistung,
  braucht es keine Einspeisebegrenzung.
* **Einspeisegrenze** – Betriebsart „Einspeisebegrenzung“ mit der Grenze laut NAK. Nennt das NAK **kVA**, regelt das
  EMS auf Wunsch die **Scheinleistung**: Wirkleistung = √(S² − Q²) mit der Blindleistung des Netzzählers, ohne
  Messung mit einem einstellbaren cos φ (Standard 0,9 = maximale Blindleistung nach Q(U)). Mit „Einspeisegrenze laut
  NAK übernehmen“ werden die Einstellungen gesetzt.
* **Ausfall des EMS** – zeigt je Wechselrichter, ob er eine Leistungsgrenze ohne EMS selbst aufhebt (SunSpec:
  Geräteeinstellung „Rückfallzeit der Vorgaben“, 0 = Grenze bleibt). Unter PV-Begrenzung lässt sich einstellen, dass
  das EMS beim Beenden die sichere Grenze setzt statt freizugeben. Empfohlen bleibt, die Einspeisebegrenzung zusätzlich
  im Wechselrichter mit dessen Zähler einzustellen – das wird hier bestätigt.
* **Ausfall des Netzzählers** – die Ersatzgrenze darf nicht über der netzwirksamen Leistung liegen.
* **Abschaltung durch den Netzbetreiber** – unter Regelung → Netzbetreiber gibt es die Vorlage
  „Smart-Meter-Relais (geschlossen = 0 %)“: ein potenzialfreier Kontakt im Zähler senkt die Einspeisung am
  Netzanschluss auf 0 (netzneutraler Betrieb, der Eigenverbrauch bleibt versorgt).
* **Kennlinien, Schutz und Unterlagen** – Q(U), P(U), LFSM-O und die Schutzeinstellungen stellt der Errichter im
  Wechselrichter ein; das EMS führt sie als Checkliste, ebenso die Unterlagen für die Betriebserlaubnis.

* **Ladeeinrichtung** (eigenes NAK der Wallbox) – genehmigte Ladeleistung gegen die Einstellungen der Wallboxen,
  Schieflast beim einphasigen Laden (höchstens 16 A je Leiter) und ob eine Stufe unter Regelung → Netzbetreiber das
  Laden sperrt oder reduziert. Neu in den Stufen: **„Laden max. W“** – alle Wallboxen zusammen höchstens so viel
  (reduzierte Ladeleistung S<sub>red</sub>); reicht die Leistung nicht für dreiphasig, wird auf eine Phase umgeschaltet
  bzw. pausiert.

#### Netzbetreiber: Anschlussregeln, Hüllkurvenkonzept und Formulare

Die Karte „Netzbetreiber“ liest die Unterlagen des zuständigen Netzbetreibers (mehrere Dateien auf einmal, PDF oder
Excel). Die Art wird am Inhalt erkannt:

* **Anschlussregeln** (technische Vorgaben für den Netzanschluss) – Name des Netzbetreibers, Stand, Grenzen (NA-Schutz,
  dreiphasiger Anschluss, Unsymmetrie, Anmeldung/Zustimmung/Schnittstelle für Ladeeinrichtungen), Relais und Stufen der
  Wirkleistungsvorgabe, Q(U), P(U), LFSM-O, Schutzeinstellungen und die nötigen Unterlagen. Abweichungen von der TOR
  Erzeuger Typ A werden angezeigt. Die NAK-Prüfung rechnet danach mit diesen Werten (sonst mit den TOR-Standardwerten)
  und prüft zusätzlich die Ladeeinrichtungen gegen die Anmelde- und Zustimmungsgrenzen.
* **Hüllkurvenkonzept** – die Tabellen je Nahbereich (Zeiten A–D, erlaubte Einspeisung am Tag, Monate je Jahreszeit).
  Nach Auswahl der Nahbereichs-ID (steht im NAK) wird die Hüllkurve übernommen; die NAK-Prüfung meldet, wenn die
  eingestellte Hüllkurve davon abweicht.
* **Formulare** – ausfüllbare PDF-Formulare (z. B. Ausführungsanmeldung/Fertigstellungsmeldung, Anmeldung von
  Ladeeinrichtungen) und das Installationsdokument (Excel-Vorlage). „Ausfüllen …“ befüllt alle bekannten Felder aus
  den „Stammdaten für Formulare“ (Netzbenutzer, Anlage, Errichter), dem NAK, den Geräten und – beim
  Installationsdokument in der Spalte „nach IBN“ – dem letzten Prüfprotokoll. Leere Felder sind markiert und können
  ergänzt werden; Unterschriften und Vermerke des Netzbetreibers bleiben frei. Das Ergebnis wird heruntergeladen oder
  als „Formular (ausgefüllt)“ im Archiv abgelegt.

Alle Unterlagen liegen im Belegarchiv; die ausgewerteten Werte bleiben nur in der lokalen Datenbank.

#### NAK einlesen und Anlagenunterlagen ablegen

Die Karte „Netzanschlusskonzept und Unterlagen“ liest das NAK als PDF: Gültigkeit, Maximalkapazität, netzwirksame
Leistung (kVA oder kW), Q(U) (u_a–u_d, Q/S) und P(U) (u_a, u_b) – bei einem NAK für eine Ladeeinrichtung die
Ladeleistung – werden aus dem Text gelesen und eingetragen; das PDF kommt ins Belegarchiv. **Eingescannte NAKs**
liest eine lokale Texterkennung (`tesseract`, `pdftoppm`; der Installer und jedes Update bringen sie mit) – diese Werte
bitte mit dem Dokument vergleichen. Wurde ein NAK früher ohne Werte abgelegt, einfach dieselbe Datei noch einmal
einlesen. Tabellen, die in einem Text-PDF als Bild stehen (oft LFSM-O und Schutz), werden von Hand ergänzt. Ein NAK, das früher abläuft als das eingetragene, wird nur abgelegt. Name, Adresse, Zählpunkt und
ähnliche Angaben werden nicht übernommen. Das NAK wird auch erkannt, wenn es unter Belege eingelesen wird.

Daneben werden Anlagenunterlagen abgelegt – Prüfprotokolle des Errichters, Prüfbericht Netzentkupplungsschutz bzw.
Freischaltstelle, Anlagenschema, Fertigstellungsmeldung, Konformitätserklärungen, Datenblätter, Fotos der
Wechselrichter-Einstellungen, Netzzugangsvertrag – als PDF, JPG oder PNG mit Art, Bezeichnung und Datum. Abgelegte
Unterlagen gelten in der NAK-Checkliste als erledigt (mit Link). Alles steht im Belegarchiv unter
„Anlage & Netzanschluss“, ist durchsuchbar, als ZIP ladbar und in der Datensicherung enthalten (nicht im Analyse-Export).

#### Hüllkurve (zeitabhängige Einspeisegrenze)

Manche Netzbetreiber schließen neue Anlagen wegen Engpässen im vorgelagerten Netz nur noch netzneutral an und
erlauben die Einspeisung nur in den Randzeiten nach einer **Hüllkurve** je Umspannwerk. Je Jahreszeit (Sommer,
Übergang 1, Übergang 2, Winter) gibt es vier Zeitpunkte a–d und eine Tagesleistung Pmax,Tag: vor a und ab d volle
Einspeisung, von a bis b fällt sie gleichmäßig auf Pmax,Tag, von b bis c gilt Pmax,Tag, von c bis d steigt sie
wieder auf 100 %. 100 % entsprechen der netzwirksamen Leistung aus dem NAK (oder einem eigenen Wert).

Die Karte „Hüllkurve“ unter Regelung → Netzanschlusskonzept nimmt die Werte auf und zeigt die Kurven. Die Jahreszeit
schaltet nach dem Monat um oder bleibt fest eingestellt. Die Grenze wirkt wie die Einspeisegrenze (PV-Begrenzung
„Einspeisebegrenzung“ mit Netzzähler); ist zusätzlich eine feste Einspeisegrenze eingestellt, gilt die strengere.
Ohne Bezugsgröße wird in den reduzierten Zeiten nichts eingespeist (sichere Seite). Ein Batteriespeicher nimmt den
Überschuss zu Mittag auf; die NAK-Prüfung meldet, wenn Speicher, Netzzähler oder die Bezugsgröße fehlen.

#### Prüfprotokoll der Wechselrichter (nur lesend)

„Wechselrichter jetzt auslesen“ liest über Modbus/SunSpec die netzrelevanten Einstellungen aller Wechselrichter und
vergleicht sie mit den Sollwerten des NAK (die Schaltfläche „Standardwerte TOR Erzeuger Typ A“ füllt leere Felder vor):

| Einstellung | SunSpec-Modell |
|---|---|
| Q(U) Volt-VAR | 126 oder 705 |
| P(U) Volt-Watt | 132 oder 706 |
| LFSM-O | 127, 134 oder 711 |
| Abschaltung Spannung | 129/130 oder 707/708 |
| Abschaltung Frequenz | 709/710 |

Es wird nichts geschrieben. Das Protokoll enthält Hersteller, Typ, Seriennummer, Firmware und je Prüfpunkt Soll, Ist
und Ergebnis (Toleranz Spannung ±0,5 %, Leistung ±2 %-Punkte, Frequenz ±0,02 Hz, Abschaltzeit höchstens Sollwert);
es öffnet sich als druckfertige Seite („Drucken → Als PDF speichern“), die letzten 20 bleiben gespeichert. Werte, die
ein Gerät nicht über SunSpec anbietet (viele Wechselrichter zeigen nur Messwerte und die Leistungsbegrenzung), stehen
als „nicht lesbar“ im Protokoll – dafür gilt weiter der Parameterauszug aus der Wechselrichter-Oberfläche.

Die Prüfung ersetzt nicht die Abnahme durch Errichter und Netzbetreiber.

### Vergleich & Analyse (Energie → Vergleich & Analyse)

**Zeiträume vergleichen** – nebeneinander mit Balken und Änderung gegenüber der ersten Spalte: PV-Erzeugung,
Verbrauch, Netzbezug, Einspeisung, selbst genutzter PV-Strom, Speicher, Autarkie, Eigenverbrauchsquote, Bezugskosten,
Einspeiseerlös und Vorteil (mit den Tarifen der Wirtschaftlichkeit, ohne Grundgebühren). Energiegemeinschaften sind in ganzen
Kalendermonaten eingerechnet und werden rückwirkend korrigiert; Tageswerte und angebrochene Monate rechnen nur mit den Tarifen.
Auswahl: **Jahre**, **gleicher Monat** in allen Jahren, **Jahr bis heute** (1. Jänner bis zum Stichtag in jedem
Jahr – fair für das laufende Jahr) oder **frei** (bis zu 8 eigene Zeiträume). Zeiträume mit weniger als 90 % der Tage
mit Daten sind markiert.
- **Werte wählen**: welche Größen in Tabelle und Diagrammen erscheinen (die Auswahl bleibt im Browser gespeichert).
- **Diagramme** je Wert als **Balken** oder **Linie** (Linie auf Wunsch aufsummiert), mit einer Reihe je Zeitraum über
  die Monate – bei Zeiträumen bis 62 Tage über die Tage. Die Farbe gehört zum Jahr und bleibt beim Blättern gleich.
- **Zusammensetzung des Vorteils** je Zeitraum: Ersparnis Eigenverbrauch (vermiedener Netzbezug = Verbrauch −
  Netzbezug, je Stunde × Bezugspreis) + Einspeiseerlös (Einspeisung × Ø Vergütung). Der Eigenverbrauch in kWh ist
  ebenfalls Verbrauch − Netzbezug. Die **Bilanzabweichung** (kWh) = Verbrauch − Netzbezug − (PV − Einspeisung ±
  Speicher) ist bei stimmigen Daten 0; ist sie groß (⚠), stammen Verbrauch, PV und Netzwerte aus verschiedenen Quellen
  (z. B. PV und Verbrauch als Tageswerte aus Solar.web, Netzwerte als Viertelstunden vom Netzbetreiber) oder fehlen
  teilweise. Sie ändert den Vorteil nicht, zeigt aber, wo Daten nachzutragen sind.
- **Daten ausgeben**: alle Werte je Monat bzw. Tag und als Summe je Zeitraum als Tabelle oder **CSV** (für Excel,
  Strichpunkt und Dezimalkomma), auch Ø Bezugspreis, Ø Einspeisevergütung, Kosten ohne Anlage und Bilanzabweichung.
- **Blättern mit ‹ ›** (oder den Pfeiltasten): Jahre verschieben das Jahresfenster, „gleicher Monat“ den Monat,
  „Jahr bis heute“ den Stichtag um einen Monat, „frei“ jeden Zeitraum um seine eigene Länge.

**Analyse der Anlage** – automatisch aus allen gemessenen und importierten Daten:
- **Verlauf** als Balken- oder Liniendiagramm für einen wählbaren Wert: alle Jahre nebeneinander oder die Monate
  eines Jahres (mit ‹ › blättern, Vorjahr zum Vergleich einblendbar)
- Jahrestabelle (mit Ertrag je kWp, wenn die Modulflächen unter Regelung → Prognose eingetragen sind) und
  Monats-Übersicht der PV-Erzeugung als Farbtabelle
- Datenlücken (Monate mit weniger als 80 % der Tage)
- auffällig schwache PV-Monate gegenüber demselben Monat anderer Jahre (über 30 % weniger; nur Jahre gleicher
  Anlagengröße werden verglichen)
- Erweiterung bzw. sprunghafter Ertrag je kWp (Hinweis, die Modulflächen mit „gültig ab/bis“ einzutragen) und Trend
  des spezifischen Ertrags (Warnung bei mehr als 1,5 % Rückgang pro Jahr)
- letzte 12 Monate gegenüber den 12 davor, Speicherpotenzial (Energie, die an Tagen mit Einspeisung und Bezug
  verschoben werden könnte, mit Wert zu heutigen Preisen), Speicher-Wirkungsgrad, Anteil des Winterbezugs, bester Monat

### Historische Daten importieren (Energie → Datenimport)

Ältere Werte, etwa aus **Fronius Solar.web** oder vom **Netzbetreiber**, lassen sich als Datei übernehmen, damit Statistik, Wirtschaftlichkeit und Netzentgelte auch die Zeit vor dem EMS abdecken.

- **Export in Solar.web**: Analyse → Zeitraum wählen → „Daten exportieren“ (Excel `.xlsx` oder CSV). Am besten 5-Minuten-Werte: Dann werden auch der Verlauf, die Viertelstunden (höchste 15-min-Leistung für die Netzentgelte) und Nieder-Arbeitspreis-Zeiten genau. Tages- oder Monatswerte gehen auch; sie werden auf die Stunden verteilt (PV und Einspeisung nach Tageslicht, der Rest gleichmäßig).
- **Smart-Meter-Export des Netzbetreibers** (z. B. Viertelstundenwerte aus dem Kundenportal, Spalten „Zählpunkt; Von; Bis; Wert; Einheit“): Die Dauer kommt je Zeile aus „Von/Bis“, gemischte Tages- und Viertelstundenwerte gehen also in einer Datei. Je Zählpunkt entsteht eine Spalte; der erste ist als Netzbezug vorgeschlagen, einen Einspeise-Zählpunkt selbst zuordnen. Die doppelte Stunde bei der Umstellung auf Winterzeit wird richtig zugeordnet. Aus den Viertelstunden ergibt sich die höchste Viertelstunde je Monat für die Netzentgelte ab 2027.
- **Ausführlicher Export mit Energiegemeinschaft** (Spalten u. a. Von; Zeitzone; Bis; Zeitzone; OBIS; Beschreibung; EEG; Wert; Einheit; Status): Je Messreihe – OBIS-Kennzahl und Gemeinschaft – entsteht eine Spalte. Daraus bildet das EMS automatisch den **Gesamtwert** je Richtung und schlägt ihn vor: „lt. Messung (gesamt)“ (G.01), wo vorhanden, sonst „ins Netz“ (P.01) plus die Anteile der Gemeinschaften (G.03). Vor dem Beitritt zu einer Gemeinschaft ist „ins Netz“ schon die ganze Menge. Die Ergänzung wird nur verwendet, wenn gesamt = Netz + Anteile in den Daten aufgeht. Die Einzelreihen nicht zusätzlich übernehmen, sonst zählt die Energie doppelt. Doppelte Zeilen (estimiert und gemessen) zählen einmal, der gemessene Wert gilt. Die Zeitumstellung wird über die Angabe MEZ/MESZ zugeordnet (23 bzw. 25 Stunden).
- **Anteile in die Energiegemeinschaften eintragen**: Unter der Spaltentabelle steht je Gemeinschafts-ID (Spalte EEG) der Anteil mit Summe. Dort eine vorhandene Gemeinschaft aus Wirtschaftlichkeit → Energiegemeinschaften wählen oder „+ neue Gemeinschaft …“ anlegen. Das EMS trägt die Anteile als Monatswerte (kWh, Einspeisung an bzw. Bezug aus der Gemeinschaft) mit der Herkunft „Messdaten“ ein, setzt „Mitglied seit“ auf den ersten Tag mit Energie, falls dieser früher liegt, und merkt sich die ID – beim nächsten Import ist die Gemeinschaft schon ausgewählt. Monate aus dem Portalabgleich, einer Abrechnung oder von Hand bleiben, außer „Auch Monate überschreiben …“ ist angehakt (dann nur die kWh, Beträge bleiben). Monatswerte „Messdaten“ werden beim nächsten Portalabgleich durch die Portalwerte ersetzt. Ein reiner Gemeinschafts-Import ohne Energiespalten ist möglich. „Rückgängig“ in der Importliste entfernt nur die Stundenwerte, nicht die eingetragenen Monate.
- **Preise aus Rechnungen (Tarife)**: Spalten mit einem Preis je kWh – erkannt an „ct/kWh“ oder „€/kWh“ in der Überschrift bzw. an „Preis“, „Tarif“, „Vergütung“ (Geldbeträge wie „Vergütung [€]“ nicht) – lassen sich als „Bezugspreis (Tarif)“ bzw. „Einspeisevergütung (Tarif)“ übernehmen. Das EMS fasst Tage mit gleichem Preis zusammen und trägt je Zeitraum einen manuellen Tarif unter Wirtschaftlichkeit → Strompreise & Tarife bzw. Einspeisevergütung ein (Bezeichnung „Import: Dateiname“). So rechnet die Wirtschaftlichkeit rückwirkend mit den Preisen, die zur jeweiligen Zeit galten – auch wenn die Jahresabrechnung über den Jahreswechsel läuft. Der Preis ist brutto (inkl. Netzentgelte, Abgaben und USt) einzutragen; Grundgebühren und Pauschalen gehören nicht hinein. Leere Zellen bedeuten „kein Preis“. Eine Zeile gilt von „Von“ bis vor „Bis“; Zeiträume länger als ein Monat brauchen eine Spalte namens „Bis“ oder „Ende“. Beispiel:

  ```
  Von;Bis;Bezugspreis brutto [ct/kWh];Einspeisevergütung [ct/kWh]
  01.03.2020 00:00;01.01.2021 00:00;18,50;6,00
  01.01.2021 00:00;01.04.2021 00:00;19,25;6,00
  ```

  Ein erneuter Import derselben Datei ersetzt deren Tarife; von Hand angelegte bleiben (im importierten Zeitraum gilt der importierte, weil er später beginnt). „Rückgängig“ in der Importliste entfernt nur Energiewerte, nicht die Tarife. Liegen für eine Stunde nur Netzbezug und Einspeisung vor (kein Verbrauch), rechnet die Wirtschaftlichkeit mit Verbrauch = Bezug + selbst genutzter PV-Strom.
- **Spalten**: Zeitspalte und Einheiten (Wh, kWh, W, kW) werden erkannt, ebenso die Spaltennamen von Solar.web (deutsch und englisch, z. B. „Energie vom Netz bezogen“, „Energie ins Netz eingespeist“, EnergyPurchased/EnergyFeedIn). Jede Zuordnung lässt sich vor dem Import ändern. Fehlt der Verbrauch, wird er aus PV + Bezug − Einspeisung (± Speicher) berechnet. Andere CSV-/Excel-Dateien mit Zeitspalte gehen genauso.
- **Vorhandene Werte haben Vorrang**: Stunden, für die eine Größe schon einen Wert hat (vom EMS gemessen oder aus einem früheren Import), bleiben unverändert – außer „Auch Stunden überschreiben …“ ist angehakt. Gezählt wird je Stunde und Größe; die Liste der Importe zeigt je Größe, wie viele Werte neu sind und wie viele schon vorhanden waren. Importiert man z. B. zuerst die Viertelstundenwerte des Netzbetreibers und danach Solar.web, behalten Bezug und Einspeisung die genaueren Zählerwerte.
- **Rückgängig**: Jeder Import steht in der Liste und lässt sich wieder entfernen; überschriebene Werte werden dabei wiederhergestellt.
- **Dateigröße**: bis 200 MB. Große Dateien brauchen beim Einlesen etwa das 13-Fache an Arbeitsspeicher (65 MB ≈ 0,9 GB); bei wenig RAM den Zeitraum in mehrere Dateien teilen.
- Ein direkter Abruf aus Solar.web ist nicht eingebaut: Die offizielle Schnittstelle (Solar.web Query API) braucht einen eigenen, kostenpflichtigen Zugangsschlüssel von Fronius, und der Weg über den Schlüssel aus der Fronius-App ist nicht freigegeben.

### Historische Daten aus InfluxDB 2.x (z. B. ioBroker)

Unter Energie → Datenimport fragt das EMS InfluxDB-Server im Heimnetz direkt ab (Flux-API, je Server ein Token mit
Leserecht; Tokens werden nie angezeigt). Es lassen sich **mehrere Verbindungen** (Server) anlegen, und jeder
Datenpunkt kommt aus einem frei wählbaren **Bucket** – z. B. PV aus dem Bucket des einen ioBroker, Netz aus dem eines
anderen Servers. ioBroker speichert je Datenpunkt eine Measurement mit der Objekt-ID, z. B. `fronius.0.powerflow.P_Grid`.

- **Zuordnen:** Leistungen (Netz, PV, Speicher, Verbrauch in W/kW), Ladestand (%) und Zählerstände (Bezug,
  Einspeisung, PV, Verbrauch, Speicher in kWh/Wh). „Vorschläge“ erkennt in einem gewählten Bucket übliche Namen
  (Fronius powerflow, SOC). Vorzeichen wie im EMS (Netz + Bezug, Speicher + laden), sonst „umkehren“ – bei Fronius
  `P_Akku` und `P_Load`. Mehrere Datenpunkte derselben Rolle werden addiert, auch über Buckets und Server hinweg.
- **Verlauf:** 5-Minuten-Mittelwerte; da ioBroker meist nur Änderungen speichert, gilt ein Wert bis zum nächsten,
  höchstens eine Stunde. Daraus auch die Viertelstunden-Leistung für die Netzentgelte.
- **Energie:** Stundenwerte aus Zählerständen (genauer, Vorrang) bzw. aus den Leistungen; ohne Verbrauch aus der Bilanz.
- **Vorrang:** Gemessene Stunden (EMS, Smart-Meter-Viertelstunden des Netzbetreibers) bleiben. Stunden, die nur aus
  Tages- oder Monatswerten auf Stunden verteilt wurden (z. B. Solar.web-Tagesexport), werden durch die genaueren
  InfluxDB-Werte ersetzt. „Auch gemessene Stunden überschreiben“ ersetzt alles.
- Abgefragt wird monatsweise im Hintergrund mit Fortschrittsanzeige. Der Import steht unter „Bisherige Importe“ und
  lässt sich rückgängig machen – auch in beliebiger Reihenfolge mit anderen Importen: wird ein älterer Import entfernt,
  bleiben die Werte eines späteren, der sie ersetzt hat.

### PV-Prognose (Regelung → Prognose)

Aus der **Adresse** (Suche über OpenStreetMap/Nominatim, gespeichert werden nur die Koordinaten) und den
**Dachflächen** (kWp, Neigung, Ausrichtung: 0° = Süd, −90° = Ost, 90° = West) rechnet das EMS stündlich eine
PV-Prognose für heute und morgen. Wetterdaten: [Open-Meteo](https://open-meteo.com) (Einstrahlung auf die
geneigte Fläche und Temperatur, CC BY 4.0, ohne Schlüssel).

* **Mehrere Quellen (alle kostenlos, ohne Schlüssel):** je gewähltem Wettermodell von Open-Meteo eine eigene
  Rechnung – Standardauswahl, DWD ICON-D2 (2,2 km, 2 Tage, sehr genau für Mitteleuropa), DWD ICON-EU, ECMWF,
  NOAA GFS, Météo-France, UK Met Office – und auf Wunsch [Forecast.Solar](https://forecast.solar) (öffentlicher
  Zugang mit 12 Abrufen je Stunde; das EMS fragt höchstens alle 30 min ab, je Ausrichtung eine Abfrage).
* **GeoSphere Austria** (nur Alpenraum): Modell C-LAEF im 1-km-Raster, alle 3 h neu, 60 h voraus, offene Daten
  (CC BY 4.0). Das EMS rechnet die Globalstrahlung selbst auf jede Dachfläche um – Sonnenstand (NOAA, je Stunde über
  zwölf Zeitpunkte gemittelt), Aufteilung direkt/diffus nach Erbs, Modulebene nach Hay-Davies mit Bodenreflexion.
  Aus dem Ensemble (Perzentile 10/50/90) entsteht ein **Unsicherheitsband** im Diagramm; mit „Bei unsicherem Wetter
  vorsichtig planen“ rechnet die Speicherstrategie je Stunde mit dem kleineren Wert aus „Anteil der Prognose“ und
  der unteren Bandgrenze.
* **Kombination:** Jede Quelle wird für sich kalibriert. Das EMS hält stündlich die Prognose jeder Quelle fest und
  vergleicht sie mit der gemessenen Erzeugung der letzten 14 Tage; Gewicht = 1 / Abweichung² (eine Quelle mit halb
  so großer Abweichung zählt viermal so stark). Neue Quellen bekommen bis zu 24 aussagekräftigen Stunden das
  mittlere Gewicht. Fällt eine Quelle aus oder rechnet sie nicht so weit voraus (ICON-D2), zählen die übrigen.
  Unter Regelung → Prognose stehen je Quelle Tagessumme, Korrektur, Abweichung und Gewicht, im Diagramm die
  Einzelkurven, im 30-Tage-Vergleich die Treffsicherheit je Quelle.
* **Kalibrierung:** Die Prognose wird mit der gemessenen PV-Erzeugung der letzten 14 Tage verglichen
  (Faktor 0,5–1,5). Abgeregelte Stunden ziehen den Faktor nicht nach unten.
* **Verbrauchsprofil:** durchschnittlicher Hausverbrauch je Stunde, getrennt nach Werktag und Wochenende
  (letzte 14 Tage). Gerechnet wird mit dem **Überschuss** = Prognose − Verbrauch, damit der Eigenbedarf
  möglichst vollständig gedeckt bleibt.
* **Netzladen anpassen:** Bei günstigem Tarif wird nur so weit aus dem Netz geladen, wie der Verbrauch bis zum
  nächsten PV-Überschuss braucht, und Platz für den erwarteten Überschuss freigehalten – höchstens bis
  „Netzladen bis SOC“.
* **Laden verzögern (sonnige Tage):** Solange der restliche Überschuss des Tages die Speicherlücke plus Reserve
  sicher füllt, lädt der Speicher nur Einspeisung über der Einspeisegrenze – weniger Abregelung zu Mittag,
  abends trotzdem voll.
* „Mit diesem Anteil der Prognose planen“ (Standard 80 %) macht die Planung vorsichtig.
* Für beide Anpassungen muss beim Speicher die **Kapazität** eingetragen sein.

**Plausibilität:** Jede Stunde hält das EMS die Prognose fest – als Vortagsprognose (Stand am Vorabend),
Kurzfristprognose (Stand vor Beginn der Stunde) und Modell mit dem eingetretenen Wetter – und vergleicht sie mit der
gemessenen PV-Erzeugung. „Prognose und Messung“ zeigt für die letzten 30 Tage, Woche, Monat oder Jahr Tendenz (zu hoch/zu niedrig), mittlere
Abweichung und den Anteil der Tage innerhalb ±20 %, dazu ein Diagramm und die Werte je Tag; ein Klick auf einen Tag zeigt ihn je Stunde. Weicht auch das Modell
deutlich ab, liegt es an der Anlagenbeschreibung, an nicht eingebundenen Erzeugern oder an Abregelung – nicht am Wetter.
Die Werte bleiben fünf Jahre gespeichert, Wetter und Einzelquellen 400 Tage.
API: `GET /api/forecast/accuracy?days=30` oder `?from=…&to=…`, `GET /api/forecast/day?date=…`.

**Module:** Je Dachfläche lassen sich Datenblattwerte eintragen (Anzahl × Wp = kWp, Wirkungsgrad, Temperaturkoeffizient,
NOCT, Inbetriebnahme und Leistungsverlust je Jahr); leer = typische Werte. Die Modulsuche füllt sie aus einer mitgelieferten
Liste (`ems/data/pv_modules.json.gz`, Quelle CEC/SAM, neu erzeugen mit `python -m ems.pvmodules "CEC Modules.csv"`).
API: `GET /api/pv-modules?q=…`.

**Änderungen an den Dachflächen:** Jede Fläche kann „gültig ab“ und „gültig bis“ haben (leer = unbegrenzt). Bei einem
Modultausch legt „Tausch“ eine neue Zeile ab dem Tauschdatum an und begrenzt die alte bis zum Vortag; die Prognose
nutzt je Tag nur die Flächen, die an diesem Tag gültig waren. Nach dem Speichern einer geänderten Beschreibung fragt
das EMS, ob die bisher protokollierten Prognosewerte unverändert bleiben (Standard, die Änderung gilt ab jetzt) oder
für einen Zeitraum von–bis neu berechnet werden sollen (z. B. nach einem Tippfehler). Neu berechnet wird mit dem damals
gespeicherten Wetter je Ausrichtung; fehlt es, lädt das EMS archivierte Wetterprognosen von Open-Meteo nach
(historical-forecast-api.open-meteo.com, ab 2022). Ohne diese Bestätigung werden ältere Werte nie verändert.
Auch später möglich über „Rückwirkend neu berechnen …“. API: `POST /api/forecast/recalculate {from, to}`.

Übersicht: Prognose im Tagesbild (klassische Ansicht: Kachel „PV-Prognose“ und gestrichelte Linie in „Leistung heute“).
API: `GET /api/forecast` (Prognose, Plan und Wirkung auf die Regelung), `POST /api/forecast/refresh`.

### Hinweise bestätigen und Meldungsarchiv

Hinweise der Analyse, der Wirtschaftlichkeit und zur PV-Bilanz haben ein Kästchen **„Gelesen und bestätigt“** (nur
Administrator). Danach liegen sie unter **Ereignisse → Meldungsarchiv** und werden für alle Benutzer ausgeblendet;
„Wieder anzeigen“ holt sie zurück. Ändert sich der Inhalt deutlich (z. B. neue Datenlücken, Bilanzabweichung um mehr als
20 % und 50 kWh oder mit anderem Vorzeichen), erscheint der Hinweis von selbst wieder. Laufende Störungen und Alarme
lassen sich nicht wegklicken.

### Als App am iPhone oder iPad

Die Oberfläche lässt sich ohne App Store als App ablegen: in Safari öffnen, **Teilen → Zum Home-Bildschirm → Hinzufügen**
(Anleitung auch im Menü unter „Als App installieren“). Sie startet im Vollbild mit eigenem Symbol; der Name unter dem
Symbol ist der Anlagenname (bis 14 Zeichen, sonst „EMS“). In der App einmal neu anmelden. Der Knopf ↻ lädt neu, nach einem
Update erscheint „Neue Version verfügbar“. Ist das EMS nicht erreichbar, zeigt die geöffnete App das an und versucht es
laufend neu. Push-Mitteilungen und einen Start ohne Verbindung gibt es nicht. Nach dem Umstellen auf HTTPS das Symbol löschen und neu anlegen.

### Seitenmenü

In der neuen Ansicht hat das Menü sechs Hauptpunkte; Verlauf liegt unter Energie, Alarme bis System unter „Mehr“.
Unterpunkte sind eingeklappt; offen ist nur die Gruppe der aktuellen Seite. Der Pfeil neben einem Menüpunkt klappt
seine Unterpunkte auf und zu, ohne die Seite zu wechseln. Mit **Menü sortieren** (unten im Menü) lässt sich die
Reihenfolge der Menüpunkte und der Unterpunkte innerhalb ihrer Gruppe ändern – je Benutzer gespeichert, auf allen
Geräten gleich, mit „Zurücksetzen“ wieder im Standard.

### Farben (System → Farben)

Die Farben aller Datenpunkte (PV, Netzbezug, Einspeisung, Speicher-Ladung/-Entladung, Verbrauch, Wallboxen,
Heizung …) lassen sich je Anlage anpassen und gelten für alle Benutzer. Standardmäßig ist die
Speicher-Entladung dunkler als die Ladung, damit beide in den Energie-Säulen gut unterscheidbar sind
(auch bei Farbsehschwäche). „Standard“ bzw. „Alle auf Standard“ stellt die Vorgaben wieder her.

## Logik & Regeln – frei verknüpfbare Funktionen (Regelung → Logik & Regeln)

Für alles, was die automatische Überschussverteilung nicht abdeckt, gibt es frei verknüpfbare **Bausteine**. Jeder
Eingang eines Bausteins ist wahlweise ein Messwert (Anlage, jedes Gerät, Uhrzeit/Wochentag, Strompreis), eine feste
Zahl oder der Ausgang eines anderen Bausteins. So entstehen Ketten wie
„PV-Überschuss → Überschuss-Schalter → Shelly“ oder „Speichertemperatur → Hysterese → UND Zeitplan → Heizstab“.

| Gruppe | Bausteine |
|---|---|
| Vergleich & Logik | Vergleich, Schwellwert mit Hysterese, UND, ODER, Exklusiv-ODER, NICHT, Speicher (Setzen/Rücksetzen), Stromstoß, Flankenimpuls |
| Zeit | Einschalt-/Ausschaltverzögerung, Mindestlaufzeit/-pause, Taktgeber, Wochen-Zeitplan (auch über Mitternacht), Laufzeitzähler |
| Rechnen | Formel (`a`–`d`, `min`, `max`, `clamp`, `x if bedingung else y` …), Minimum/Maximum/Mittelwert/Summe/Median, gleitender Mittelwert, lineares Umrechnen, Begrenzen/Filtern, Energiezähler W → kWh, Handwert, Handschalter, Automatik/Hand |
| Energie | **Überschuss-Schalter** (Leistung, „Einschalten ab“ für eine höhere Schwelle, Ein-/Ausschaltverzögerung, Mindestlaufzeit, Mindestpause, eigene Leistung wird im Betrieb mitgerechnet), Stufenschaltung (auch binär, z. B. 1 kW + 2 kW = 3 kW), PI-Leistungsregler (z. B. Netz auf 0 W über stufenlosen Heizstab), Verbraucherstart einmal täglich mit spätester Startzeit, Legionellenschutz |
| Ausgänge | Gerät schalten (Shelly, Relais, Heizstab voll, Wallbox mit Mindeststrom, Wärmepumpe), Leistung vorgeben (Heizstab in W, Wallbox in W → Ladestrom), SG-Ready-Zustand 1–4, Meldung (Ereignis + Benachrichtigung), Wert bereitstellen (Quelle für den Modbus-Server) |

**Erst ab einer bestimmten Einspeisung schalten:** In der Vorlage „Shelly / Relais bei PV-Überschuss“ das Feld
„Einschalten ab Einspeisung (W)“ ausfüllen, oder im Überschuss-Schalter den Eingang „Einspeisung (Netzbezug negativ)“ und
„Einschalten ab (W)“ setzen. Ausgeschaltet wird, wenn Einspeisung + Leistung des Verbrauchers unter „Halten bis“ fällt.
„Netzleistung“ hat das umgekehrte Vorzeichen (Bezug positiv) und passt hier nicht; der Editor warnt davor.

**Vorlagen** legen fertige Regeln mit wenigen Angaben an: Shelly/Relais bei PV-Überschuss, Heizstab stufenlos statt
Einspeisung, Heizstab mit Relais-Stufen, Wärmepumpe SG-Ready bei Überschuss, Gerät nach Zeitplan, Pool-Pumpe einmal
täglich, Legionellenschutz, Gerät bei günstigem Strompreis, Meldung bei hohem Netzbezug.

**Beispiel Shelly bei PV-Überschuss:** Shelly unter Geräte als „Schalter / Relais“ anlegen und dort *Regelung
freigeben*. Dann Regelung → Logik & Regeln → Vorlage → „Shelly / Relais bei PV-Überschuss“, Gerät und Leistung
(z. B. 800 W) wählen, Speichern. Der Shelly schaltet ein, sobald 60 s lang mindestens 800 W Überschuss vorhanden sind,
und erst aus, wenn im Betrieb weniger als 80 % davon übrig sind – frühestens nach der Mindestlaufzeit.

Regeln:
- Ein Gerät kann von **einem** Ausgangsbaustein gesteuert werden. Es nimmt dann nicht mehr an der automatischen
  Überschussverteilung teil (keine Doppelregelung); wird der Baustein gelöscht, gibt das EMS die Vorgabe frei.
- **Lastgrenzen gelten auch für die Logik:** Lastmanagement (W oder A je Phase am Zähler) und Bezugsgrenze drosseln oder
  schalten logikgesteuerte Geräte nach ihrer Priorität ab; danach gilt eine Sperrzeit. Der Grund steht am Baustein.
- **Neustart:** Schaltzustände, Zählerstände, „heute erledigt“ und die Tage des Legionellenschutzes bleiben erhalten
  (Zähler werden einmal je Minute gesichert). Laufende Verzögerungen und Mittelwerte beginnen neu.
- Geschrieben wird nur, wenn beim Gerät **Regelung freigegeben** ist (neue Geräte sind „nur lesen“).
- Die Logik läuft in jedem Regelzyklus; Live-Werte und Hinweise (z. B. „Mindestlaufzeit noch 120 s“) stehen an
  jedem Baustein. Rückkopplungen sind erlaubt und verwenden den Wert des vorigen Zyklus.
- Fehlt ein Messwert (Gerät offline), behalten Schalt-Bausteine ihren Zustand und Ausgänge schreiben nichts.
- Handwerte, Handschalter und Automatik/Hand lassen sich direkt in der Liste umschalten.
- API: `GET/PUT /api/logic`, `GET /api/logic/catalog`, `GET /api/logic/sources`, `GET /api/logic/status`.

## Home Assistant

Das EMS meldet sich per **MQTT Discovery** in Home Assistant an – ohne YAML und ohne eigene Integration.

1. In Home Assistant das Add-on **Mosquitto broker** installieren und starten, unter *Einstellungen → Personen*
   einen Benutzer für das EMS anlegen (oder einen vorhandenen MQTT-Benutzer verwenden).
2. *Einstellungen → Geräte & Dienste*: die Integration **MQTT** einrichten (wird meist automatisch vorgeschlagen).
3. In der EMS-Oberfläche unter **System → MQTT / Home Assistant**: MQTT aktivieren, als Broker die IP-Adresse von
   Home Assistant, Port 1883, Benutzer und Passwort eintragen, speichern. Die Karte zeigt „verbunden · N Entitäten“.

In Home Assistant erscheinen dann ein Gerät **EMS <Anlagenname>** und darunter jedes EMS-Gerät:

| Bereich | Entitäten |
|---|---|
| Anlage | Netz-, PV-, Speicher-, Haus-, Wallbox- und Heizstab-Leistung, Ladestand, PV-Überschuss (gesamt und für Verbraucher frei), aktuelle Vorgaben |
| Energie-Dashboard | Zählerstände (kWh, `total_increasing`) für Netzbezug, Einspeisung, PV, Speicher geladen/entladen, Haus, Wallboxen, Heizstäbe |
| je Gerät | alle Messwerte (Leistung, Zählerstände, Temperatur, Ströme, Spannungen …), im Assistenten gewählte Zusatzwerte, Verbindung, vom EMS gezählte Energie |
| Wallbox / Heizstab / Schalter | Auswahl **Betriebsart** (z. B. Aus/PV/Min+PV/Sofort), geplante Leistung, Regelstatus |
| Steuerung | Auswahl PV-Regelung und Speicher-Regelung, feste Werte (PV-Grenze, Speicherleistung, Ziel-Netzleistung, Einspeise-/Bezugsgrenze) |
| Vorgaben | Zahlenfelder PV-Grenze (W/%), Einspeisegrenze, Speicherleistung, Ziel-Netzleistung; Taste „Externe Vorgaben löschen“ |

Damit Vorgaben aus Home Assistant wirken, die passende Betriebsart auf **Externe Vorgabe** stellen (geht ebenfalls
aus Home Assistant). Vorgaben aus den Zahlenfeldern gelten, bis sie geändert oder gelöscht werden. Soll ein
Ausfall von Home Assistant auffallen, die Option „Vorgaben aus Home Assistant verfallen nach dem Timeout“ einschalten
und die Vorgabe per Automation regelmäßig senden; nach Ablauf greift das Rückfallverhalten (**Regelung → Externe
Vorgaben**). Betriebsarten und feste Werte aus Home Assistant werden dauerhaft gespeichert.

Die Entitäten-IDs hängen an der Messreihe des Geräts: Wird ein Gerät in der EMS-Oberfläche **ersetzt**, übernimmt
das neue Gerät die Entitäten samt Verlauf in Home Assistant. Gelöschte Geräte verschwinden aus Home Assistant.

Beispiel-Automation (Speicher nachts aus dem Netz laden, Ende über die Taste/Automation „Externe Vorgaben löschen“):

```yaml
- alias: Speicher günstig laden
  triggers: [{trigger: time, at: "02:00:00"}]
  actions:
    - action: select.select_option
      target: {entity_id: select.ems_xxxxxxxx_site_battery_mode}
      data: {option: Externe Vorgabe}
    - action: number.set_value
      target: {entity_id: number.ems_xxxxxxxx_ext_battery_power_w}
      data: {value: 3000}
```

(`xxxxxxxx` ist die Kennung der EMS-Installation; die genauen IDs zeigt Home Assistant beim Gerät.)

## API & Schnittstellen (Menüpunkt „API“)

Die Seite **API** zeigt alle Anbindungen auf einen Blick (smart1, EG-Austria, eg.info, EMS-REST-API, Loxone, MQTT) und
enthält die Einrichtung des smart1-Portals.

### smart1-Portal

Über die CSV-Export-API des smart1-Portals übernimmt das EMS die 5-Minuten-Werte der Zähler einer Anlage als
Stundenenergie in die Energiestatistik – für alle Tage, an denen das EMS selbst noch nicht gemessen hat (typisch: die
Jahre vor dem EMS). Damit rechnen Energie- und Wirtschaftlichkeitsseite ab Inbetriebnahme der Anlage. Eigene
Messungen des EMS werden nie überschrieben; „Import entfernen“ löscht die übernommenen Tage wieder.

1. Im smart1-Portal unter *Konfiguration → Mein Profil* einen API-Schlüssel erzeugen und speichern.
2. Unter **API** einfügen und verbinden, Anlage wählen.
3. Unter **Geräte → Zuordnung** den Zählern eine Verwendung zuordnen (PV-Erzeugung, Netzbezug, Einspeisung, ggf. Hausverbrauch und Speicher);
   das EMS schlägt sie anhand der Namen vor. Ohne Verbrauchszähler wird der Verbrauch berechnet.
4. „Importieren ab“ wählen (leer = letzte 365 Tage) und importieren. Danach lädt das EMS alle 6 h nach.

**Unvollständige Tage:** Wurde ein Speicher oder Wechselrichter im smart1 erst später angelegt, stimmt seine Bilanz davor nicht
(nachts kein Verbrauch, zu wenig PV). Das EMS erkennt solche Tage und behält dort die Tageswerte eines Datei-Imports, z. B. aus
Solar.web. Gibt es keine, verteilt es den Verbrauch des Tages gleichmäßig auf die Stunden. Wie viele Tage das betrifft, steht beim
smart1-Portal unter **API**.

## Modbus-Server – das EMS als zentrales Modbus-Relay (API → Modbus-Server)

Alle Werte, die das EMS einliest, stellt es anderen Systemen per **Modbus TCP** bereit – z. B. Loxone, ioBroker,
Home Assistant, SPS oder Visualisierungen. So muss nur das EMS die Geräte abfragen; die anderen Systeme lesen
gesammelt an einer Stelle.

- **Lesen:** Funktion 3 (Holding) und 4 (Input) liefern dieselben Register.
- **Externe Vorgaben schreiben (optional):** Mit „Externe Vorgaben per Modbus annehmen“ nimmt der Server Funktion 6
  und 16 auf den Registern der Gruppe „Externe Vorgaben (schreibbar)“ an (Block 400): Speicherleistung
  (+ laden / − entladen, W), Ziel-Netzleistung (W), PV-Grenze (W oder %), Einspeisegrenze (W). Sie wirken wie die
  Vorgaben per REST/MQTT – also nur in der Betriebsart „Externe Vorgabe“ – und verfallen nach der eingestellten Zeit
  (Regelung → Externe Vorgaben); die Steuerung schreibt sie daher regelmäßig neu. Der Kennwert „nicht verfügbar“
  (0x8000 / 0x80000000 / NaN) löscht eine Vorgabe. 32-Bit-Werte in einem Befehl (Funktion 16) schreiben. Alle anderen
  Register bleiben schreibgeschützt (Ausnahme 2), Werte außerhalb des Bereichs werden abgewiesen (Ausnahme 3).
  Modbus kennt keine Anmeldung – Schreiben daher möglichst auf die IP-Adressen der Steuerungen beschränken.
- **Port** 502 (Standard) oder ein freier Port wie 1502; Unit-ID einstellbar, auf Wunsch Antwort auf jede Unit-ID.
- **Werte:** Lebenszeichen (Sekundenzähler) und Geräte online, Anlage (Netz, PV, Speicher, Hausverbrauch,
  Wallboxen, Heizstäbe, Überschuss, Vorgaben, Ladezustand), Energie der Anlage in kWh, je Gerät Online-Status,
  Messwerte, gewählte Sensoren und die vom EMS gezählte Energie. Netzleistung und Speicherleistung gibt es zusätzlich
  getrennt als nicht-negative Werte (Bezug/Einspeisung, Laden/Entladen) für Systeme, die Leistung selbst zu Energie
  aufsummieren. Geräte werden über ihre Messreihe zugeordnet: ein über „Ersetzen“ getauschtes Gerät behält seine Register.
- **Registervergabe:** „Automatisch vergeben“ legt alles in festen Blöcken an (0 System, 100 Anlage, 200 Energie der
  Anlage, 300 Logik, 400 externe Vorgaben, ab 1000 je Gerät 100 Register). „Automatisch ergänzen“ nimmt neue Geräte/Werte auf und behält alle
  bestehenden Adressen. „Werte auswählen“ übernimmt nur die gewünschten Werte. Adresse, Bezeichnung, Datentyp
  (int16, uint16, int32, uint32, float32), Faktor und Einheit sind jederzeit änderbar; doppelt belegte Register
  werden markiert und nicht gespeichert. Die **Bezeichnung** folgt den Geräteeinstellungen: Wird ein Gerät, ein Messwert
  oder ein Logikbaustein umbenannt, ändert sich der Name von selbst. Ein selbst eingetragener Name bleibt; Feld leeren und
  speichern macht ihn wieder automatisch. Einträge von entfernten Geräten bleiben stehen und sind gekennzeichnet.
- **Fronius-Unterzähler:** Smart Meter im Verbrauchszweig melden Verbrauch negativ. Das EMS erkennt das nach den ersten gemessenen
  Wattstunden und setzt beim Gerät einmalig „Vorzeichen umdrehen“ (steht im Ereignisprotokoll, jederzeit änderbar).
- **Kodierung:** Rohwert = Wert × Faktor (gerundet), 32-Bit-Werte standardmäßig mit höherwertigem Wort zuerst.
  Vorschlag: Leistung int32 × 1 (W), Energie uint32 × 1000 (kWh mit 3 Nachkommastellen), Ladezustand und
  Temperatur int16 × 10. Ist ein Gerät offline, wird 0 oder wahlweise ein Kennwert (0x8000…, NaN) gesendet.
- **Export:** Registerliste als CSV und JSON sowie fertige Vorlagen für **Home Assistant** (YAML für
  `configuration.yaml`), **ioBroker** (Import-Tabelle für den Modbus-Adapter, Holding-Register) und **Loxone**
  (Modbus-Server-Vorlage als XML, Werte mit Faktor und Einheit bereits umgerechnet, Leistungen in kW; externe Vorgaben in W).

Adressen sind 0-basiert wie im Modbus-Telegramm (manche Programme zählen ab 1). Damit das EMS ohne Root-Rechte
Port 502 öffnen darf, enthält die systemd-Einheit `AmbientCapabilities=CAP_NET_BIND_SERVICE` (kommt mit dem Update).

## Loxone (API → Loxone)

Verbindet das EMS mit einem Loxone Miniserver, in beide Richtungen:

| Funktion | In Loxone Config |
|---|---|
| **Werte abfragen**: Anlage, Energie, Geräte, Betriebsarten, Preise, PV-Prognose, Logik, Alarme | Virtueller HTTP Eingang, Vorlage `VI_EMS_Werte.xml` |
| **Werte per UDP**: Änderungen im eingestellten Takt, alles einmal je Minute | Virtueller UDP Eingang, Vorlage `VIU_EMS_Werte.xml` |
| **Einzelne Werte direkt schreiben** | virtueller Eingang (Name oder UUID) oder API-Connector: `Texteingang!Baustein;Eingang` sendet `SET(Baustein;Eingang;Wert)` |
| **EMS steuern**: externe Vorgaben, Betriebsarten der Anlage und der Verbraucher, Handwerte und Handschalter der Logik | Virtueller Ausgang, Vorlage `VO_EMS_Befehle.xml` |
| **Loxone-Bausteine als EMS-Geräte**: Zähler, Schalter, Heizstab, Wallbox, SG-Ready | Geräte → Gerät hinzufügen, Hersteller „Loxone“ |
| **Modbus TCP** | Vorlage unter API → Modbus-Server |

- **Zugang:** Loxone meldet sich mit einem eigenen API-Key an (in der Vorlage als Passwort in der Adresse). Befehle müssen
  unter „Werte und Befehle“ freigegeben sein. Einstellungen, Freigaben und Netzbetreiber-Vorgaben sind nicht änderbar.
- **Externe Vorgaben** verfallen wie bei REST und MQTT und müssen regelmäßig gesendet werden; auf Wunsch gelten sie, bis
  Loxone sie ändert.
- **Betriebsarten** sind Zahlen, die Bedeutung steht in der Bezeichnung (z. B. 0 Aus, 1 PV, 2 Min+PV, 3 Sofort).
- **Gerät offline:** Seine Werte fehlen in der Antwort, Loxone behält den letzten Stand. Zur Kontrolle dient „online“.
- **Einheiten:** Antworten mit kW/kWh rechnet das EMS um. Ohne Einheit gelten Leistungen als kW (je Gerät abschaltbar) und
  Zählerstände als kWh.
- **Anmeldung am Miniserver:** Nach einer Ablehnung wartet das EMS 5 Minuten, damit der Miniserver es nicht sperrt.

## Externe Vorgaben (Direktvermarkter, Node-RED, eigene Skripte …)

Vorgaben kommen per REST, MQTT oder Modbus TCP (siehe Modbus-Server) – alle drei Wege wirken gleich.

Unter **API → API-Keys** für jedes externe System einen eigenen, benannten Schlüssel erzeugen (z. B. „Home
Assistant“, „Direktvermarkter“). Er wird nur einmal angezeigt; gespeichert ist nur ein Hash. Die Liste zeigt, wann jeder
Schlüssel zuletzt verwendet wurde. Wird einer gelöscht, bleiben die anderen gültig. Der API-Key früherer Versionen wird
beim Update als „Bisheriger API-Key“ übernommen und gilt weiter.

Vorgaben verfallen nach `timeout_s` und müssen regelmäßig gesendet werden:

```bash
curl -X POST http://ems:8080/api/setpoints -H 'X-API-Key: <key>' -H 'Content-Type: application/json' \
     -d '{"pv_limit_pct": 60, "battery_power_w": -3000}'
curl -X PUT  http://ems:8080/api/modes -H 'X-API-Key: <key>' -H 'Content-Type: application/json' \
     -d '{"pv_mode": "export_limit", "max_export_w": 0, "battery_mode": "self_consumption"}'
curl http://ems:8080/api/status -H 'X-API-Key: <key>'
```

MQTT (unter **System → MQTT** einschalten, `topic_prefix: ems`):

| Topic | Richtung | Inhalt |
|---|---|---|
| `ems/status` | ← | kompletter Status als JSON |
| `ems/site/<wert>`, `ems/device/<id>/<wert>` | ← | Anlagen- und Gerätewerte |
| `ems/set/pv_limit_w` · `pv_limit_pct` · `export_limit_w` · `battery_power_w` · `grid_target_w` | → | Zahl, leer = löschen |
| `ems/set/mode/pv_mode` · `battery_mode` · `max_export_w` · … | → | Betriebsart ändern |
| `ems/ha/site`, `ems/ha/device/<id>` | ← | Zustand als JSON (für Home Assistant, retained) |
| `ems/ha/set/<vorgabe>` · `ems/ha/set/mode/<name>` · `ems/ha/device/<id>/mode` | → | Befehle aus Home Assistant (Vorgaben ohne Verfall) |

## Modbus-Scanner (Geräte → Modbus-Scanner)

Sucht in einem Gerät nach vorhandenen Registern – für unbekannte Geräte oder um bei bekannten Geräten weitere
Werte zu finden. Nur lesend (FC 1–4).

1. **Suche:** IP-Adresse, Port, Unit-IDs (z. B. `1, 3-5`) und Adressbereiche je Registerart angeben (Vorlagen für
   übliche Bereiche). Meldet das Gerät für einen Block „ungültige Adresse“, wird der Block geteilt, bis die einzelnen
   Register eingegrenzt sind („gründlich“, Standard; für sehr große Bereiche abschaltbar). Unit-IDs, die nicht
   antworten, werden übersprungen. Fragt das EMS das Gerät schon ab, nutzt der Scanner dessen Verbindung mit.
   Bekannte Geräte (Profilkennungen, SunSpec) und Texte im Gerät (Hersteller, Modell, Seriennummer) werden angezeigt.
2. **Auswerten:** Tabelle mit Hex, u16, i16, Text und 32-Bit-Deutung (f32/u32/i32, Wortfolge wählbar).
   „Werte neu lesen“ markiert veränderliche Register – meist Messwerte. Optional ein vorhandenes Profil zum Vergleich
   einblenden; bekannte Adressen erscheinen dann mit Namen.
3. **Profil erstellen:** Register auswählen, mit Datentyp übernehmen, benennen (Bezeichnung, Faktor, Einheit) und
   den Werten der Anlage zuordnen (PV-Leistung, Netzleistung, Zählerstände …, Vorzeichen umkehrbar oder als Ausdruck).
   Ein vorhandenes Profil kann als Vorlage dienen. Gespeicherte Profile liegen als YAML im Ordner `profiles` neben der
   Datenbank (bleibt bei Updates erhalten, Präfix `eigen_`), erscheinen unter „Gerät hinzufügen“ und lassen sich
   bearbeiten, als YAML herunterladen oder löschen. „Gerät anlegen“ öffnet den Assistenten mit Adresse und Unit-ID.

## Eigenes Geräteprofil

YAML-Datei in `ems/profiles/` oder einem Verzeichnis aus `profile_dirs` (in `config.yaml`) anlegen. Danach steht
das Gerät im Assistenten zur Auswahl. Vorlagen: `sim_hybrid.yaml` (Hybrid-WR), `siemens_pac2200.yaml` (Zähler),
`alfen.yaml` (Wallbox), `fronius_ohmpilot.yaml` (Heizstab), `modbus_relay.yaml` (Schalter).

```yaml
name: Mein Wechselrichter
vendor: Hersteller
kind: hybrid                  # inverter | hybrid | ems | meter | wallbox | heater | switch | heatpump
verified: false
hint: "Hinweis für den Assistenten"
defaults: {unit_id: 1, port: 502, word_order: big}
params:                       # erscheinen als Eingabefelder im Assistenten
  base: {label: "Basisadresse", default: 100, type: int}
points:                       # addr 0-basiert (auch Ausdruck über params); type u16|i16|u32|i32|f32|u64|f64|str|bool
  p_ac:   {addr: "base", type: i32}
  p_bat:  {addr: "base + 10", type: i16}      # Hersteller: + = Entladen
  soc:    {addr: 112, type: u16, scale: 0.1, fc: input, label: "Ladestand", uom: "%"}
  temp:   {addr: 120, type: i16, scale: 0.1, unit: 2, optional: true}   # unit = Modbus-Unit-ID (Zahl), uom = Anzeigeeinheit
values:                       # kanonische Werte: Punktname, Zahl oder Ausdruck
  ac_power: p_ac
  battery_power: "-p_bat"     # EMS-Konvention: + = Laden
  battery_soc: soc
controls:                     # pv_limit {watts,pct,rated} | battery_power {watts} | charge {enabled,amps,phases}
  pv_limit:                   # power {watts,stage} | switch {on}
    write:   [{addr: 200, type: u16, value: "pct * 10"}]
    release: [{addr: 200, type: u16, value: 1000}]
    refresh_s: 60
    min_write_s: 5            # optional: Mindestabstand zwischen zwei Befehlen laut Hersteller
discovery:                    # optional: Erkennung bei der Netzwerksuche
  - {port: 502, unit_ids: [1], read: {addr: 30000, type: str, count: 8}, match: "contains(value, 'XYZ')"}
```

Ausdrücke: Arithmetik, Vergleiche, Bit-Operationen, `x if c else y`, `min max abs round clamp nz iec bit contains`.
Sie werden sicher ausgewertet, ohne `eval`.

## Entwicklung

```bash
python3 -m venv venv && . venv/bin/activate
pip install -e ".[dev]"
pytest                                          # Unit-, API- und End-to-End-Tests mit Simulator
printf 'database: ./dev.db\nsystem: {demo: true}\n' > dev.yaml
python -m ems -c dev.yaml                       # http://localhost:8080/
```

```
ems/
  app.py                 Anwendungskern: Geräte zur Laufzeit, Einstellungen, Demo
  api.py, static/        REST-API, Weboberfläche (Preact + htm, uPlot – ohne Build-Schritt)
  db.py, auth.py         SQLite, Benutzer und Sitzungen
  permissions.py         Rechte je Menüpunkt: Zuordnung aller Schnittstellen und Einstellungen
  recorder.py            Energie- und Verlaufsaufzeichnung, Auswertung
  notify.py              Alarme und Benachrichtigungen
  discovery.py           Netzwerksuche
  control/controller.py  Regelzyklus PV/Speicher, externe Vorgaben
  control/flex.py        Wallboxen, Heizstäbe, Schalter, Lastmanagement
  control/allocator.py   Aufteilung PV-Grenze / Speicherleistung
  drivers/               SunSpec, YAML-Profile, HTTP-Geräte (Shelly, go-e, Fronius)
  profiles/*.yaml        Registerkarten
sim/simulator.py         Anlagensimulator (eigener Modbus-TCP-Server)
deploy/, proxmox/        Installer, systemd-Unit, Proxmox-VM-Skript
```

Mitgelieferte Bibliotheken: Preact/htm und uPlot (MIT bzw. Apache-2.0, siehe `ems/static/vendor/LICENSES.txt`).
Lizenzhinweise zu übernommenen Community-Registerkarten stehen in `THIRD_PARTY_NOTICES.md`.

## Leistung

- **Auswertungen** (Energie, Verlauf, Analyse, Wirtschaftlichkeit) lesen über eigene Datenbankverbindungen in eigenen
  Threads. Regelung und Aufzeichnung laufen währenddessen weiter.
- **Wirtschaftlichkeit**: Das Ergebnis wird nach dem Start und nach geänderten Eingaben im Hintergrund vorausberechnet.
  Geänderte Einstellungen, Preise, Gutschriften und nachgetragene Energie gelten sofort; der laufende Tag wird beim
  Öffnen im Hintergrund nachgeführt. Der Zeitpunkt steht auf der Seite („Berechnet: …“).
- **Übertragung**: Oberfläche und Antworten der Schnittstelle werden komprimiert (gzip), wenn der Browser es kann.
- **Verdeckte Browser-Tabs** fragen nichts ab. Beim Zurückkehren werden die Werte sofort erneuert.
- **Viele Einzelanfragen** (z. B. smart1 local mit 40 Werten): Im Geräteprofil lässt sich je Wert mit `every_s` festlegen,
  dass er seltener gelesen wird. Regelgrößen kommen in jedem Zyklus.

## Grenzen

- Herstellerprofile sind nicht am echten Gerät verifiziert (siehe oben).
- SMA Energy Meter (Speedwire) und Modbus RTU direkt (ohne TCP-Gateway) werden noch nicht unterstützt.
- Die abgeregelte PV-Leistung für das Überschussladen wird aus der Nennleistung geschätzt.
- Zeitpläne (Abfahrtszeit) für Wallboxen gibt es noch nicht; den Fahrzeug-SOC gibt es nur, wenn Wallbox und Fahrzeug
  ihn melden (ISO 15118 / OCPP-Messgröße SoC).
- Plug & Charge: das EMS prüft die Vertrags-ID, stellt aber keine Zertifikate aus (keine V2G-PKI).
