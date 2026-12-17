# Wechselrichter aus evcc übernehmen

Die Dateien `ems/profiles/evcc_*.yaml` werden automatisch aus den Gerätevorlagen von
[evcc](https://github.com/evcc-io/evcc) (MIT-Lizenz) erzeugt. Nicht von Hand ändern – bei Bedarf eine
eigene Registerkarte ohne `evcc_`-Präfix anlegen.

## Neu erzeugen

```bash
git clone --depth 1 https://github.com/evcc-io/evcc.git /tmp/evcc
mkdir -p /tmp/evcc/cmd/emsdump && cp tools/evcc/dump/main.go /tmp/evcc/cmd/emsdump/
(cd /tmp/evcc && GOTOOLCHAIN=auto go build -o /tmp/emsdump ./cmd/emsdump)
/tmp/emsdump > /tmp/rendered.json
python3 -I tools/evcc/convert.py /tmp/rendered.json /tmp/evcc ems/profiles > /tmp/evcc-report.json
```

`main.go` rendert jede Meter-Vorlage mit evcc selbst für die Verwendungen `grid`, `pv` und `battery`
(Modbus TCP, Standard-Port und -ID der Vorlage). Pflichtparameter erhalten Platzhalterwerte, die der
Konverter wieder als Parameter der Registerkarte einsetzt (z. B. „Max. AC-Leistung“).
Der Bericht `evcc-report.json` listet übernommene und ausgelassene Vorlagen mit Grund.

## Was übernommen wird

| evcc | EMS |
|---|---|
| grid: power, energy, returnenergy, currents/voltages/powers | grid_power, energy_import_wh, energy_export_wh, Phasenwerte |
| pv: power, energy, maxacpower | pv_power, energy_total_wh, rated_power |
| battery: power (+ = Entladen), soc, maxcharge/dischargepower | battery_power (+ = Laden), battery_soc, max_charge_w/max_discharge_w |
| battery: batterymode | Steuerung `battery_mode` (1 Normal, 2 Entladen sperren, 3 Laden aus dem Netz, 5 Entladen) |
| pv: curtail | Steuerung `pv_limit` (Einspeisung in % der Nennleistung) |

Quellen `modbus`, `const` und `calc` (add, mul, div, min, max, abs, sign) werden umgesetzt; beim Schreiben
`sequence`, `switch`, `watchdog` (→ zyklisches Wiederholen), `ignore` und `sleep`.
Nicht übernommen: Skripte (`go`, `js`), HTTP/Cloud, MQTT, herstellereigene Protokolle (SMA Speedwire, E3/DC RSCP,
RCT, LG, Tesla, GoodWe UDP …). SunSpec-Geräte nutzen den eingebauten SunSpec-Treiber
(Katalogeinträge für Fronius Argeno/Verto Plus, Kostal Plenticore, SolarEdge, Enphase).
