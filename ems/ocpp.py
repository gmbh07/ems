"""OCPP – das EMS als Zentrale (Central System / CSMS) für Wallboxen, OCPP 1.6J und 2.0.1.

Die Wallbox verbindet sich selbst per WebSocket mit dem EMS:
    ws://<EMS-Adresse>:<Port>/ocpp/<Ladepunkt-ID>
Die Version wird beim Verbindungsaufbau ausgehandelt (Subprotokoll ocpp2.0.1 bzw. ocpp1.6).
Das EMS nimmt Statusmeldungen und alle Messwerte an und steuert den Ladestrom über SetChargingProfile
(TxDefaultProfile, Einheit Ampere). Ladestrom 0 A pausiert die Ladung, ClearChargingProfile gibt frei.

Kennungen (Ladekarte, Autocharge, eMAID) prüft die Fahrzeugverwaltung (`OcppServer.authorize`).

ISO 15118: Bei OCPP 2.0.1 meldet die Wallbox die Ladewünsche des Fahrzeugs (NotifyEVChargingNeeds: Energiebedarf,
Abfahrtszeit, SOC, Akkukapazität, Strom-/Spannungs-/Leistungsgrenzen). Bei OCPP 1.6 kommen Plug-&-Charge-Nachrichten
per DataTransfer (org.openchargealliance.iso15118pnc). Die Vertrags-ID (eMAID) wird wie eine Ladekarte geprüft.
Zertifikate (Vertragszertifikat, V2G-PKI) stellt das EMS nicht aus – entsprechende Anfragen werden abgelehnt.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import itertools
import json
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .drivers.base import Driver

log = logging.getLogger(__name__)

CALL, RESULT, ERROR = 2, 3, 4
PROFILE_ID = 7301          # eigene ChargingProfile-ID des EMS
STATUS_MAP = {             # OCPP-Status -> EMS-Status (0 kein Auto, 1 verbunden, 2 lädt, 3 Fehler)
    "Available": 0, "Preparing": 1, "SuspendedEV": 1, "SuspendedEVSE": 1, "Finishing": 1,
    "Reserved": 0, "Charging": 2, "Unavailable": 3, "Faulted": 3,
    "Occupied": 1,                                          # OCPP 2.0.1 (genauer über chargingState)
}
CHARGING_STATE = {"Charging": "Charging", "EVConnected": "Preparing", "SuspendedEV": "SuspendedEV",
                  "SuspendedEVSE": "SuspendedEVSE", "Idle": "Available"}
VERSIONS = ("ocpp2.0.1", "ocpp1.6")      # bevorzugte Reihenfolge beim Aushandeln
# Die Schnittstelle ist ohne Anmeldung erreichbar (Wallboxen melden sich selbst): Gemeldetes nur begrenzt aufheben
MAX_UNKNOWN, MAX_MEASURANDS, MAX_TEXT = 30, 120, 120
PNC_VENDOR = "org.openchargealliance.iso15118pnc"
SAMPLED = ("Energy.Active.Import.Register,Power.Active.Import,Current.Import,Voltage,Current.Offered,SoC,"
           "Temperature,Power.Offered,Energy.Active.Export.Register,Frequency,Power.Factor")
SAMPLED_BASIC = "Energy.Active.Import.Register,Power.Active.Import,Current.Import,Voltage"

# Messgrößen (OCPP) -> Bezeichnung für die Anzeige
MEASURANDS = {
    "Energy.Active.Import.Register": "Zählerstand Bezug", "Energy.Active.Export.Register": "Zählerstand Rückspeisung",
    "Energy.Reactive.Import.Register": "Blindenergie Bezug", "Energy.Active.Import.Interval": "Energie im Intervall",
    "Power.Active.Import": "Leistung", "Power.Active.Export": "Leistung Rückspeisung", "Power.Offered": "Angebotene Leistung",
    "Power.Reactive.Import": "Blindleistung", "Power.Factor": "Leistungsfaktor", "Current.Import": "Strom",
    "Current.Offered": "Angebotener Strom", "Current.Export": "Strom Rückspeisung", "Voltage": "Spannung",
    "Frequency": "Frequenz", "Temperature": "Temperatur", "SoC": "Fahrzeug-SOC", "RPM": "Lüfterdrehzahl",
}
EV_NEEDS = {               # ISO 15118 Ladewünsche (NotifyEVChargingNeeds) -> (Schlüssel, Bezeichnung, Einheit)
    "energyAmount": ("ev_energy_request_wh", "Energiebedarf Fahrzeug", "Wh"),
    "evMinCurrent": ("ev_min_current", "Mindeststrom Fahrzeug", "A"),
    "evMaxCurrent": ("ev_max_current", "Höchststrom Fahrzeug", "A"),
    "evMaxVoltage": ("ev_max_voltage", "Höchstspannung Fahrzeug", "V"),
    "evMaxPower": ("ev_max_power", "Höchstleistung Fahrzeug", "W"),
    "evMinPower": ("ev_min_power", "Mindestleistung Fahrzeug", "W"),
    "evEnergyCapacity": ("ev_capacity_wh", "Akkukapazität Fahrzeug", "Wh"),
    "stateOfCharge": ("vehicle_soc", "Fahrzeug-SOC", "%"),
    "fullSoC": ("ev_full_soc", "SOC „voll“", "%"),
    "bulkSoC": ("ev_bulk_soc", "SOC Schnellladeende", "%"),
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ChargePoint:
    cp_id: str
    ws: object = None
    connected: bool = False
    boot: dict = field(default_factory=dict)
    status: str | None = None
    error_code: str | None = None
    transaction_id: int | str | None = None
    values: dict = field(default_factory=dict)
    version: str = "1.6"
    id_token: str | None = None           # Kennung des laufenden Ladevorgangs
    id_token_type: str | None = None
    stop_reason: str | None = None
    vendor_error: str | None = None
    measurands: dict = field(default_factory=dict)   # alle gemeldeten Messgrößen: Schlüssel -> {value, unit, label}
    ev: dict = field(default_factory=dict)            # ISO 15118: Ladewünsche des Fahrzeugs
    events: list = field(default_factory=list)        # letzte Ereignisse/Meldungen der Wallbox
    last_seen: float = 0.0
    pending: dict = field(default_factory=dict)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    async def call(self, action: str, payload: dict, timeout: float = 15.0) -> dict:
        if not self.connected or self.ws is None:
            raise ConnectionError(f"Ladepunkt {self.cp_id} ist nicht verbunden")
        uid = f"ems-{next(self._ids)}"
        fut = asyncio.get_running_loop().create_future()
        self.pending[uid] = fut
        try:
            await self.ws.send_text(json.dumps([CALL, uid, action, payload]))
            return await asyncio.wait_for(fut, timeout)
        finally:
            self.pending.pop(uid, None)


class OcppServer:
    """Verwaltet alle verbundenen Ladepunkte (eine Instanz je EMS)."""

    def __init__(self):
        self.points: dict[str, ChargePoint] = {}
        self.passwords: dict[str, str] = {}      # optional: Basic-Auth je Ladepunkt (Security Profile 1)
        self.known: set[str] = set()             # als Gerät eingerichtete Ladepunkte
        self._tx = itertools.count(int(time.time()) % 100000 + 1)
        # Prüfung von Kennungen: f(token, typ, cp_id) -> Accepted | Blocked | Expired | Invalid
        self.authorize = lambda token, typ, cp_id: "Accepted"
        self.require_card = lambda: False        # True: Laden nur nach Freigabe mit bekannter Karte (kein Fernstart)

    @staticmethod
    def negotiate(offered: list[str]) -> str | None:
        return next((v for v in VERSIONS if v in offered), None)

    def point(self, cp_id: str) -> ChargePoint:
        if cp_id not in self.points:
            self.points[cp_id] = ChargePoint(cp_id)
        return self.points[cp_id]

    def admit(self, cp_id: str) -> bool:
        """Verbindung annehmen? Unbekannte Ladepunkte nur in begrenzter Zahl, getrennte machen Platz."""
        if not 0 < len(cp_id) <= 64 or not cp_id.isprintable():
            return False
        if cp_id in self.known or cp_id in self.points:
            return True
        unknown = [p for p in self.points.values() if p.cp_id not in self.known]
        if len(unknown) >= MAX_UNKNOWN:
            for p in unknown:
                if not p.connected:
                    del self.points[p.cp_id]
        return sum(1 for k in self.points if k not in self.known) < MAX_UNKNOWN

    def check_auth(self, cp_id: str, header: str | None) -> bool:
        pw = self.passwords.get(cp_id)
        if not pw:
            return True
        if not header or not header.lower().startswith("basic "):
            return False
        try:
            user, _, given = base64.b64decode(header[6:]).decode().partition(":")
        except Exception:
            return False
        return user == cp_id and hmac.compare_digest(given.encode(), pw.encode())

    async def serve(self, ws, cp_id: str, version: str | None = None) -> None:
        """WebSocket-Sitzung eines Ladepunkts (ws: starlette.websockets.WebSocket)."""
        cp = self.point(cp_id)
        cp.ws, cp.connected, cp.last_seen = ws, True, time.time()
        cp.version = "2.0.1" if version == "ocpp2.0.1" else "1.6"
        log.info("OCPP %s: Ladepunkt %s verbunden", cp.version, cp_id)
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                cp.last_seen = time.time()
                await self._handle(cp, msg)
        except Exception as exc:
            log.info("OCPP: Ladepunkt %s getrennt (%s)", cp_id, type(exc).__name__)
        finally:
            if cp.ws is ws:
                cp.connected, cp.ws = False, None
                for fut in cp.pending.values():
                    if not fut.done():
                        fut.set_exception(ConnectionError("Verbindung getrennt"))

    async def _handle(self, cp: ChargePoint, msg: list) -> None:
        kind = msg[0]
        if kind in (RESULT, ERROR):
            fut = cp.pending.get(msg[1])
            if fut and not fut.done():
                if kind == RESULT:
                    fut.set_result(msg[2] if len(msg) > 2 else {})
                else:
                    fut.set_exception(RuntimeError(f"{msg[2]}: {msg[3] if len(msg) > 3 else ''}"))
            return
        if kind != CALL:
            return
        uid, action, payload = msg[1], msg[2], (msg[3] if len(msg) > 3 else {})
        try:
            result = await self._on_call(cp, action, payload or {})
        except NotImplementedError:
            await cp.ws.send_text(json.dumps([ERROR, uid, "NotImplemented", f"{action} nicht unterstützt", {}]))
            return
        await cp.ws.send_text(json.dumps([RESULT, uid, result]))
        if action == "BootNotification":
            asyncio.get_running_loop().create_task(self._after_boot(cp))

    def _event(self, cp: ChargePoint, level: str, text: str) -> None:
        cp.events.insert(0, {"ts": time.time(), "level": level, "text": text[:200]})
        del cp.events[30:]

    def _auth(self, cp: ChargePoint, token: str | None, typ: str | None) -> str:
        try:
            return self.authorize(token or "", typ, cp.cp_id)
        except Exception:                                        # noqa: BLE001
            log.exception("OCPP: Fehler bei der Kartenprüfung")
            return "Accepted"

    async def _on_call(self, cp: ChargePoint, action: str, p: dict) -> dict:
        if cp.version == "2.0.1":
            return await self._on_call_201(cp, action, p)
        if action == "BootNotification":
            cp.boot = p
            return {"status": "Accepted", "currentTime": _now(), "interval": 60}
        if action == "Heartbeat":
            return {"currentTime": _now()}
        if action == "StatusNotification":
            if int(p.get("connectorId", 1)) != 0:       # 0 = gesamte Ladestation
                cp.status = p.get("status")
                cp.error_code = p.get("errorCode")
                cp.vendor_error = " ".join(str(x) for x in (p.get("vendorErrorCode"), p.get("info")) if x) or None
                if cp.error_code not in (None, "NoError"):
                    self._event(cp, "error", f"Fehler {cp.error_code}" + (f" ({cp.vendor_error})" if cp.vendor_error else ""))
                if cp.status == "Available":
                    cp.transaction_id = None
                    cp.id_token = None
            return {}
        if action == "MeterValues":
            if p.get("transactionId") is not None:
                cp.transaction_id = int(p["transactionId"])
            for mv in p.get("meterValue") or []:
                self._meter(cp, mv.get("sampledValue") or [])
            return {}
        if action == "Authorize":
            return {"idTagInfo": {"status": self._auth(cp, p.get("idTag"), None)}}
        if action == "StartTransaction":
            status = self._auth(cp, p.get("idTag"), None)
            cp.transaction_id = next(self._tx)
            cp.id_token = (p.get("idTag") or None) if status == "Accepted" else None
            cp.stop_reason = None
            if p.get("meterStart") is not None:
                cp.values["session_start_wh"] = float(p["meterStart"])
            return {"transactionId": cp.transaction_id, "idTagInfo": {"status": status}}
        if action == "StopTransaction":
            cp.transaction_id = None
            cp.stop_reason = p.get("reason") or "Local"
            for mv in p.get("transactionData") or []:
                self._meter(cp, mv.get("sampledValue") or [])
            return {"idTagInfo": {"status": "Accepted"}}
        if action in ("FirmwareStatusNotification", "DiagnosticsStatusNotification",
                      "LogStatusNotification", "SignedFirmwareStatusNotification", "SecurityEventNotification"):
            if action == "SecurityEventNotification":
                self._event(cp, "info", f"Sicherheitsereignis: {p.get('type')}")
            return {}
        if action == "DataTransfer":
            if p.get("vendorId") == PNC_VENDOR:
                return self._pnc_16(cp, p.get("messageId"), p.get("data"))
            return {"status": "UnknownVendorId"}
        raise NotImplementedError(action)

    def _pnc_16(self, cp: ChargePoint, msg_id: str | None, data) -> dict:
        """ISO 15118 Plug & Charge über OCPP 1.6 (DataTransfer, Erweiterung der Open Charge Alliance)."""
        try:
            d = json.loads(data) if isinstance(data, str) and data else (data or {})
        except ValueError:
            d = {}
        if msg_id == "Authorize":
            tok = (d.get("idToken") or {}).get("idToken")
            status = self._auth(cp, tok, "eMAID")
            if status == "Accepted":
                cp.id_token, cp.id_token_type = tok, "eMAID"
            return {"status": "Accepted", "data": json.dumps({"idTokenInfo": {"status": status}})}
        if msg_id in ("Get15118EVCertificate", "GetCertificateStatus", "SignCertificate"):
            self._event(cp, "info", f"Plug & Charge: {msg_id} abgelehnt – das EMS stellt keine Zertifikate aus")
            return {"status": "Accepted", "data": json.dumps({"status": "Failed" if msg_id != "SignCertificate"
                                                              else "Rejected"})}
        return {"status": "UnknownMessageId"}

    # ------------------------------------------------------------------ OCPP 2.0.1
    async def _on_call_201(self, cp: ChargePoint, action: str, p: dict) -> dict:
        if action == "BootNotification":
            cs = p.get("chargingStation") or {}
            cp.boot = {"chargePointVendor": cs.get("vendorName"), "chargePointModel": cs.get("model"),
                       "chargePointSerialNumber": cs.get("serialNumber"), "firmwareVersion": cs.get("firmwareVersion"),
                       "reason": p.get("reason")}
            return {"status": "Accepted", "currentTime": _now(), "interval": 60}
        if action == "Heartbeat":
            return {"currentTime": _now()}
        if action == "StatusNotification":
            if int(p.get("evseId", 1) or 0) != 0:
                st = p.get("connectorStatus")
                # „Occupied“ allein sagt nicht, ob geladen wird – das liefert TransactionEvent (chargingState)
                if st != "Occupied" or cp.status in (None, "Available", "Unavailable", "Faulted", "Reserved"):
                    cp.status = {"Occupied": "Preparing"}.get(st, st)
                if st == "Available":
                    cp.transaction_id, cp.id_token = None, None
            return {}
        if action == "MeterValues":
            for mv in p.get("meterValue") or []:
                self._meter(cp, mv.get("sampledValue") or [])
            return {}
        if action == "Authorize":
            tok = p.get("idToken") or {}
            return {"idTokenInfo": {"status": self._auth(cp, tok.get("idToken"), tok.get("type"))}}
        if action == "TransactionEvent":
            return self._tx_event(cp, p)
        if action == "NotifyEVChargingNeeds":
            self._ev_needs(cp, p)
            return {"status": "Accepted"}
        if action == "NotifyEVChargingSchedule":
            cp.ev["schedule"] = p.get("chargingSchedule")
            return {"status": "Accepted"}
        if action == "NotifyEvent":
            for ev in p.get("eventData") or []:
                comp = (ev.get("component") or {}).get("name", "")
                var = (ev.get("variable") or {}).get("name", "")
                if ev.get("trigger") == "Alerting" or comp in ("FaultCode", "Problem") or var == "Problem":
                    self._event(cp, "warn", f"{comp}.{var} = {ev.get('actualValue')}")
            return {}
        if action == "Get15118EVCertificate":
            self._event(cp, "info", "Plug & Charge: Zertifikatsanfrage abgelehnt – das EMS stellt keine Zertifikate aus")
            return {"status": "Failed", "exiResponse": ""}
        if action == "GetCertificateStatus":
            return {"status": "Failed"}
        if action == "SignCertificate":
            return {"status": "Rejected"}
        if action == "DataTransfer":
            return {"status": "UnknownVendorId"}
        if action in ("NotifyReport", "SecurityEventNotification", "FirmwareStatusNotification", "LogStatusNotification",
                      "NotifyMonitoringReport", "NotifyChargingLimit", "ClearedChargingLimit", "ReportChargingProfiles",
                      "ReservationStatusUpdate", "NotifyDisplayMessages", "NotifyCustomerInformation",
                      "PublishFirmwareStatusNotification"):
            if action == "SecurityEventNotification":
                self._event(cp, "info", f"Sicherheitsereignis: {p.get('type')}")
            return {}
        raise NotImplementedError(action)

    def _tx_event(self, cp: ChargePoint, p: dict) -> dict:
        info = p.get("transactionInfo") or {}
        et = p.get("eventType")
        tok = p.get("idToken") or {}
        if info.get("transactionId"):
            cp.transaction_id = str(info["transactionId"])
        if info.get("chargingState"):
            cp.status = CHARGING_STATE.get(info["chargingState"], cp.status)
        for mv in p.get("meterValue") or []:
            self._meter(cp, mv.get("sampledValue") or [], start=(et == "Started"))
        reply: dict = {}
        if tok.get("idToken"):
            status = self._auth(cp, tok["idToken"], tok.get("type"))
            reply["idTokenInfo"] = {"status": status}
            if status == "Accepted":
                cp.id_token, cp.id_token_type = tok["idToken"], tok.get("type")
        if et == "Started":
            cp.stop_reason = None
        if et == "Ended":
            cp.transaction_id = None
            cp.stop_reason = info.get("stoppedReason") or "Local"
            cp.status = "Finishing" if cp.status == "Charging" else cp.status
        return reply

    @staticmethod
    def _ev_needs(cp: ChargePoint, p: dict) -> None:
        cn = p.get("chargingNeeds") or {}
        ev = {"requested": cn.get("requestedEnergyTransfer"), "departure": cn.get("departureTime"),
              "max_schedule_tuples": p.get("maxScheduleTuples"), "ts": time.time()}
        for part in ("acChargingParameters", "dcChargingParameters"):
            for k, v in (cn.get(part) or {}).items():
                if k in EV_NEEDS and isinstance(v, (int, float)):
                    ev[EV_NEEDS[k][0]] = float(v)
        cp.ev = ev
        if ev.get("vehicle_soc") is not None:
            cp.values["vehicle_soc"] = ev["vehicle_soc"]

    def _meter(self, cp: ChargePoint, samples: list[dict], start: bool = False) -> None:
        for s in samples:
            try:
                v = float(s.get("value"))
            except (TypeError, ValueError):
                continue
            meas = s.get("measurand") or "Energy.Active.Import.Register"
            unit_raw = s.get("unit") or (s.get("unitOfMeasure") or {}).get("unit") or ""
            mult = (s.get("unitOfMeasure") or {}).get("multiplier") or 0
            if not isinstance(mult, (int, float)) or not -12 <= mult <= 12:     # 10 ** Milliarden hielte das EMS an
                continue
            v *= 10.0 ** int(mult)
            if not math.isfinite(v):
                continue
            meas, unit_raw = str(meas)[:MAX_TEXT], str(unit_raw)[:20]
            unit = unit_raw.lower()
            phase = str(s.get("phase") or "")[:10]
            ctx = str(s.get("context") or "")[:40]
            if unit in ("kw", "kwh", "kvar", "kvarh"):
                v *= 1000
                unit_raw = unit_raw[1:]
            # alles aufheben (Anzeige „Daten der Wallbox“)
            key = (meas + ("." + phase if phase else "")).replace("-", "_")
            label = MEASURANDS.get(meas, meas) + (f" {phase}" if phase else "")
            if key not in cp.measurands and len(cp.measurands) >= MAX_MEASURANDS:
                continue
            cp.measurands[key] = {"value": v, "unit": unit_raw or ("%" if meas == "SoC" else ""), "label": label,
                                  "context": ctx, "ts": time.time()}
            if meas == "Energy.Active.Import.Register" and not phase:
                cp.values["energy_total_wh"] = v
                if start or ctx == "Transaction.Begin":
                    cp.values["session_start_wh"] = v
                if cp.values.get("session_start_wh") is not None:
                    cp.values["session_energy_wh"] = max(0.0, v - cp.values["session_start_wh"])
            elif meas == "Energy.Active.Export.Register" and not phase:
                cp.values["energy_export_wh"] = v
            elif meas == "Power.Active.Import" and not phase:
                cp.values["power"] = v
            elif meas == "Power.Active.Import" and phase[:2] in ("L1", "L2", "L3"):
                cp.values[f"power_l{phase[1]}"] = v
            elif meas == "Current.Import" and phase[:2] in ("L1", "L2", "L3"):
                cp.values[f"current_l{phase[1]}"] = v
            elif meas == "Current.Offered":
                cp.values["max_current"] = v
            elif meas == "Voltage" and phase[:2] in ("L1", "L2", "L3"):
                cp.values[f"voltage_l{phase[1]}"] = v
            elif meas == "Temperature":
                cp.values["temperature"] = v
            elif meas == "SoC":
                cp.values["vehicle_soc"] = v
            elif meas == "Frequency":
                cp.values["frequency"] = v
            elif meas == "Power.Factor" and not phase:
                cp.values["power_factor"] = v
            elif meas == "Power.Offered" and not phase:
                cp.values["power_offered"] = v

    async def _after_boot(self, cp: ChargePoint) -> None:
        """Messwerte im 10-s-Takt anfordern (möglichst alle, sonst die Grundwerte) und Status abfragen."""
        await asyncio.sleep(1)
        if cp.version == "2.0.1":
            await self._after_boot_201(cp)
            return
        try:
            await cp.call("ChangeConfiguration", {"key": "MeterValueSampleInterval", "value": "10"})
        except Exception as exc:
            log.debug("OCPP %s: Messintervall nicht gesetzt: %s", cp.cp_id, exc)
        for val in (SAMPLED, SAMPLED_BASIC):
            try:
                res = await cp.call("ChangeConfiguration", {"key": "MeterValuesSampledData", "value": val})
                if (res or {}).get("status") in ("Accepted", "RebootRequired"):
                    break
            except Exception as exc:
                log.debug("OCPP %s: Messgrößen nicht gesetzt: %s", cp.cp_id, exc)
        for msg in ("StatusNotification", "MeterValues"):
            try:
                await cp.call("TriggerMessage", {"requestedMessage": msg, "connectorId": 1})
            except Exception:
                pass

    async def _after_boot_201(self, cp: ChargePoint) -> None:
        for val in (SAMPLED, SAMPLED_BASIC):
            sets = [{"component": {"name": "SampledDataCtrlr"}, "variable": {"name": name}, "attributeValue": value}
                    for name, value in (("TxUpdatedInterval", "10"), ("TxUpdatedMeasurands", val),
                                        ("TxStartedMeasurands", "Energy.Active.Import.Register,SoC"))]
            sets.append({"component": {"name": "AlignedDataCtrlr"}, "variable": {"name": "Interval"},
                         "attributeValue": "60"})
            try:
                res = await cp.call("SetVariables", {"setVariableData": sets})
                ok = [r for r in (res or {}).get("setVariableResult") or []
                      if (r.get("variable") or {}).get("name") == "TxUpdatedMeasurands"]
                if not ok or ok[0].get("attributeStatus") == "Accepted":
                    break
            except Exception as exc:
                log.debug("OCPP %s: SetVariables nicht möglich: %s", cp.cp_id, exc)
                break
        for msg in ("StatusNotification", "MeterValues", "TransactionEvent"):
            try:
                await cp.call("TriggerMessage", {"requestedMessage": msg, "evse": {"id": 1, "connectorId": 1}})
            except Exception:
                pass


SERVER = OcppServer()


class OcppDriver(Driver):
    """Wallbox über OCPP 1.6J oder 2.0.1. host = Ladepunkt-ID (Charge Point ID)."""
    kind = "wallbox"
    verified = False

    def __init__(self, cp_id: str, options: dict | None = None, vendor: str = "OCPP", model: str = "OCPP-Wallbox"):
        super().__init__(options)
        self.cp_id = cp_id.strip()
        self.vendor, self.model = vendor, model
        self.capabilities = {"charge"}
        self.supports_phase_switch = bool(self.options.get("phase_switch", False))
        self.connector = int(self.options.get("connector", 1) or 1)
        SERVER.known.add(self.cp_id)
        if self.options.get("password"):
            SERVER.passwords[self.cp_id] = str(self.options["password"])

    @property
    def cp(self) -> ChargePoint:
        return SERVER.point(self.cp_id)

    @property
    def id_token(self) -> str | None:
        """Kennung (Ladekarte, Autocharge, eMAID), mit der der laufende Ladevorgang gestartet wurde."""
        tok = self.cp.id_token
        return None if not tok or tok.upper() == "EMS" else tok

    @property
    def stop_reason(self) -> str | None:
        return self.cp.stop_reason

    async def read(self) -> dict:
        cp = self.cp
        if not cp.connected:
            raise ConnectionError(f"Wallbox noch nicht verbunden – in der Wallbox als OCPP-Server "
                                  f"ws://<EMS-Adresse>:<Port>/ocpp/{self.cp_id} eintragen")
        b = cp.boot or {}
        if b:
            self.model = " ".join(x for x in (b.get("chargePointVendor"), b.get("chargePointModel")) if x)
        self.info = {k: str(v) for k, v in (
            ("OCPP-Version", cp.version), ("Hersteller", b.get("chargePointVendor")), ("Modell", b.get("chargePointModel")),
            ("Seriennummer", b.get("chargePointSerialNumber") or b.get("chargeBoxSerialNumber")),
            ("Firmware", b.get("firmwareVersion")), ("Zähler", " ".join(x for x in (b.get("meterType"),
                                                                                   b.get("meterSerialNumber")) if x)),
            ("Status", cp.status), ("Kennung", cp.id_token), ("Transaktion", cp.transaction_id),
            ("Letzter Stoppgrund", cp.stop_reason)) if v}
        v = dict(cp.values)
        out = {k: v.get(k) for k in ("power", "energy_total_wh", "session_energy_wh", "current_l1", "current_l2",
                                     "current_l3", "voltage_l1", "voltage_l2", "voltage_l3", "power_l1", "power_l2",
                                     "power_l3", "max_current", "temperature", "frequency", "power_factor",
                                     "energy_export_wh", "vehicle_soc")}
        out["status"] = STATUS_MAP.get(cp.status or "", 0)
        if out["power"] is None and out["status"] != 2:
            out["power"] = 0.0
        out["enabled"] = 1 if cp.status == "Charging" else 0
        # alle weiteren Messgrößen und die ISO-15118-Daten des Fahrzeugs als Rohwerte
        raw: dict = {}
        meta: dict = {}
        for key, m in cp.measurands.items():
            k = "ocpp_" + key.replace(".", "_").lower()
            raw[k], meta[k] = m["value"], {"label": m["label"], "unit": m["unit"]}
        for src, (k, label, unit) in EV_NEEDS.items():
            if cp.ev.get(k) is not None and k != "vehicle_soc":
                raw[k], meta[k] = cp.ev[k], {"label": label + " (ISO 15118)", "unit": unit}
        if cp.ev.get("departure"):
            self.info["Abfahrt (ISO 15118)"] = str(cp.ev["departure"])
        if cp.ev.get("requested"):
            self.info["Ladeart (ISO 15118)"] = str(cp.ev["requested"])
        self.point_meta = meta
        msgs = []
        if cp.error_code not in (None, "NoError"):
            msgs.append({"level": "error", "text": f"Wallbox meldet {cp.error_code}"
                         + (f" ({cp.vendor_error})" if cp.vendor_error else "")})
        msgs += [{"level": e["level"], "text": e["text"]} for e in cp.events[:5] if e["level"] != "error"
                 and time.time() - e["ts"] < 3600]
        self.messages = msgs
        self.last = {**out, **raw, "ocpp_status": cp.status}
        return out

    async def control(self, name: str, params: dict | None) -> None:
        if name != "charge":
            raise NotImplementedError(name)
        cp = self.cp
        v201 = cp.version == "2.0.1"
        if params is None:
            await cp.call("ClearChargingProfile", {"chargingProfileId": PROFILE_ID} if v201 else {"id": PROFILE_ID})
            return
        amps = float(params.get("amps") or 0) if params.get("enabled") else 0.0
        period: dict = {"startPeriod": 0, "limit": round(amps, 1)}
        if params.get("phases") in (1, 3) and self.supports_phase_switch:
            period["numberPhases" if v201 else "numberOfPhases"] = int(params["phases"])
        if v201:
            res = await cp.call("SetChargingProfile", {"evseId": self.connector, "chargingProfile": {
                "id": PROFILE_ID, "stackLevel": 0, "chargingProfilePurpose": "TxDefaultProfile",
                "chargingProfileKind": "Relative",
                "chargingSchedule": [{"id": 1, "chargingRateUnit": "A", "chargingSchedulePeriod": [period]}]}})
        else:
            res = await cp.call("SetChargingProfile", {"connectorId": self.connector, "csChargingProfiles": {
                "chargingProfileId": PROFILE_ID, "stackLevel": 0, "chargingProfilePurpose": "TxDefaultProfile",
                "chargingProfileKind": "Relative",
                "chargingSchedule": {"chargingRateUnit": "A", "chargingSchedulePeriod": [period]}}})
        if (res or {}).get("status") not in (None, "Accepted"):
            raise RuntimeError(f"Wallbox lehnt Ladeprofil ab: {res.get('status')}")
        # Ladung starten, wenn ein Auto steckt, aber noch keine Transaktion läuft
        if (amps > 0 and cp.transaction_id is None and cp.status in ("Preparing", "SuspendedEVSE")
                and self.options.get("remote_start", True) and not SERVER.require_card()):
            try:
                if v201:
                    await cp.call("RequestStartTransaction", {"evseId": self.connector, "remoteStartId": PROFILE_ID,
                                                              "idToken": {"idToken": "EMS", "type": "Central"}})
                else:
                    await cp.call("RemoteStartTransaction", {"connectorId": self.connector, "idTag": "EMS"})
            except Exception as exc:
                log.debug("OCPP %s: Fernstart fehlgeschlagen: %s", self.cp_id, exc)

    def control_refresh_s(self, name: str) -> float:
        return 300.0

    def control_min_write_s(self, name: str) -> float:
        return 10.0                                  # jedes Ladeprofil ist eine eigene Nachricht mit Antwort
