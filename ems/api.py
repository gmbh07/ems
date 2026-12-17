"""REST-API, Web-Dashboard und Prometheus-Metriken."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from .control.controller import Controller
from .drivers.profile_driver import list_profiles

STATIC = Path(__file__).resolve().parent / "static"


class SetpointsIn(BaseModel):
    pv_limit_w: float | None = Field(None, ge=0, description="Gesamt-PV-Grenze in W")
    pv_limit_pct: float | None = Field(None, ge=0, le=100, description="PV-Grenze in % der Nennleistung")
    export_limit_w: float | None = Field(None, ge=0, description="Einspeisegrenze in W")
    battery_power_w: float | None = Field(None, description="+ laden / - entladen")
    grid_target_w: float | None = Field(None, description="Ziel-Netzleistung (Eigenverbrauch)")


class ModesIn(BaseModel):
    pv_mode: Literal["off", "fixed", "external", "export_limit"] | None = None
    pv_fixed_limit_w: float | None = Field(None, ge=0)
    battery_mode: Literal["off", "self_consumption", "fixed", "external"] | None = None
    battery_fixed_power_w: float | None = None
    grid_target_w: float | None = None
    max_export_w: float | None = Field(None, ge=0)
    max_import_w: float | None = Field(None, ge=0)


def create_app(ctrl: Controller, api_key: str | None = None, profile_dirs: list[str] | None = None) -> FastAPI:
    app = FastAPI(title="EMS", version="0.1.0", description="Energie-Management-System")

    def auth(x_api_key: str | None = Header(default=None)):
        if api_key and x_api_key != api_key:
            raise HTTPException(401, "ungültiger API-Key")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/status")
    def status():
        return ctrl.status()

    @app.get("/api/devices")
    def devices():
        return [d.to_dict() for d in ctrl.devices]

    @app.get("/api/devices/{dev_id}")
    def device(dev_id: str):
        for d in ctrl.devices:
            if d.id == dev_id:
                return {**d.to_dict(), "raw": d.driver.last}
        raise HTTPException(404, "Gerät nicht gefunden")

    @app.get("/api/profiles")
    def profiles():
        return list_profiles(profile_dirs)

    @app.get("/api/setpoints")
    def get_setpoints():
        return ctrl.external.to_dict(ctrl.cfg.external.timeout_s)

    @app.post("/api/setpoints", dependencies=[Depends(auth)])
    def set_setpoints(sp: SetpointsIn):
        """Externe Vorgaben setzen. Nur übergebene Felder werden geändert. Sie verfallen nach external.timeout_s
        und müssen deshalb regelmäßig erneut gesendet werden."""
        for k, v in sp.model_dump(exclude_unset=True).items():
            ctrl.external.set(k, v, "rest")
        return ctrl.external.to_dict(ctrl.cfg.external.timeout_s)

    @app.delete("/api/setpoints", dependencies=[Depends(auth)])
    def clear_setpoints():
        ctrl.external.clear()
        return {}

    @app.put("/api/modes", dependencies=[Depends(auth)])
    def set_modes(m: ModesIn):
        """Betriebsarten zur Laufzeit ändern (nicht persistent – dauerhaft in config.yaml eintragen)."""
        ctrl.update_modes(**m.model_dump(exclude_unset=True))
        return ctrl.status()["modes"]

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics():
        lines = []

        def g(name, value, labels=""):
            if value is not None:
                lines.append(f"ems_{name}{{{labels}}} {float(value)}")

        for k in ("grid_power", "pv_power", "battery_power", "battery_soc", "load_power", "inverter_ac_power"):
            g(f"site_{k}", ctrl.site.get(k))
        g("target_pv_limit_total_w", ctrl.targets.get("pv_limit_total_w"))
        g("target_battery_total_w", ctrl.targets.get("battery_total_w"))
        for d in ctrl.devices:
            lab = f'device="{d.id}"'
            g("device_online", 1 if d.state.online else 0, lab)
            for k, v in d.state.values.items():
                g(f"device_{k}", v, lab)
            g("device_pv_limit_w", d.pv_sp.value, lab)
            g("device_battery_setpoint_w", d.batt_sp.value, lab)
        return "\n".join(lines) + "\n"

    return app
