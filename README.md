# EMS – herstellerunabhängiges Energie-Management-System

Regelt PV-Wechselrichter, Hybrid-Wechselrichter und Batteriespeicher verschiedener Hersteller
**gemeinsam** über Modbus TCP. Läuft als systemd-Dienst, z. B. in einer Ubuntu-VM unter Proxmox.

## Funktionen

- **Abfrage** aller Geräte per Modbus TCP, parallel, mit gemeinsam genutzten Verbindungen bei Gateways
- **SunSpec mit Auto-Erkennung** (Modelle 1, 101–103, 111–113, 120, 123, 124, 160, 201–204, 211–214)
  für Fronius, SolarEdge, SMA (Unit 126), Kostal Plenticore (Port 1502, Unit 71), KACO, ABB/FIMER u. a.
- **YAML-Geräteprofile** für herstellerspezifische Registerkarten: Huawei SUN2000, Sungrow SH/SG,
  SMA nativ, GoodWe ET/EH, Victron GX, Deye/Sunsynk und Eastron SDM630. Eigene Profile lassen sich ohne Programmierung ergänzen.
- **PV-Leistungsregelung**: feste Grenze, externe Vorgabe (W oder %) oder Einspeisebegrenzung bzw. Nulleinspeisung
  am Netzanschlusspunkt (geschlossener Regelkreis)
- **Batteriesteuerung** über alle Hybrid-WR hinweg: Eigenverbrauchsoptimierung, feste Leistung, externe
  Vorgabe, Peak Shaving (Bezugsgrenze)
- **Herstellerunabhängige Aufteilung**:
  - PV: proportional zur Nennleistung. Verschattete WR geben ungenutzte Anteile an andere ab.
  - Batterie: nach Lade-/Entladeleistung, mit SOC-Ausgleich und Beachtung der SOC-Grenzen.
- **Sicherheit**: Failsafe bei Ausfall des Netzzählers, Verfall externer Vorgaben (Timeout + Fallback),
  SunSpec-Revert-Timeout im Wechselrichter, Freigabe aller Vorgaben beim Beenden, Totband gegen Schreibflut
- **Schnittstellen**: REST-API (`/docs`), Web-Dashboard, MQTT (lesen und schreiben), Prometheus `/metrics`
- **Simulator** zum Testen ohne Hardware

## Schnellstart mit Simulator

```bash
python3 -m venv venv && . venv/bin/activate
pip install -e ".[dev]"
python -m sim.simulator --port 5020 &          # simulierte Anlage (SunSpec-WR, Hybrid, Zähler)
python -m ems -c config/sim.yaml               # EMS starten
# Dashboard: http://localhost:8080/   API-Doku: http://localhost:8080/docs
pytest                                         # Unit- und End-to-End-Tests
```

## Installation auf Proxmox (automatisch, mit Menü)

In der **Shell des Proxmox-Hosts** (als root) ausführen:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/gmbh07/ems/main/proxmox/ems-vm.sh)"
```

Das Skript führt durch ein Menü und erledigt den Rest automatisch:

1. **Standard oder Erweitert**:
   - Standard: Ubuntu 24.04, 2 Kerne, 2 GiB RAM, 16 GiB Disk, `vmbr0`, DHCP.
   - Erweitert: VM-ID, Ubuntu-Version, Maschinentyp, Disk/Cache, Hostname, CPU, RAM, Bridge, MAC, VLAN, MTU,
     feste IP, Benutzer, Passwort, SSH-Key, EMS-Port und Branch.
2. **Demo-Modus** wählbar: Ein Anlagensimulator läuft mit, damit du das EMS ohne echte Geräte ausprobieren kannst.
3. Auswahl des Speichers für die VM-Festplatte. Für die automatische Installation braucht Proxmox einen Speicher
   mit Inhaltstyp „Snippets“. Fehlt der, bietet das Skript an, ihn auf `local` zu aktivieren.
4. Es lädt das offizielle Ubuntu-Cloud-Image, prüft die SHA256-Prüfsumme und legt die VM mit Cloud-Init an
   (QEMU-Guest-Agent, Autostart, Tag `ems`).
5. Beim ersten Start installiert Cloud-Init das EMS in der VM. Das Skript wartet, bis alles läuft, und zeigt dann
   **Dashboard-Adresse, Benutzer und Passwort** an.

Schlägt ein Schritt fehl, wird die halbfertige VM wieder entfernt. Probelauf ohne Änderungen:
`EMS_DRY_RUN=1 bash ems-vm.sh`. Ohne Menü mit Standardwerten: `bash ems-vm.sh --defaults`.

### Einstellungen, Updates, Demo-Modus – in der VM

```bash
sudo ems-setup
```

Das Menü bietet: EMS aktualisieren · Demo-Modus ein/aus · Port ändern · Konfiguration bearbeiten (mit Prüfung) ·
Dienst neu starten · Status · Log · Deinstallieren.

### Manuelle Installation (jedes Ubuntu 22.04/24.04, auch LXC)

```bash
git clone https://github.com/gmbh07/ems.git && cd ems
sudo ./deploy/install.sh                          # mit Menü
sudo ./deploy/install.sh --unattended [--demo]    # ohne Rückfragen
# oder direkt:
curl -fsSL https://raw.githubusercontent.com/gmbh07/ems/main/deploy/install.sh | sudo bash -s -- --unattended
```

Weitere Optionen: `--update`, `--port N`, `--no-demo`, `--status`, `--uninstall [--purge]`.
Eine frische Installation startet bewusst im **Nur-Lesen-Modus** (keine Geräte, beide Regelungen `off`).

## Inbetriebnahme – wichtig

1. **Erst nur lesen**: `pv_control.mode: off` und `battery_control.mode: off`. Dann im Dashboard
   bzw. unter `/api/devices/<id>` (inkl. Rohwerten) prüfen, ob alle Werte plausibel sind und die Vorzeichen stimmen
   (Netz: + Bezug, Batterie: + Laden). Falls nicht: `invert_grid` setzen oder das Profil korrigieren.
2. **Profile prüfen**: Alle Herstellerprofile außer dem Simulator sind als `verified: false` markiert.
   Die Registeradressen stammen aus Herstellerdokumentationen und Community-Integrationen. Firmware-Stände
   unterscheiden sich, deshalb vor dem Aktivieren der Steuerung mit der aktuellen Modbus-Dokumentation des
   Herstellers abgleichen. Nach erfolgreichem Test `verified: true` setzen.
3. **Steuerung freischalten**: Bei vielen Geräten muss die externe Steuerung erst aktiviert werden:
   - Fronius: Modbus TCP aktivieren, „Wechselrichter-Steuerung über Modbus" zulassen, SunSpec-Modelltyp „int + SF"
     oder „float"
   - SMA: Modbus-Server aktivieren, Netzsystemdienste auf „Wirkleistungsvorgabe über Kommunikation" stellen
   - Huawei: Modbus TCP am SDongle bzw. in der FusionSolar-App freigeben (Zugriff „uneingeschränkt")
   - Sungrow: Zugriff über WiNet-S/LAN, Port 502
   - Victron: Modbus TCP am GX aktivieren, ESS-Modus
4. **Netzzähler**: Für Einspeisebegrenzung und Eigenverbrauch braucht es genau einen Zähler am Netzanschlusspunkt
   (`grid_meter: true`). Das kann ein eigenständiger Zähler oder der Zähler eines Hybrid-WR sein.
5. **Konflikte vermeiden**: Die herstellereigene Einspeisebegrenzung bzw. das eigene Energiemanagement nur dann aktiv lassen,
   wenn es als Rückfallebene gewollt ist (etwa auf eine etwas höhere Grenze gesetzt). Zwei Regler auf dieselbe
   Größe arbeiten gegeneinander.

## Betriebsarten

| PV (`pv_control.mode`) | Wirkung |
|---|---|
| `off` | keine Begrenzung (Vorgaben werden freigegeben) |
| `fixed` | Gesamtgrenze `fixed_limit_w`, aufgeteilt auf alle steuerbaren WR |
| `external` | Vorgabe per REST/MQTT (`pv_limit_w` oder `pv_limit_pct`), Fallback nach Timeout |
| `export_limit` | Regelung auf `site.max_export_w` am Netzanschluss (0 = Nulleinspeisung) |

| Batterie (`battery_control.mode`) | Wirkung |
|---|---|
| `off` | Speicher regeln selbst |
| `self_consumption` | alle Speicher gemeinsam regeln auf Netzleistung `grid_target_w` |
| `fixed` | feste Gesamtleistung `fixed_power_w` (+ laden / − entladen) |
| `external` | Vorgabe per REST/MQTT (`battery_power_w`) |

Eine externe PV-Grenze (`pv_limit_w`/`pv_limit_pct`) wirkt in jedem Modus als zusätzliche Obergrenze,
z. B. für Signale vom Netzbetreiber oder Direktvermarkter. `site.max_import_w` begrenzt den Netzbezug in jedem Modus
außer `off` über die Batterie.

## Externe Vorgaben

REST (Werte verfallen nach `external.timeout_s` und müssen deshalb regelmäßig gesendet werden):

```bash
curl -X POST http://ems:8080/api/setpoints -H 'Content-Type: application/json' \
     -d '{"pv_limit_pct": 60, "battery_power_w": -3000}'
curl -X PUT  http://ems:8080/api/modes -H 'Content-Type: application/json' \
     -d '{"pv_mode": "export_limit", "max_export_w": 0, "battery_mode": "self_consumption"}'
curl http://ems:8080/api/status
```

MQTT (`topic_prefix: ems`):

| Topic | Richtung | Inhalt |
|---|---|---|
| `ems/status` | ← | kompletter Status als JSON |
| `ems/site/grid_power`, `…/pv_power`, … | ← | Anlagenwerte |
| `ems/device/<id>/<wert>` | ← | Gerätewerte |
| `ems/set/pv_limit_w` · `pv_limit_pct` · `export_limit_w` · `battery_power_w` · `grid_target_w` | → | Zahl, leer = löschen |
| `ems/set/mode/pv_mode` · `battery_mode` · `max_export_w` · … | → | Betriebsart ändern |

## Eigenes Geräteprofil

Lege eine YAML-Datei in `ems/profiles/` oder einem Verzeichnis aus `profile_dirs` an.
`ems/profiles/sim_hybrid.yaml` ist die einfachste Vorlage.

```yaml
name: Mein Wechselrichter
vendor: Hersteller
kind: hybrid                  # inverter | hybrid | meter
verified: false
defaults: {unit_id: 1, word_order: big, request_delay_ms: 0}
points:                       # Rohregister: addr (0-basiert), type u16|i16|u32|i32|f32|u64, fc holding|input, scale
  p_ac:   {addr: 100, type: i32}
  p_bat:  {addr: 110, type: i16}          # Hersteller: + = Entladen
  soc:    {addr: 112, type: u16, scale: 0.1}
values:                       # kanonische Werte: Punktname, Zahl oder Ausdruck
  ac_power: p_ac
  battery_power: "-p_bat"     # auf EMS-Konvention (+ = Laden) umrechnen
  battery_soc: soc
  rated_power: 10000
controls:
  pv_limit:                   # Variablen: watts, pct, rated + alle gelesenen Werte
    write:   [{addr: 200, type: u16, value: "pct * 10"}]
    release: [{addr: 200, type: u16, value: 1000}]
    refresh_s: 60             # zyklisch neu schreiben (Watchdog im Gerät)
  battery_power:
    write:
      - {addr: 300, type: u16, value: "1 if watts > 0 else 2 if watts < 0 else 0"}
      - {addr: 301, type: u16, value: "abs(watts)", when: "watts != 0"}
    release: [{addr: 300, type: u16, value: 0}]
```

In Ausdrücken sind Arithmetik, Vergleiche, Bit-Operationen, `x if c else y` sowie `min max abs round clamp nz` erlaubt.
Ausdrücke werden sicher ausgewertet, ohne `eval`.

## Architektur

```
ems/
  modbus.py              Verbindungen (Pool, Lock, Reconnect), Kodierung (u16…f64, Wortreihenfolge, NaN)
  drivers/sunspec.py     SunSpec mit Modellerkennung
  drivers/profile_driver.py  YAML-Profile
  profiles/*.yaml        Registerkarten
  device.py              Gerät: Zustand, Online-Erkennung, Totband/Refresh beim Schreiben
  control/controller.py  Regelzyklus, Betriebsarten, externe Vorgaben
  control/allocator.py   Aufteilung PV-Grenze / Batterieleistung
  api.py, static/        REST, Dashboard, /metrics
  mqtt.py                MQTT
sim/simulator.py         Anlagensimulator (eigener Modbus-TCP-Server)
deploy/                  systemd-Unit, Installationsskript
```

## Grenzen / nächste Schritte

- Profile außer dem Simulator sind **nicht am echten Gerät verifiziert** (siehe oben).
- SMA Energy Meter / Home Manager (Speedwire/UDP) und Modbus RTU direkt (ohne TCP-Gateway) werden noch nicht unterstützt.
- Batteriesteuerung über SunSpec-Modell 124 folgt der Fronius-Semantik und ist bei anderen Herstellern zu prüfen.
- Laufzeitänderungen über `/api/modes` sind nicht persistent; dauerhaft in `config.yaml` eintragen.
- Denkbare Erweiterungen: Zeitreihen-Speicherung (InfluxDB), Tarif- und Prognose-Steuerung, Wallbox-Einbindung (OCPP/Modbus),
  Authentifizierung für das Dashboard.
