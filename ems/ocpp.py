"""OCPP 1.6J – das EMS als Zentrale (Central System) für Wallboxen.

Die Wallbox verbindet sich selbst per WebSocket mit dem EMS:
    ws://<EMS-Adresse>:<Port>/ocpp/<Ladepunkt-ID>
Das EMS nimmt Statusmeldungen und Messwerte an und steuert den Ladestrom über SetChargingProfile
(TxDefaultProfile, Einheit Ampere). Ladestrom 0 A pausiert die Ladung, ClearChargingProfile gibt frei.
"""
from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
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
    transaction_id: int | None = None
    values: dict = field(default_factory=dict)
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
        self._tx = itertools.count(int(time.time()) % 100000 + 1)

    def point(self, cp_id: str) -> ChargePoint:
        if cp_id not in self.points:
            self.points[cp_id] = ChargePoint(cp_id)
        return self.points[cp_id]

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
        return user == cp_id and given == pw

    async def serve(self, ws, cp_id: str) -> None:
        """WebSocket-Sitzung eines Ladepunkts (ws: starlette.websockets.WebSocket)."""
        cp = self.point(cp_id)
        cp.ws, cp.connected, cp.last_seen = ws, True, time.time()
        log.info("OCPP: Ladepunkt %s verbunden", cp_id)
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

    async def _on_call(self, cp: ChargePoint, action: str, p: dict) -> dict:
        if action == "BootNotification":
            cp.boot = p
            return {"status": "Accepted", "currentTime": _now(), "interval": 60}
        if action == "Heartbeat":
            return {"currentTime": _now()}
        if action == "StatusNotification":
            if int(p.get("connectorId", 1)) != 0:       # 0 = gesamte Ladestation
                cp.status = p.get("status")
                cp.error_code = p.get("errorCode")
                if cp.status == "Available":
                    cp.transaction_id = None
            return {}
        if action == "MeterValues":
            if p.get("transactionId") is not None:
                cp.transaction_id = int(p["transactionId"])
            for mv in p.get("meterValue") or []:
                self._meter(cp, mv.get("sampledValue") or [])
            return {}
        if action == "Authorize":
            return {"idTagInfo": {"status": "Accepted"}}
        if action == "StartTransaction":
            cp.transaction_id = next(self._tx)
            if p.get("meterStart") is not None:
                cp.values["session_start_wh"] = float(p["meterStart"])
            return {"transactionId": cp.transaction_id, "idTagInfo": {"status": "Accepted"}}
        if action == "StopTransaction":
            cp.transaction_id = None
            return {"idTagInfo": {"status": "Accepted"}}
        if action in ("FirmwareStatusNotification", "DiagnosticsStatusNotification"):
            return {}
        if action == "DataTransfer":
            return {"status": "UnknownVendorId"}
        raise NotImplementedError(action)

    @staticmethod
    def _meter(cp: ChargePoint, samples: list[dict]) -> None:
        for s in samples:
            try:
                v = float(s.get("value"))
            except (TypeError, ValueError):
                continue
            meas = s.get("measurand") or "Energy.Active.Import.Register"
            unit = (s.get("unit") or "").lower()
            phase = s.get("phase") or ""
            if unit in ("kw", "kwh"):
                v *= 1000
            if meas == "Energy.Active.Import.Register":
                cp.values["energy_total_wh"] = v
                if cp.values.get("session_start_wh") is not None:
                    cp.values["session_energy_wh"] = max(0.0, v - cp.values["session_start_wh"])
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

    async def _after_boot(self, cp: ChargePoint) -> None:
        """Messwerte im 10-s-Takt anfordern und aktuellen Status abfragen (soweit die Wallbox es kann)."""
        await asyncio.sleep(1)
        for key, val in (("MeterValueSampleInterval", "10"),
                         ("MeterValuesSampledData",
                          "Energy.Active.Import.Register,Power.Active.Import,Current.Import,Voltage")):
            try:
                await cp.call("ChangeConfiguration", {"key": key, "value": val})
            except Exception as exc:
                log.debug("OCPP %s: %s nicht gesetzt: %s", cp.cp_id, key, exc)
        for msg in ("StatusNotification", "MeterValues"):
            try:
                await cp.call("TriggerMessage", {"requestedMessage": msg, "connectorId": 1})
            except Exception:
                pass


SERVER = OcppServer()


class OcppDriver(Driver):
    """Wallbox über OCPP 1.6J. host = Ladepunkt-ID (Charge Point ID)."""
    kind = "wallbox"
    verified = False

    def __init__(self, cp_id: str, options: dict | None = None, vendor: str = "OCPP", model: str = "OCPP-Wallbox"):
        super().__init__(options)
        self.cp_id = cp_id.strip()
        self.vendor, self.model = vendor, model
        self.capabilities = {"charge"}
        self.supports_phase_switch = bool(self.options.get("phase_switch", False))
        self.connector = int(self.options.get("connector", 1) or 1)
        if self.options.get("password"):
            SERVER.passwords[self.cp_id] = str(self.options["password"])

    @property
    def cp(self) -> ChargePoint:
        return SERVER.point(self.cp_id)

    async def read(self) -> dict:
        cp = self.cp
        if not cp.connected:
            raise ConnectionError(f"Wallbox noch nicht verbunden – in der Wallbox als OCPP-Server "
                                  f"ws://<EMS-Adresse>:<Port>/ocpp/{self.cp_id} eintragen")
        if cp.boot:
            self.model = " ".join(x for x in (cp.boot.get("chargePointVendor"), cp.boot.get("chargePointModel")) if x)
        v = dict(cp.values)
        out = {k: v.get(k) for k in ("power", "energy_total_wh", "session_energy_wh", "current_l1", "current_l2",
                                     "current_l3", "voltage_l1", "voltage_l2", "voltage_l3", "max_current",
                                     "temperature")}
        out["status"] = STATUS_MAP.get(cp.status or "", 0)
        if out["power"] is None and out["status"] != 2:
            out["power"] = 0.0
        out["enabled"] = 1 if cp.status == "Charging" else 0
        self.last = {**out, "ocpp_status": cp.status}
        return out

    async def control(self, name: str, params: dict | None) -> None:
        if name != "charge":
            raise NotImplementedError(name)
        cp = self.cp
        if params is None:
            await cp.call("ClearChargingProfile", {"id": PROFILE_ID})
            return
        amps = float(params.get("amps") or 0) if params.get("enabled") else 0.0
        period: dict = {"startPeriod": 0, "limit": round(amps, 1)}
        if params.get("phases") in (1, 3) and self.supports_phase_switch:
            period["numberOfPhases"] = int(params["phases"])
        res = await cp.call("SetChargingProfile", {"connectorId": self.connector, "csChargingProfiles": {
            "chargingProfileId": PROFILE_ID, "stackLevel": 0, "chargingProfilePurpose": "TxDefaultProfile",
            "chargingProfileKind": "Relative",
            "chargingSchedule": {"chargingRateUnit": "A", "chargingSchedulePeriod": [period]}}})
        if (res or {}).get("status") not in (None, "Accepted"):
            raise RuntimeError(f"Wallbox lehnt Ladeprofil ab: {res.get('status')}")
        # Ladung starten, wenn ein Auto steckt, aber noch keine Transaktion läuft
        if (amps > 0 and cp.transaction_id is None and cp.status in ("Preparing", "SuspendedEVSE")
                and self.options.get("remote_start", True)):
            try:
                await cp.call("RemoteStartTransaction", {"connectorId": self.connector, "idTag": "EMS"})
            except Exception as exc:
                log.debug("OCPP %s: RemoteStart fehlgeschlagen: %s", self.cp_id, exc)

    def control_refresh_s(self, name: str) -> float:
        return 300.0
