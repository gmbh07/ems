"""REST-API, Weboberfläche und Prometheus-Metriken.

Anmeldung:
  * Weboberfläche: Sitzungs-Cookie (Rollen: admin = alles, viewer = nur lesen)
  * Externe Systeme: Header X-API-Key (lesen + Vorgaben/Betriebsarten setzen)
Schreibende Anfragen mit Cookie brauchen zusätzlich den Header X-Requested-With (CSRF-Schutz).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import secrets

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import Field, ValidationError
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.requests import cookie_parser

from . import __version__, permissions
from .app import EmsApp
from .auth import RESET_MINUTES
from .compress import CompressText, PackedStatic
from .config import SETTINGS_SECTIONS, BaseModel
from .drivers import catalog
from .drivers.base import CANONICAL
from .drivers.loxone import number
from .notify import SITE_METRICS
from .ocpp import SERVER as OCPP
from .recorder import energy_report, history
from .websec import (CA_PATH, BodyLimit, HttpsOnly, LoginGuard, SecurityHeaders, docs_page, foreign_origin, local_name,
                     peer, plain)

STATIC = Path(__file__).resolve().parent / "static"
COOKIE = "ems_session"
COOKIE_TLS = "__Host-ems_session"             # über HTTPS: eigener Name, geht nie unverschlüsselt über die Leitung


log = logging.getLogger(__name__)


class AssignIn(BaseModel):
    changes: list[dict]


class DeviceFunctionIn(BaseModel):
    function: Literal["flow", "monitor"]
    flow_pv: bool | None = None
    flow_battery: bool | None = None


class FormFill(BaseModel):
    values: dict[str, str | int | float] = Field(default_factory=dict)
    archive: bool = False


class DocMeta(BaseModel):
    title: str | None = Field(None, max_length=200)
    issued: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    doc_type: str | None = None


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


PASSWORD = Field(max_length=1000)


class LoginIn(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field("", max_length=1000)          # leer: Benutzer ohne Passwort


class UserIn(BaseModel):
    username: str
    password: str | None = Field(None, max_length=1000)
    no_password: bool = False                           # ohne Passwort anmelden, nur lesen
    role: str = "viewer"                                # Berechtigungsmodell: admin, viewer oder m<Nummer>
    email: str | None = None


class UserUpdate(BaseModel):
    password: str | None = Field(None, max_length=1000)
    no_password: bool = False
    role: str | None = None
    email: str | None = None


class PermModelIn(BaseModel):
    name: str = Field(max_length=200)
    perms: dict[str, str]


class ForgotIn(BaseModel):
    username: str = Field(max_length=200)


class ResetIn(BaseModel):
    username: str = Field(max_length=200)
    code: str = Field(max_length=100)
    new_password: str = PASSWORD


class AccountIn(BaseModel):
    password: str = PASSWORD                            # bisheriges Passwort zur Bestätigung
    email: str | None = None


class NoticeIn(BaseModel):
    key: str = Field(min_length=1, max_length=300)
    title: str = Field(min_length=1, max_length=300)
    text: str = Field("", max_length=4000)
    sig: str = Field("", max_length=4000)          # ändert sich der Inhalt, erscheint die Meldung wieder
    value: float | None = None                     # Zahlenwert, erst bei deutlicher Änderung erscheint sie wieder


class ApiKeyIn(BaseModel):
    name: str = Field(max_length=200)


class DesignIn(BaseModel):
    design: Literal["neu", "klassisch"] | None = None
    picture: Literal["haus", "strom", "schiene"] | None = None          # Bild in der neuen Übersicht


class MenuOrderIn(BaseModel):
    order: list[Annotated[str, Field(pattern=r"^[a-z0-9-]{1,40}$")]] = Field(max_length=200)


class PasswordIn(BaseModel):
    old_password: str
    new_password: str


class DeviceIn(BaseModel):
    config: dict
    replace_id: str | None = None
    device_id: str | None = None        # Kompatibilitätsprüfung: vorhandenes Gerät


class LoxoneTemplateIn(BaseModel):
    kind: Literal["vi", "viu", "vo"]
    base: str
    key: str = ""


class ModeIn(BaseModel):
    mode: str                          # Betriebsart; "logic" = wieder von der Logik steuern lassen
    take_over: bool = False            # steuert gerade die Logik das Gerät: deren Ausgangsbaustein ausschalten


class DiscoveryIn(BaseModel):
    target: str | None = None          # leer: alle angehakten Netze
    ports: list[int] = Field(default_factory=list)


class NetworksIn(BaseModel):
    networks: list[dict]


class AlertIn(BaseModel):
    name: str = ""
    device_id: str | None = None
    metric: str
    op: Literal[">", "<"] = ">"
    threshold: float
    hysteresis: float = 0.0
    delay_s: float = 0.0
    enabled: bool = True


def _err(exc: Exception) -> HTTPException:
    if isinstance(exc, ValidationError):
        e = exc.errors()[0]
        loc = ".".join(str(x) for x in e.get("loc", ()))
        msg = e["msg"].removeprefix("Value error, ")         # eigene Meldungen ohne den Vorsatz von pydantic
        return HTTPException(422, f"{loc}: {msg}" if loc else msg)
    return HTTPException(400, str(exc))


def create_app(ems: EmsApp) -> FastAPI:
    app = FastAPI(title="EMS", version=__version__, description="Energie-Management-System",
                  docs_url=None, redoc_url=None, openapi_url=None)       # eigene Seite /api/docs, nur nach Anmeldung
    db, auth = ems.db, ems.auth
    guard, pw_checks, trusted = LoginGuard(), asyncio.Semaphore(3), ems.boot.api.trusted_hosts
    mails: set[asyncio.Task] = set()

    @app.exception_handler(sqlite3.Error)
    async def db_error(request: Request, exc: sqlite3.Error):
        log.error("%s %s: Datenbank: %s", request.method, request.url.path, exc)
        text = "Der Speicherplatz ist voll – nicht gespeichert." if "full" in str(exc) else f"Datenbankfehler: {exc}"
        return JSONResponse({"detail": text + " Die Regelung läuft mit den bisherigen Einstellungen weiter."}, 507)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request: Request, exc: RequestValidationError):
        """Ohne die Eingabe selbst: Sie kann ein Passwort enthalten, und NaN lässt sich nicht als JSON zurückschicken."""
        return JSONResponse({"detail": [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]}, 422)

    # ------------------------------------------------------------------ Berechtigungen
    def key_principal(key: str) -> dict | None:
        k = auth.key_for(key)
        if k:
            return {"username": k["name"], "role": "api", "via": "key"}
        fixed = ems.boot.api.api_key                         # fester Schlüssel aus der config.yaml
        if fixed and secrets.compare_digest(key.encode(), fixed.encode()):
            return {"username": "config.yaml", "role": "api", "via": "key"}
        return None

    def session_token(scope) -> str | None:
        """Sitzung des Browsers. Über HTTPS zählt nur das sichere Cookie; ist HTTPS Pflicht, gilt über HTTP keines."""
        if ems.https.only and plain(scope):
            return None
        return cookie_parser(Headers(scope=scope).get("cookie", "")).get(COOKIE_TLS if scope["scheme"] == "https" else COOKIE)

    def known(scope) -> bool:
        key = Headers(scope=scope).get("x-api-key")
        return bool(key_principal(key) if key else auth.user_for_token(session_token(scope)))

    def principal(request: Request) -> dict | None:
        key = request.headers.get("x-api-key")
        if key:
            p = key_principal(key)
            if p:
                return p
            raise HTTPException(401, "Ungültiger API-Key")
        user = auth.user_for_token(session_token(request.scope))
        if user:
            user = {**user, "via": "cookie"}
            if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-requested-with") != "ems":
                raise HTTPException(403, "CSRF-Schutz: Header X-Requested-With fehlt")
        return user

    def signed_in(request: Request) -> dict:
        p = principal(request)
        if not p:
            raise HTTPException(401, "Bitte anmelden")
        return p

    def _check(request: Request, p: dict) -> dict:
        """Recht des Benutzers auf einem der Menüpunkte dieser Schnittstelle (permissions.py)."""
        if not permissions.allowed(p, request.method, request.scope["route"].path):
            write = request.method not in ("GET", "HEAD")
            raise HTTPException(403, "Keine Berechtigung: Ihr Benutzer darf hier nur lesen." if write and p.get("perms")
                                else "Keine Berechtigung für diesen Bereich")
        return p

    # Benutzer: überall entscheidet das Berechtigungsmodell. Die drei Stufen unterscheiden nur, was API-Keys dürfen.
    def viewer(request: Request) -> dict:
        """Lesen, auch mit API-Key."""
        p = signed_in(request)
        return p if p["role"] == "api" else _check(request, p)

    def admin(request: Request) -> dict:
        """Nur angemeldete Benutzer, kein API-Key."""
        p = signed_in(request)
        if p["role"] == "api":
            raise HTTPException(403, "Mit API-Key nicht möglich")
        return _check(request, p)

    def operator(request: Request) -> dict:
        """Auch externe Systeme mit API-Key (Vorgaben, Betriebsarten)."""
        return viewer(request)

    def loxone_key(request: Request) -> dict:
        """Nur API-Key, im Header X-API-Key oder als Passwort (Basic): Loxone kann in Vorlagen nur die Adresse mitgeben.
        Browser-Anmeldungen gelten hier bewusst nicht, weil die Befehle per GET kommen."""
        key = request.headers.get("x-api-key") or ""
        scheme, _, data = (request.headers.get("authorization") or "").partition(" ")
        if not key and scheme.lower() == "basic":
            try:
                key = base64.b64decode(data).decode("utf-8").partition(":")[2]
            except ValueError:
                key = ""
        p = key_principal(key) if key else None
        if not p:
            raise HTTPException(401, "API-Key fehlt oder ist ungültig", headers={"WWW-Authenticate": 'Basic realm="EMS"'})
        return p

    def set_cookie(resp: Response, token: str, request: Request) -> None:
        tls = request.url.scheme == "https"
        resp.set_cookie(COOKIE_TLS if tls else COOKIE, token, max_age=30 * 86400, httponly=True, samesite="lax", secure=tls)

    # ------------------------------------------------------------------ Oberfläche
    def _asset_version() -> str:
        """Kennung der aktuellen Oberflächendateien: ändert sich mit jedem Update (Cache-Busting im Browser)."""
        h = hashlib.sha1()
        for f in ("app.mjs", "app.css"):
            try:
                st_ = (STATIC / f).stat()
                h.update(f"{f}:{st_.st_mtime_ns}:{st_.st_size}".encode())
            except OSError:
                pass
        return h.hexdigest()[:10]

    @app.get("/", include_in_schema=False)
    def index():
        # Versionskennung an app.mjs/app.css: nach einem Update lädt jeder Browser (auch Safari auf dem iPhone,
        # der Dateien ohne Cache-Vorgabe lange zwischenspeichert) sofort die neue Oberfläche
        v = _asset_version()
        page = (STATIC / "index.html").read_text(encoding="utf-8")
        page = page.replace("/static/app.mjs", f"/static/app.mjs?v={v}").replace("/static/app.css", f"/static/app.css?v={v}")
        page = page.replace('app-title" content="EMS"', f'app-title" content="{html.escape(_app_name(), quote=True)}"')
        return Response(page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    def _app_name() -> str:
        """Name unter dem Symbol am Home-Bildschirm (dort ist nur wenig Platz)."""
        name = (ems.cfg.site.name or "").strip()
        return name if 0 < len(name) <= 14 else "EMS"

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        """Angaben für „Zum Home-Bildschirm“ (iPhone, iPad, Android)."""
        icons = [{"src": f"/static/icons/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": p}
                 for n in (192, 512) for p in ("any", "maskable")]
        return Response(json.dumps({"id": "/", "name": ems.cfg.site.name or "EMS", "short_name": _app_name(), "lang": "de",
                                    "start_url": "/", "scope": "/", "display": "standalone",
                                    "background_color": "#0b0b0b", "theme_color": "#0b0b0b", "icons": icons}),
                        media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})

    app.add_middleware(CompressText)
    app.add_middleware(BodyLimit, known=known)
    app.add_middleware(HttpsOnly, https=ems.https)
    app.add_middleware(SecurityHeaders)
    app.mount("/static", PackedStatic(directory=STATIC), name="static")

    # ------------------------------------------------------------------ Anmeldung
    @app.get("/api/auth/state")
    def auth_state(request: Request):
        try:
            user = principal(request)
        except HTTPException:
            user = None
        return {"setup_required": db.count_users() == 0, "user": user, "site_name": ems.cfg.site.name, "ui": _asset_version(),
                "demo": ems.cfg.system.demo, "version": __version__ if user else None,
                # vor der Anmeldung: „Passwort vergessen“ per E-Mail möglich?
                "reset_mail": ems.notifier.can_mail,
                "https": {"port": ems.https.port, "only": ems.https.only, "http_port": ems.boot.api.port} if ems.https.port else None,
                "colors": ems.cfg.system.colors if user else {},
                "menu_order": json.loads(db.get_meta(f"menu_order:{user['id']}") or "[]")
                if user and user.get("via") == "cookie" else [],
                "design": (db.get_meta(f"ui_design:{user['id']}") if user and user.get("via") == "cookie" else None) or "neu",
                "picture": (db.get_meta(f"ui_picture:{user['id']}") if user and user.get("via") == "cookie" else None) or "haus"}

    def _wait(key: str) -> None:
        """Bremse gegen Durchprobieren (websec.LoginGuard)."""
        left = guard.attempt(key)
        if left > 0:
            s = int(left) + 1
            raise HTTPException(429, f"Zu viele Fehlversuche. Bitte in {s} Sekunden erneut versuchen." if s < 120 else
                                f"Zu viele Fehlversuche. Bitte in {s // 60} Minuten erneut versuchen.", {"Retry-After": str(s)})

    def _failed(key: str, what: str) -> None:
        n = guard.report(key)
        if n:
            ems.alerts.event("warning", f"Wiederholt falsche {what}", f"{n} Fehlversuche von {key.partition(':')[2]}. "
                             "Weitere Versuche werden gebremst.")

    def _only_local(request: Request, what: str) -> None:
        """Schutz vor fremden Webseiten, die ihren Namen auf das EMS zeigen lassen (DNS-Rebinding)."""
        if not local_name(request.headers.get("host"), trusted):
            raise HTTPException(403, f"{what} ist nur über die IP-Adresse oder einen Namen im Heimnetz möglich. Einen eigenen "
                                     "Namen in der config.yaml unter api: trusted_hosts eintragen.")

    @app.post("/api/auth/setup")
    def auth_setup(body: UserIn, request: Request, response: Response):
        if db.count_users() > 0:
            raise HTTPException(409, "Es gibt bereits einen Administrator")
        _only_local(request, "Die Ersteinrichtung")
        try:
            auth.create_user(body.username, body.password or "", "admin")
        except ValueError as exc:
            raise _err(exc)
        set_cookie(response, auth.login(body.username, body.password), request)
        return {"ok": True}

    @app.post("/api/auth/login")
    async def login(body: LoginIn, request: Request, response: Response):
        if not body.password:
            _only_local(request, "Die Anmeldung ohne Passwort")
        key = f"login:{peer(request)}"
        _wait(key)
        async with pw_checks:                        # Prüfen kostet Rechenzeit: höchstens drei gleichzeitig
            token = await asyncio.to_thread(auth.login, body.username, body.password)
        if not token:
            _failed(key, "Anmeldung")
            await asyncio.sleep(1)
            raise HTTPException(401, "Benutzername oder Passwort falsch")
        guard.ok(key)
        set_cookie(response, token, request)
        return {"ok": True}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        tok = session_token(request.scope)
        if tok:
            auth.logout(tok)
        tls = request.url.scheme == "https"
        response.delete_cookie(COOKIE_TLS if tls else COOKIE, secure=tls, httponly=True, samesite="lax")
        return {"ok": True}

    @app.post("/api/auth/forgot")
    async def forgot(body: ForgotIn, request: Request):
        """Code zum Zurücksetzen per E-Mail. Die Antwort verrät nicht, ob es den Benutzer gibt."""
        _wait(f"forgot:{peer(request)}")
        if not ems.notifier.can_mail:
            raise HTTPException(400, "Es ist kein Mailserver eingerichtet. Bitte den Wiederherstellungscode verwenden "
                                     "oder einen Administrator fragen.")
        out = await db.run(auth.start_reset, body.username)
        if out:
            to, name, code = out
            text = (f"Für den Benutzer „{name}“ wurde ein neues Passwort angefordert.\n\nCode: {code}\n\n"
                    f"Der Code gilt {RESET_MINUTES} Minuten. Haben Sie nichts angefordert, ist nichts zu tun: "
                    "Das bisherige Passwort bleibt gültig.")

            async def send():                        # im Hintergrund: die Dauer der Antwort verrät sonst den Benutzer
                try:
                    await asyncio.to_thread(ems.notifier._email, f"{ems.cfg.site.name}: Code für neues Passwort", text, to)
                except Exception as exc:
                    log.warning("Code zum Zurücksetzen nicht gesendet: %s", exc)
                    ems.alerts.event("error", "Passwort zurücksetzen: E-Mail nicht gesendet", str(exc), notify=False)
            t = asyncio.create_task(send())
            mails.add(t)
            t.add_done_callback(mails.discard)
        return {"ok": True}

    @app.post("/api/auth/reset")
    async def reset_password(body: ResetIn, request: Request):
        """Neues Passwort mit Code aus der E-Mail oder mit Wiederherstellungscode."""
        key = f"login:{peer(request)}"
        _wait(key)
        try:
            name = await db.run(auth.finish_reset, body.username, body.code, body.new_password)
        except ValueError as exc:
            raise _err(exc)
        if not name:
            _failed(key, "Codes")
            await asyncio.sleep(1)
            raise HTTPException(400, "Benutzername oder Code ist falsch, oder der Code ist abgelaufen")
        guard.ok(key)
        ems.alerts.event("warning", f"Passwort von „{name}“ zurückgesetzt", "Mit Code auf der Anmeldeseite")
        return {"ok": True}

    def _own_account(user: dict, password: str) -> None:
        if user.get("via") != "cookie" or user.get("guest"):
            raise HTTPException(400, "Nur für Benutzer mit Passwort")
        _check_own(user, password, "Das Passwort ist falsch")

    def _check_own(user: dict, password: str, text: str) -> None:
        """Eigenes Passwort bestätigen. Auch hier gebremst: sonst ließe es sich mit einer fremden Sitzung erraten."""
        key = f"konto:{user['username']}"
        _wait(key)
        if not auth.check_password(user["id"], password):
            raise HTTPException(400, text)
        guard.ok(key)

    @app.put("/api/auth/account")
    def account(body: AccountIn, user=Depends(viewer)):
        """Eigene E-Mail-Adresse für „Passwort vergessen“."""
        _own_account(user, body.password)
        try:
            auth.update_user(user["id"], email=body.email or "")
        except ValueError as exc:
            raise _err(exc)
        return {"ok": True}

    @app.post("/api/auth/recovery")
    def recovery_code(body: AccountIn, user=Depends(viewer)):
        """Neuer Wiederherstellungscode; der alte gilt damit nicht mehr."""
        _own_account(user, body.password)
        return {"code": auth.new_recovery_code(user["id"])}

    @app.put("/api/auth/password")
    def change_password(body: PasswordIn, user=Depends(viewer)):
        if user.get("via") != "cookie":
            raise HTTPException(400, "Nur für angemeldete Benutzer")
        if user.get("guest"):
            raise HTTPException(400, "Dieser Benutzer hat kein Passwort")
        _check_own(user, body.old_password, "Bisheriges Passwort ist falsch")
        try:
            auth.update_user(user["id"], password=body.new_password)
        except ValueError as exc:
            raise _err(exc)
        return {"ok": True, "relogin": True}

    @app.put("/api/auth/menu-order")
    def menu_order(body: MenuOrderIn, user=Depends(viewer)):
        """Reihenfolge der Menüpunkte des angemeldeten Benutzers; leere Liste = Standard."""
        if user.get("via") != "cookie":
            raise HTTPException(400, "Nur für angemeldete Benutzer")
        db.set_meta(f"menu_order:{user['id']}", json.dumps(list(dict.fromkeys(body.order))))
        return {"ok": True}

    @app.put("/api/auth/design")
    def ui_design(body: DesignIn, user=Depends(viewer)):
        """Ansicht des angemeldeten Benutzers: neu oder klassisch, dazu das Bild der neuen Übersicht."""
        if user.get("via") != "cookie":
            raise HTTPException(400, "Nur für angemeldete Benutzer")
        for key, value in (("ui_design", body.design), ("ui_picture", body.picture)):
            if value:
                db.set_meta(f"{key}:{user['id']}", value)
        return {"ok": True}

    # ------------------------------------------------------------------ Benutzer
    @app.get("/api/users", dependencies=[Depends(admin)])
    def users():
        return auth.list_users()

    @app.post("/api/users", dependencies=[Depends(admin)])
    def add_user(body: UserIn):
        try:
            return {"id": auth.create_user(body.username, None if body.no_password else body.password or "", body.role,
                                           body.email)}
        except ValueError as exc:
            raise _err(exc)

    @app.put("/api/users/{uid}", dependencies=[Depends(admin)])
    def update_user(uid: int, body: UserUpdate):
        try:
            auth.update_user(uid, password=body.password or None, role=body.role, no_password=body.no_password,
                             email=body.email)
        except ValueError as exc:
            raise _err(exc)
        return {"ok": True}

    @app.delete("/api/users/{uid}", dependencies=[Depends(admin)])
    def delete_user(uid: int):
        try:
            auth.delete_user(uid)
        except ValueError as exc:
            raise _err(exc)
        db.execute("DELETE FROM meta WHERE key IN (?,?,?)", (f"menu_order:{uid}", f"ui_design:{uid}", f"ui_picture:{uid}"))
        return {"ok": True}

    # ------------------------------------------------------------------ Berechtigungsmodelle
    @app.get("/api/perm-models", dependencies=[Depends(admin)])
    def perm_models():
        return {"models": auth.models(),
                "pages": [{"id": i, "name": n, "parent": p, "max": "read" if i in permissions.VIEW_ONLY
                           else permissions.MAX_LEVEL.get(i, "write")} for i, n, p in permissions.PAGES]}

    @app.post("/api/perm-models", dependencies=[Depends(admin)])
    def perm_model_add(body: PermModelIn):
        try:
            return {"id": auth.save_model(body.name, body.perms)}
        except ValueError as exc:
            raise _err(exc)

    @app.put("/api/perm-models/{mid}", dependencies=[Depends(admin)])
    def perm_model_put(mid: str, body: PermModelIn):
        try:
            return {"id": auth.save_model(body.name, body.perms, mid)}
        except KeyError:
            raise HTTPException(404, "Berechtigungsmodell nicht gefunden")
        except ValueError as exc:
            raise _err(exc)

    @app.delete("/api/perm-models/{mid}", dependencies=[Depends(admin)])
    def perm_model_delete(mid: str):
        try:
            auth.delete_model(mid)
        except KeyError:
            raise HTTPException(404, "Berechtigungsmodell nicht gefunden")
        except ValueError as exc:
            raise _err(exc)
        return {"ok": True}

    # ------------------------------------------------------------------ Beschreibung der Schnittstelle
    @app.get("/api/docs", dependencies=[Depends(viewer)], include_in_schema=False)
    def api_docs():
        return HTMLResponse(docs_page(app.openapi()))

    @app.get("/api/openapi.json", dependencies=[Depends(viewer)], include_in_schema=False)
    def api_schema():
        return app.openapi()

    # ------------------------------------------------------------------ Status
    @app.get("/api/status", dependencies=[Depends(viewer)])
    def status():
        st = ems.ctrl.status()
        st["site_name"] = ems.cfg.site.name
        st["demo"] = ems.cfg.system.demo
        st["alerts_active"] = [r for r in ems.alerts.rules if r["active"]]
        names = {b["id"]: b["name"] for b in ems.logic.blocks}
        st["logic"] = {"enabled": ems.logic.enabled, "blocks": len(ems.logic.blocks),
                       "controlled": {dev: names.get(bid, bid) for dev, bid in ems.logic.controlled.items()}}
        limits = (st.get("flex") or {}).get("limits") or {}
        if limits:
            # Lastmanagement: Minimum/Maximum des heutigen Tages (Strom höchste Phase, Leistung)
            try:
                tz = ZoneInfo(ems.cfg.site.timezone)
            except Exception:
                tz = None
            day = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            by_id = {d.id: d for d in ems.devices}
            for mid, lim in limits.items():
                d = by_id.get(mid)
                if d is not None:
                    p = f"dev:{d.series_id}:"
                    lim["today"] = {"current": ems.recorder.day_extremes(p + "m:current_max", day),
                                    "power": ems.recorder.day_extremes(p + "power", day),
                                    "keys": {"current": p + "m:current_max", "power": p + "power"}}
        return st

    # ------------------------------------------------------------------ Geräte
    @app.get("/api/catalog", dependencies=[Depends(viewer)])
    def get_catalog():
        return catalog(ems.profile_dirs)

    @app.get("/api/devices")
    def devices(include_deleted: bool = False, user: dict = Depends(viewer)):
        return [permissions.device_for(user, d) for d in ems.devices_view(include_deleted)]

    @app.get("/api/devices/{dev_id}")
    def device(dev_id: str, user: dict = Depends(viewer)):
        for d in ems.devices_view(True):
            if d["id"] == dev_id:
                rt = ems._runtime(dev_id)
                if rt:
                    d["raw"] = {k: v for k, v in rt.driver.last.items() if isinstance(v, (int, float, str))}
                return permissions.device_for(user, d)
        raise HTTPException(404, "Gerät nicht gefunden")

    @app.get("/api/devices/{dev_id}/backup", dependencies=[Depends(viewer)])
    async def device_backup(dev_id: str, capacity_wh: float | None = Query(None, gt=0), max_soc: float | None = Query(None, gt=0, le=100),
                            soc: float | None = Query(None, ge=0, le=100)):
        """Empfehlung für die Notstromreserve (SoC)."""
        try:
            return await ems.backup_advice(dev_id, capacity_wh, max_soc, soc)
        except KeyError:
            raise HTTPException(404, "Gerät nicht gefunden")

    @app.post("/api/devices", dependencies=[Depends(admin)])
    async def add_device(body: DeviceIn):
        try:
            return {"id": await ems.add_device(body.config, body.replace_id)}
        except (ValueError, ValidationError, FileNotFoundError) as exc:
            raise _err(exc)

    @app.put("/api/devices/{dev_id}")
    async def update_device(dev_id: str, body: DeviceIn, user: dict = Depends(admin)):
        config = body.config
        if not permissions.can(user, "devices", "write"):    # Regelung → Wallboxen: nur Laden und Freigabe
            cur = db.get_device(dev_id)
            if not cur or cur.get("deleted_at") or not any(d.id == dev_id and d.kind == "wallbox" for d in ems.devices):
                raise HTTPException(403, "Keine Berechtigung: nur Wallboxen lassen sich hier ändern")
            config = {**cur["config"], **{k: config[k] for k in ("loadpoint", "control") if k in config}}
        try:
            await ems.update_device(dev_id, config)
        except KeyError:
            raise HTTPException(404, "Gerät nicht gefunden")
        except (ValueError, ValidationError, FileNotFoundError) as exc:
            raise _err(exc)
        return {"ok": True}

    @app.delete("/api/devices/{dev_id}", dependencies=[Depends(admin)])
    async def delete_device(dev_id: str):
        try:
            await ems.delete_device(dev_id)
        except KeyError:
            raise HTTPException(404, "Gerät nicht gefunden")
        return {"ok": True}

    @app.put("/api/devices/{dev_id}/control", dependencies=[Depends(admin)])
    async def device_control(dev_id: str, body: dict):
        try:
            await ems.set_device_control(dev_id, bool(body.get("active")))
        except KeyError:
            raise HTTPException(404, "Gerät nicht gefunden")
        except (ValueError, ValidationError) as exc:
            raise _err(exc)
        return {"ok": True}

    @app.put("/api/devices/{dev_id}/function", dependencies=[Depends(admin)])
    async def device_function(dev_id: str, body: DeviceFunctionIn):
        """Funktion im EMS: flow = Energiefluss, monitor = nur Messwerte am Gerät."""
        try:
            await ems.set_device_function(dev_id, body.function, body.flow_pv, body.flow_battery)
        except KeyError:
            raise HTTPException(404, "Gerät nicht gefunden")
        except (ValueError, ValidationError) as exc:
            raise _err(exc)
        return {"ok": True, "warnings": ems.ctrl.flow_warnings()}

    @app.get("/api/assignments", dependencies=[Depends(admin)])
    def assignments():
        return ems.assignments()

    @app.put("/api/assignments", dependencies=[Depends(admin)])
    async def save_assignments(body: AssignIn):
        """Datenpunkte und Funktionen mehrerer Geräte auf einmal speichern (Geräte → Zuordnung)."""
        try:
            await ems.save_assignments(body.changes)
        except KeyError:
            raise HTTPException(404, "Gerät nicht gefunden")
        except (ValueError, ValidationError) as exc:
            raise _err(exc)
        return {"ok": True}

    @app.put("/api/devices/{dev_id}/mode", dependencies=[Depends(admin)])
    async def device_mode(dev_id: str, body: ModeIn):
        try:
            if body.mode == "logic":
                async with ems.ctrl.lock:
                    if not ems.logic.set_device_active(dev_id, True):
                        raise ValueError("Für dieses Gerät gibt es keinen Logik-Baustein")
                return {"ok": True}
            await ems.set_device_mode(dev_id, body.mode)
            if body.take_over:
                async with ems.ctrl.lock:
                    ems.logic.set_device_active(dev_id, False)
        except KeyError:
            raise HTTPException(404, "Gerät nicht gefunden")
        except (ValueError, ValidationError) as exc:
            raise _err(exc)
        return {"ok": True}

    # smart1 Local API: Übernahme-Assistent (Bestandsaufnahme lesen, Auswahl ins Gerät übernehmen)
    def _smart1_runtime(dev_id: str):
        rt = ems._runtime(dev_id)
        if rt is None:
            raise HTTPException(404, "Gerät nicht gefunden oder deaktiviert")
        if not hasattr(rt.driver, "inventory"):
            raise HTTPException(400, "Nur für smart1 mit Local API (Port 20000)")
        return rt

    @app.get("/api/devices/{dev_id}/smart1/inventory", dependencies=[Depends(admin)])
    async def smart1_inventory(dev_id: str):
        rt = _smart1_runtime(dev_id)
        try:
            inv = await rt.driver.inventory()
        except Exception as exc:                          # noqa: BLE001 – Verbindungs-/Passwortfehler anzeigen
            raise HTTPException(502, f"smart1 nicht erreichbar: {str(exc)[:160] or type(exc).__name__}")
        return {**inv, "options": {k: rt.cfg.options.get(k) for k in
                                   ("item_pv", "item_import", "item_export", "item_charge", "item_discharge",
                                    "item_soc", "use_pv", "use_battery")},
                "sensors": {k: v.model_dump() for k, v in rt.cfg.sensors.items()}}

    @app.post("/api/devices/{dev_id}/smart1/apply", dependencies=[Depends(admin)])
    async def smart1_apply(dev_id: str, body: dict):
        _smart1_runtime(dev_id)
        row = ems.db.get_device(dev_id)
        cfg = dict(row["config"])
        opts = dict(cfg.get("options") or {})
        for k, v in (body.get("options") or {}).items():
            if k in ("use_pv", "use_battery"):
                opts[k] = bool(v)
            elif k.startswith("item_") and k in ("item_pv", "item_import", "item_export", "item_charge",
                                                  "item_discharge", "item_soc"):
                opts[k] = str(v or "").strip()[:60]
        sensors = dict(cfg.get("sensors") or {})
        for k, sc in (body.get("sensors") or {}).items():
            if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", str(k)) or not isinstance(sc, dict):
                raise HTTPException(400, f"Ungültiger Schlüssel: {str(k)[:40]}")
            label = str(sc.get("label") or "").strip()[:60] or None
            entry = {"label": label, "unit": (str(sc.get("unit") or "").strip()[:12] or None),
                     "record": bool(sc.get("record")), "dashboard": bool(sc.get("dashboard"))}
            if not entry["record"] and not entry["dashboard"] and not label:
                sensors.pop(k, None)                      # nichts gewählt: Eintrag entfernen
            else:
                sensors[k] = entry
        cfg["options"], cfg["sensors"] = opts, sensors
        try:
            await ems.update_device(dev_id, cfg)
        except (ValueError, ValidationError) as exc:
            raise _err(exc)
        n = sum(1 for s in sensors.values() if s.get("record"))
        ems.alerts.event("info", f"smart1-Übernahme: {cfg.get('name') or dev_id}",
                         f"{n} Werte werden aufgezeichnet", dev_id, notify=False)
        return {"ok": True, "recorded": n}

    # smart1-Konfiguration: Geräte, Speicher, PV-Felder und Regelungen übernehmen
    def _s1_existing() -> list[dict]:
        return [{"id": d["id"], "name": d["name"], "host": (d.get("config") or {}).get("host"),
                 "driver": (d.get("config") or {}).get("driver")} for d in ems.devices_view(False)]

    def _s1_store(files: dict) -> dict:
        from .smart1_config import analyse
        res = analyse(files, _s1_existing())
        known = {p["id"] for p in list_custom_profiles()}
        for p in res["proposals"]:
            if p.get("profile") and p["profile"]["id"] in known:
                p["notes"].append("eigenes Profil gibt es schon – wird aktualisiert")
        ems._s1_config = res
        return res

    def list_custom_profiles():
        from .modbus_scan import list_custom
        return list_custom(ems.custom_profile_dir)

    @app.get("/api/devices/{dev_id}/smart1/config", dependencies=[Depends(admin)])
    async def smart1_config(dev_id: str):
        rt = _smart1_runtime(dev_id)
        try:
            files = await rt.driver.config_files()
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except Exception as exc:                          # noqa: BLE001
            raise HTTPException(502, f"smart1: {str(exc)[:200] or type(exc).__name__}")
        return _s1_store(files)

    @app.post("/api/smart1/config/upload", dependencies=[Depends(admin)])
    async def smart1_config_upload(request: Request):
        from .smart1_config import MAX_BYTES, unpack
        data = await request.body()
        if not data or len(data) > MAX_BYTES:
            raise HTTPException(400, "Datei fehlt oder ist zu groß")
        try:
            files = unpack(data)
        except (ValueError, OSError, EOFError) as exc:
            raise HTTPException(422, f"Datei nicht lesbar: {exc}")
        return _s1_store(files)

    @app.post("/api/smart1/config/apply", dependencies=[Depends(admin)])
    async def smart1_config_apply(body: dict):
        """Ausgewählte Vorschläge anlegen: Geräte (nur lesen), eigene Profile, PV-Dachflächen, Handwerte."""
        from .modbus_scan import build_profile, save_profile
        res = getattr(ems, "_s1_config", None)
        if not res:
            raise HTTPException(409, "Zuerst die smart1-Konfiguration einlesen")
        want = set(body.get("devices") or [])
        added, profiles, errors = [], [], []
        for p in res["proposals"]:
            if p["key"] not in want:
                continue
            try:
                if p.get("profile"):
                    pid, prof = build_profile({**p["profile"], "id": p["profile"]["id"]})
                    save_profile(ems.custom_profile_dir, pid, prof)
                    profiles.append(prof["name"])
                cfg = {**p["config"], "control": {"active": False}}
                added.append({"name": p["name"], "id": await ems.add_device(cfg)})
            except (ValueError, ValidationError, FileNotFoundError, KeyError, TypeError) as exc:
                errors.append(f"{p['name']}: {str(exc)[:160]}")
        planes_added = 0
        fields = set(body.get("planes") or [])
        if fields:
            fc = ems.settings()["forecast"]
            have = {(x.get("name"), round(float(x.get("kwp") or 0), 2)) for x in fc.get("planes") or []}
            new = [{"name": pl["name"][:60], "kwp": pl["kwp"], "tilt": pl["tilt"], "azimuth": pl["azimuth"]}
                   for pl in res["planes"] if pl["field"] in fields and (pl["name"][:60], pl["kwp"]) not in have]
            if new:
                try:
                    await ems.set_settings("forecast", {**fc, "planes": [*(fc.get("planes") or []), *new]})
                    planes_added = len(new)
                except (ValueError, ValidationError) as exc:
                    errors.append(f"PV-Dachflächen: {str(exc)[:160]}")
        blocks_added = 0
        regs = set(body.get("regulations") or [])
        if regs:
            cfg = ems.logic.config()
            blocks = list(cfg["blocks"])
            ids = {b["id"] for b in blocks}
            for r in res["regulations"]:
                if r["id"] not in regs or not r.get("auto"):
                    continue
                bid, n = "s1_hand", 1
                while f"{bid}{n}" in ids:
                    n += 1
                ids.add(f"{bid}{n}")
                blocks.append({"id": f"{bid}{n}", "type": "manual", "name": r["name"][:60], "group": "aus smart1",
                               "enabled": True, "inputs": {}, "params": {"value": r.get("value") or 0}})
                blocks_added += 1
            if blocks_added:
                async with ems.ctrl.lock:
                    ems.logic.save({**cfg, "blocks": blocks})
        if added or planes_added or blocks_added:
            ems.alerts.event("info", "smart1-Konfiguration übernommen",
                             f"{len(added)} Geräte, {planes_added} PV-Dachflächen, {blocks_added} Handwerte", None, notify=False)
        return {"devices": added, "profiles": profiles, "planes": planes_added, "blocks": blocks_added, "errors": errors}

    @app.post("/api/devices/test", dependencies=[Depends(admin)])
    async def test_device(body: DeviceIn):
        """Verbindung prüfen: Gerät einmal lesen, ohne es anzulegen."""
        from .device import Device
        from .drivers import create_driver
        from .modbus import ConnectionPool
        pool = ConnectionPool()
        try:
            dc = ems.validate_device(body.config, "test")
            dev = Device(dc, create_driver(dc, pool, ems.profile_dirs))
            await dev.poll()
            if not dev.state.online:
                await dev.poll()
            await dev.close()
            return {"ok": dev.state.online, "error": dev.state.error, "values": dev.state.values,
                    "vendor": dev.driver.vendor, "model": dev.driver.model, "kind": dev.kind,
                    "capabilities": sorted(dev.driver.capabilities)}
        except (ValueError, ValidationError, FileNotFoundError) as exc:
            raise _err(exc)
        finally:
            await pool.close_all()

    @app.post("/api/devices/compat", dependencies=[Depends(admin)])
    async def device_compat(body: DeviceIn):
        """Kompatibilitätsprüfung: nur lesend, ohne das Gerät anzulegen."""
        from . import compat
        from .device import Device
        from .drivers import catalog, create_driver
        from .modbus import ConnectionPool
        pool = ConnectionPool()
        try:
            dc = ems.validate_device(body.config, "test")
            hint = next((e["hint"] for e in catalog(ems.profile_dirs) if e["id"] == dc.driver), "")
            # Läuft das Gerät mit denselben Verbindungsdaten schon, dessen Werte nehmen: manche Geräte lassen
            # nur eine Modbus-Verbindung zu
            live = next((d for d in ems.devices if d.id == body.device_id), None)
            same = ("driver", "host", "port", "unit_id", "options")
            if live and live.state.online and all(getattr(live.cfg, k) == getattr(dc, k) for k in same):
                return compat.report(live, hint)
            dev = Device(dc, create_driver(dc, pool, ems.profile_dirs))
            await dev.poll()
            if not dev.state.online:
                await dev.poll()
            await dev.close()
            return compat.report(dev, hint)
        except (ValueError, ValidationError, FileNotFoundError) as exc:
            raise _err(exc)
        finally:
            await pool.close_all()

    # ------------------------------------------------------------------ Modbus-Server (Relay für andere Systeme)
    def _mbs_view():
        mbs = ems.modbus_server
        cfg = mbs.config()
        return {"config": {k: v for k, v in cfg.items() if k != "registers"}, "registers": mbs.table(),
                "status": mbs.status()}

    @app.get("/api/modbus-server", dependencies=[Depends(admin)])
    def modbus_server_get():
        return _mbs_view()

    @app.put("/api/modbus-server", dependencies=[Depends(admin)])
    async def modbus_server_put(body: dict):
        try:
            await ems.modbus_server.save(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return _mbs_view()

    @app.get("/api/modbus-server/sources", dependencies=[Depends(admin)])
    def modbus_server_sources():
        mbs = ems.modbus_server
        used = {r["source"]: r["addr"] for r in mbs.config()["registers"]}
        vals = mbs.snapshot()
        return [{**s, "value": vals.get(s["source"]), "addr": used.get(s["source"])} for s in mbs.sources()]

    @app.post("/api/modbus-server/auto", dependencies=[Depends(admin)])
    async def modbus_server_auto(body: dict):
        """Register automatisch vergeben (append: ergänzen, rebuild: neu aufbauen) und speichern."""
        mbs = ems.modbus_server
        mode = "rebuild" if body.get("mode") == "rebuild" else "append"
        try:
            cfg = mbs.auto_assign({**mbs.config(), **(body.get("config") or {})}, mode, body.get("sources"))
            added = cfg.pop("added", 0)
            await mbs.save(cfg)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {**_mbs_view(), "added": added}

    @app.get("/api/modbus-server/export", dependencies=[Depends(admin)])
    def modbus_server_export(request: Request, format: str = "csv", host: str = ""):
        try:
            content, media, name = ems.modbus_server.export(format, host.strip() or request.url.hostname or "")
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return Response(content=content.encode("utf-8"), media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ------------------------------------------------------------------ Loxone
    def _loxone_view() -> dict:
        lox = ems.loxone
        snap = lox.snapshot()
        return {"config": lox.view(), "status": lox.status(), "commands": lox.commands(),
                "sources": [{**s, "value": snap.get(s["source"])} for s in lox.sources()],
                "timeout_s": ems.cfg.external.timeout_s}

    @app.get("/api/loxone", dependencies=[Depends(admin)])
    def loxone_get():
        return _loxone_view()

    @app.put("/api/loxone", dependencies=[Depends(admin)])
    async def loxone_put(body: dict):
        try:
            ems.loxone.save(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return _loxone_view()

    @app.post("/api/loxone/template", dependencies=[Depends(admin)])
    async def loxone_template(body: LoxoneTemplateIn):
        """Vorlage für Loxone Config; der API-Key wird nur eingesetzt, nicht gespeichert."""
        try:
            content, name = ems.loxone.template(body.kind, body.base, body.key)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return Response(content=content.encode("utf-8"), media_type="application/xml",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.post("/api/loxone/miniserver", dependencies=[Depends(admin)])
    async def loxone_miniserver():
        """Verbindung prüfen und Bausteine der Visualisierung auflisten (nur lesend)."""
        from .drivers.loxone import LoxoneError
        try:
            ms = ems.loxone.miniserver()
        except LoxoneError as exc:
            raise HTTPException(400, str(exc))
        try:
            return {**await ms.info(), "controls": await ms.controls()}
        except LoxoneError as exc:
            raise HTTPException(400, str(exc))
        finally:
            await ms.close()

    @app.get("/api/loxone/values", dependencies=[Depends(loxone_key)])
    def loxone_values(request: Request):
        """Werte für den virtuellen HTTP-Eingang von Loxone."""
        if not ems.loxone.config()["enabled"]:
            raise HTTPException(403, "Werte für Loxone sind nicht eingeschaltet (API → Loxone)")
        ems.loxone.last_poll = {"ts": time.time(), "peer": request.client.host if request.client else ""}
        body = ",\n".join(f'"{k}":{number(v)}' for k, v in ems.loxone.values().items())
        return Response(content="{" + body + "}", media_type="application/json", headers={"Cache-Control": "no-store"})

    @app.get("/api/loxone/cmd/{cmd}/{value}", dependencies=[Depends(loxone_key)])
    async def loxone_cmd(cmd: str, value: str, request: Request):
        """Befehl von einem virtuellen Ausgang (Loxone sendet GET)."""
        try:
            return await ems.loxone.command(cmd, value, request.client.host if request.client else "")
        except PermissionError as exc:
            raise HTTPException(403, str(exc))
        except KeyError:
            raise HTTPException(404, "Unbekannter Befehl")
        except (ValueError, ValidationError) as exc:
            raise _err(exc)

    # ------------------------------------------------------------------ Fahrzeuge, Ladekarten, Ladevorgänge
    def _wallbox_view() -> list[dict]:
        out = []
        vm = ems.vehicles
        for d in ems.devices:
            if d.kind != "wallbox":
                continue
            v, src = vm.assigned(d.id)
            cp = getattr(d.driver, "cp", None)
            out.append({"id": d.id, "name": d.name, "online": d.state.online, "status": d.v("status"),
                        "power": d.load_power, "soc": d.v("vehicle_soc"), "token": vm.tokens.get(d.id),
                        "vehicle_id": v and v["id"], "vehicle_name": v and v["name"], "source": src,
                        "ocpp": cp.version if cp is not None else None, "note": (d.flex or {}).get("vehicle"),
                        "ev": dict(cp.ev) if cp is not None and cp.ev else None})
        return out

    @app.get("/api/vehicles", dependencies=[Depends(viewer)])
    def vehicles_get():
        return {**ems.vehicles.config(), "wallboxes": _wallbox_view()}

    @app.put("/api/vehicles", dependencies=[Depends(admin)])
    async def vehicles_put(body: dict):
        try:
            ems.vehicles.save(body)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc))
        return {**ems.vehicles.config(), "wallboxes": _wallbox_view()}

    @app.delete("/api/vehicles/seen/{token}", dependencies=[Depends(admin)])
    def vehicles_seen_delete(token: str):
        from .vehicles import SEEN_META, norm_token
        vm = ems.vehicles
        vm.seen = [x for x in vm.seen if x["token"] != norm_token(token)]
        ems.db.set_meta(SEEN_META, json.dumps(vm.seen))
        return {"seen": vm.seen}

    @app.put("/api/devices/{dev_id}/vehicle", dependencies=[Depends(admin)])
    async def device_vehicle(dev_id: str, body: dict):
        if not any(d.id == dev_id and d.kind == "wallbox" for d in ems.devices):
            raise HTTPException(404, "Wallbox nicht gefunden")
        try:
            ems.vehicles.set_manual(dev_id, body.get("vehicle_id") or None)
        except KeyError:
            raise HTTPException(404, "Fahrzeug nicht gefunden")
        return {"wallboxes": _wallbox_view()}

    @app.get("/api/charge-sessions", dependencies=[Depends(viewer)])
    def charge_sessions(start: str | None = None, end: str | None = None, vehicle: str | None = None,
                        token: str | None = None, format: str = "json"):
        def ts(x, add=0):
            if not x:
                return None
            try:
                return datetime.fromisoformat(x).timestamp() + add
            except ValueError:
                raise HTTPException(400, "Datum als JJJJ-MM-TT")
        rows = ems.vehicles.sessions(ts(start), ts(end, 86400), vehicle, token, 5000)
        if format == "csv":
            name = f"ladevorgaenge-{start or 'alle'}.csv"
            return Response(ems.vehicles.sessions_csv(rows), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})
        from .economy import community_state
        tz = ZoneInfo(ems.cfg.site.timezone)
        months = sorted({datetime.fromtimestamp(r["start_ts"], tz).strftime("%Y-%m") for r in rows if r["energy_wh"]})
        return {"sessions": rows, **ems.vehicles.summary(rows),
                "communities": community_state(ems.cfg.economy.communities, months, datetime.now(tz).strftime("%Y-%m"), export=False)}

    # ------------------------------------------------------------------ Logik (frei verknüpfbare Bausteine)
    def _logic_view() -> dict:
        lg = ems.logic
        devs = [{"id": d.id, "name": d.name, "kind": d.kind, "active": d.cfg.control.active, "online": d.state.online}
                for d in ems.devices]
        return {**lg.config(), "status": lg.status(), "devices": devs}

    # ------------------------------------------------------------------ Netzbetreibervorgaben
    # ------------------------------------------------------------------ NAK-Prüfung
    @app.get("/api/nak")
    async def nak_status(user: dict = Depends(viewer)):
        from . import documents as docmod, envelope, gridcode, nak as nakmod
        last = next(iter(_protocols()), None)
        pdocs = await db.run(docmod.plant_docs, db)
        archived = {d["doc_type"] for d in pdocs}
        listed = [{k: d.get(k) for k in ("id", "kind", "title", "doc_type", "type_name", "issued", "filename", "size",
                                         "added")} | {"valid_until": d["info"].get("valid_until"),
                                                      "missing": d["info"].get("missing")}
                  for d in pdocs] if permissions.can(user, "control-nak") else []
        ops = _op_store()
        return {"config": ems.cfg.nak.model_dump(),
                "check": nakmod.check(ems.cfg, ems.ctrl, archived=archived, rules=ops.get("rules"),
                                      concept=ops.get("envelope")),
                "documents": listed, "doc_types": docmod.DOC_TYPES, "archived": sorted(archived),
                "docs": nakmod.DOC_LABELS, "settings": nakmod.SETTING_LABELS, "tor_defaults": gridcode.TOR_TYPE_A,
                "envelope": {"config": ems.cfg.envelope.model_dump(), "now": envelope.evaluate(ems.cfg)
                             if ems.cfg.envelope.enabled else None},
                "protocol": {"id": last["id"], "ts": last["ts"],
                             "devices": [{"name": d["name"], **d.get("summary", {}), "error": d.get("error")}
                                         for d in last["devices"]]} if last else None}

    @app.post("/api/nak/apply", dependencies=[Depends(admin)])
    async def nak_apply(body: dict):
        """Einstellungen aus dem NAK übernehmen: export = Einspeisegrenze, failsafe = Ausfallverhalten."""
        from . import nak as nakmod
        what = body.get("what")
        try:
            if what == "export":
                new = nakmod.apply_export(ems.cfg, ems.cfg.nak)
                await ems.set_settings("site", new["site"])            # zuerst die Grenze, dann die Betriebsart
                await ems.set_settings("pv_control", new["pv_control"])
                changed = ["Einspeisegrenze", "Betriebsart Einspeisebegrenzung", "sichere Grenze beim Beenden"]
            elif what == "failsafe":
                await ems.set_settings("pv_control", {**ems.cfg.pv_control.model_dump(), "stop_action": "failsafe"})
                changed = ["sichere Grenze beim Beenden"]
                for d in list(ems.ctrl.devices):
                    if d.can_limit_pv and d.driver.limit_revert_s():
                        row = ems.db.get_device(d.id)
                        cfg = dict(row["config"])
                        cfg["options"] = {**(cfg.get("options") or {}), "revert_timeout_s": 0}
                        await ems.update_device(d.id, cfg)
                        changed.append(f"Rückfallzeit 0: {d.name}")
            else:
                raise HTTPException(400, "Unbekannte Aktion")
        except (ValueError, ValidationError) as exc:
            raise _err(exc)
        ems.alerts.event("info", "NAK-Einstellungen übernommen", ", ".join(changed), notify=False)
        return {"changed": changed}

    def _protocols() -> list:
        try:
            return json.loads(ems.db.get_meta("nak_protocols", "[]"))
        except ValueError:
            return []

    @app.post("/api/nak/protocol")
    async def nak_protocol_run(user: dict = Depends(admin)):
        """Prüfprotokoll: Kennlinien und Abschaltwerte aller Wechselrichter lesen (nur lesend) und vergleichen."""
        from . import gridcode
        devs = []
        for d in list(ems.ctrl.devices):
            if d.kind not in ("inverter", "hybrid"):
                continue
            entry = {"id": d.id, "name": d.name, "driver": d.cfg.driver, "online": d.state.online}
            if not d.state.online:
                entry["error"] = "Gerät nicht erreichbar"
            else:
                try:
                    async with ems.ctrl.lock:
                        entry["read"] = await asyncio.wait_for(d.driver.read_gridcode(), 30)
                    if entry["read"] is None:
                        entry["error"] = "Gerät bietet kein SunSpec – Kennlinien nicht über Modbus lesbar"
                except Exception as exc:
                    entry["error"] = f"Lesen fehlgeschlagen: {type(exc).__name__}: {exc}"[:300]
            devs.append(entry)
        prot = gridcode.protocol(ems.cfg, devs, user.get("username"))
        lst = _protocols()
        prot["id"] = (max((p.get("id", 0) for p in lst), default=0) + 1)
        lst = ([prot] + lst)[:20]
        ems.db.set_meta("nak_protocols", json.dumps(lst))
        ems.alerts.event("info", "Prüfprotokoll erstellt", f"{len(devs)} Wechselrichter gelesen", notify=False)
        return prot

    @app.get("/api/nak/protocols", dependencies=[Depends(viewer)])
    def nak_protocols():
        return [{"id": p["id"], "ts": p["ts"], "devices": [{"name": d["name"], **d.get("summary", {}),
                                                              "error": d.get("error")} for d in p["devices"]]}
                for p in _protocols()]

    @app.get("/api/nak/protocol/{pid}", dependencies=[Depends(viewer)])
    def nak_protocol(pid: int, format: str = "json"):
        from . import gridcode
        p = next((x for x in _protocols() if x.get("id") == pid), None)
        if not p:
            raise HTTPException(404, "Protokoll nicht gefunden")
        if format == "html":
            return HTMLResponse(gridcode.render_html(p, ems.cfg), headers={"Content-Security-Policy": gridcode.PRINT_CSP})
        return p

    @app.delete("/api/nak/protocol/{pid}", dependencies=[Depends(admin)])
    def nak_protocol_delete(pid: int):
        ems.db.set_meta("nak_protocols", json.dumps([x for x in _protocols() if x.get("id") != pid]))
        return {"ok": True}

    @app.get("/api/grid_operator", dependencies=[Depends(viewer)])
    def grid_operator_status():
        st = ems.ctrl.grid_status()
        st["text"] = ems._grid_text(st["active"]) if st["active"] else None
        return st

    @app.post("/api/grid_operator/test", dependencies=[Depends(admin)])
    def grid_operator_test(body: dict):
        """Inbetriebnahme: Stufe für einige Minuten erzwingen ({stage: Index|null, minutes}; minutes 0 = Ende)."""
        go = ems.cfg.grid_operator
        if not go.enabled:
            raise HTTPException(409, "Netzbetreibervorgaben sind ausgeschaltet")
        stage = body.get("stage")
        try:
            minutes = float(body.get("minutes", 5))
        except (TypeError, ValueError):
            raise HTTPException(400, "Ungültige Dauer")
        if stage is not None and (not isinstance(stage, int) or not 0 <= stage < len(go.stages)):
            raise HTTPException(400, "Stufe gibt es nicht")
        minutes = max(0.0, min(60.0, minutes))
        ems.ctrl.gridop.set_test(stage, minutes * 60)
        return ems.ctrl.grid_status()

    @app.get("/api/logic", dependencies=[Depends(viewer)])
    def logic_get():
        return _logic_view()

    @app.get("/api/logic/status", dependencies=[Depends(viewer)])
    def logic_status():
        return ems.logic.status()

    @app.get("/api/logic/catalog", dependencies=[Depends(viewer)])
    def logic_catalog():
        from .logic import CATALOG
        return [{"type": k, **v} for k, v in CATALOG.items()]

    @app.get("/api/logic/sources", dependencies=[Depends(viewer)])
    def logic_sources():
        vals = ems.logic._env()
        vals.update({k.replace(".out", ""): v for k, v in ems.logic.values.items()})
        vals.update(ems.logic.values)
        return [{**s, "value": vals.get(s["source"])} for s in ems.logic.sources()]

    @app.put("/api/logic", dependencies=[Depends(admin)])
    async def logic_put(body: dict):
        async with ems.ctrl.lock:
            try:
                ems.logic.save(body)
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, str(exc))
        return _logic_view()

    @app.post("/api/logic/{bid}/param", dependencies=[Depends(admin)])
    async def logic_param(bid: str, body: dict):
        async with ems.ctrl.lock:
            try:
                ems.logic.set_param(bid, str(body.get("name")), body.get("value"))
            except KeyError:
                raise HTTPException(404, "Baustein nicht gefunden")
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, str(exc))
        return _logic_view()

    # ------------------------------------------------------------------ Discovery
    def _ocpp_results() -> list[dict]:
        """Wallboxen, die sich per OCPP beim EMS gemeldet haben (auch noch nicht eingerichtete)."""
        out = []
        for cp in OCPP.points.values():
            if not cp.connected:
                continue
            b = cp.boot or {}
            name = " ".join(x for x in (b.get("chargePointVendor"), b.get("chargePointModel")) if x) or "OCPP-Wallbox"
            out.append({"host": cp.cp_id, "port": None, "unit_id": None, "driver": "ocpp", "name": name,
                        "kind": "wallbox", "detail": f"OCPP {cp.version}, Ladepunkt-ID {cp.cp_id}", "protocol": "ocpp"})
        return out

    @app.get("/api/discovery", dependencies=[Depends(admin)])
    async def discovery_status():
        st = ems.discovery.status()
        return {**st, "results": [*st["results"], *_ocpp_results()]}

    # ------------------------------------------------------------------ OCPP (Wallbox verbindet sich zum EMS)
    @app.websocket("/ocpp/{cp_id}")
    async def ocpp_ws(ws: WebSocket, cp_id: str):
        why = "fremde Webseite" if foreign_origin(ws.headers, trusted) else "zu viele unbekannte Ladepunkte" \
            if not OCPP.admit(cp_id) else "falsches Passwort" if not OCPP.check_auth(cp_id, ws.headers.get("authorization")) else None
        if why:
            log.warning("OCPP: Verbindung von %s abgelehnt (%s)", ws.client.host if ws.client else "?", why)
            await ws.close(code=1008)
            return
        protos = [p.strip() for p in (ws.headers.get("sec-websocket-protocol") or "").split(",") if p.strip()]
        version = OCPP.negotiate(protos)
        await ws.accept(subprotocol=version)
        await OCPP.serve(ws, cp_id, version)

    # async: die Suche wird als Task im Event-Loop gestartet (nicht im Thread-Pool)
    @app.post("/api/discovery", dependencies=[Depends(admin)])
    async def discovery_start(body: DiscoveryIn):
        try:
            ems.discovery.start(body.target, body.ports)
        except (ValueError, RuntimeError) as exc:
            raise _err(exc)
        return ems.discovery.status()

    @app.put("/api/discovery/networks", dependencies=[Depends(admin)])
    async def discovery_networks(body: NetworksIn):
        try:
            return {"networks": ems.discovery.set_networks(body.networks)}
        except ValueError as exc:
            raise _err(exc)

    @app.delete("/api/discovery", dependencies=[Depends(admin)])
    async def discovery_cancel():
        ems.discovery.cancel()
        return ems.discovery.status()

    # ------------------------------------------------------------------ Modbus-Scanner und eigene Profile
    @app.get("/api/scan", dependencies=[Depends(admin)])
    async def scan_status():
        return ems.scanner.status()

    @app.get("/api/scan/results", dependencies=[Depends(admin)])
    async def scan_results():
        return {"results": ems.scanner.results(), **ems.scanner.status()}

    @app.post("/api/scan", dependencies=[Depends(admin)])
    async def scan_start(body: dict = Body(...)):
        try:
            ems.scanner.start(body, ems.profile_dirs)
        except (ValueError, RuntimeError, TypeError) as exc:
            raise _err(exc)
        return ems.scanner.status()

    @app.post("/api/scan/refresh", dependencies=[Depends(admin)])
    async def scan_refresh():
        try:
            ems.scanner.refresh()
        except (ValueError, RuntimeError) as exc:
            raise _err(exc)
        return ems.scanner.status()

    @app.delete("/api/scan", dependencies=[Depends(admin)])
    async def scan_cancel():
        ems.scanner.cancel()
        return ems.scanner.status()

    @app.get("/api/profiles/custom", dependencies=[Depends(admin)])
    def custom_profiles():
        from .modbus_scan import list_custom
        used = {}
        for d in ems.devices_view(True):
            used.setdefault(str(d.get("config", {}).get("driver") or "").split("@")[0], []).append(d["name"])
        return [{**p, "used_by": used.get(p["id"], [])} for p in list_custom(ems.custom_profile_dir)]

    @app.get("/api/profiles/{pid}", dependencies=[Depends(admin)])
    def profile_detail(pid: str):
        from .modbus_scan import get_profile
        try:
            return get_profile(pid, ems.profile_dirs)
        except FileNotFoundError:
            raise HTTPException(404, "Profil nicht gefunden")

    @app.get("/api/profiles/{pid}/yaml", dependencies=[Depends(admin)])
    def profile_yaml(pid: str):
        from .drivers.profile_driver import find_profile
        if not re.fullmatch(r"[a-z0-9_]{1,64}", pid):
            raise HTTPException(404, "Profil nicht gefunden")
        try:
            path = find_profile(pid, ems.profile_dirs)
        except FileNotFoundError:
            raise HTTPException(404, "Profil nicht gefunden")
        return Response(path.read_text(encoding="utf-8"), media_type="text/yaml; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{pid}.yaml"'})

    @app.put("/api/profiles/custom", dependencies=[Depends(admin)])
    def save_custom_profile(body: dict = Body(...)):
        from .modbus_scan import build_profile, save_profile
        try:
            pid, prof = build_profile(body)
            if body.get("new") and (ems.custom_profile_dir / f"{pid}.yaml").exists():
                raise ValueError("Ein eigenes Profil mit diesem Namen gibt es schon – anderen Namen wählen "
                                 "oder das bestehende bearbeiten")
            save_profile(ems.custom_profile_dir, pid, prof)
        except (ValueError, TypeError, KeyError) as exc:
            raise _err(exc)
        except Exception as exc:
            raise _err(ValueError(f"Profil ungültig: {exc}"))
        return {"id": pid}

    @app.delete("/api/profiles/custom/{pid}", dependencies=[Depends(admin)])
    def delete_custom_profile(pid: str):
        from .modbus_scan import delete_profile
        users = [d["name"] for d in ems.devices_view(True)
                 if str(d.get("config", {}).get("driver") or "").split("@")[0] == pid and not d.get("deleted_at")]
        if users:
            raise HTTPException(409, f"Profil wird noch verwendet von: {', '.join(users)}")
        try:
            delete_profile(ems.custom_profile_dir, pid)
        except FileNotFoundError:
            raise HTTPException(404, "Profil nicht gefunden")
        return {"ok": True}

    # ------------------------------------------------------------------ Einstellungen
    @app.get("/api/settings")
    def get_settings(user: dict = Depends(admin)):
        return permissions.settings_for(user, ems.settings())

    @app.put("/api/settings/{section}")
    async def put_settings(section: str, body: dict, request: Request, user: dict = Depends(admin)):
        if section == "web" and body.get("redirect") and not ems.cfg.web.redirect and request.url.scheme != "https":
            raise HTTPException(400, "Bitte zuerst die Oberfläche über https:// öffnen und dort einschalten. "
                                     "So ist sicher, dass die verschlüsselte Verbindung funktioniert.")
        try:
            cur = getattr(ems.cfg, section).model_dump() if section in SETTINGS_SECTIONS else {}
            new = await ems.set_settings(section, permissions.merge_settings(user, section, cur, body))
            return permissions.settings_for(user, {section: new}).get(section, {})
        except PermissionError:
            raise HTTPException(403, "Keine Berechtigung: Ihr Benutzer darf hier nur lesen.")
        except KeyError:
            raise HTTPException(404, "Unbekannter Abschnitt")
        except (ValueError, ValidationError) as exc:
            raise _err(exc)

    # ------------------------------------------------------------------ Statistik
    def _range(start: str | None, end: str | None, default_days: int = 1) -> tuple[float, float]:
        tz = ZoneInfo(ems.cfg.site.timezone)
        now = datetime.now(tz)

        def parse(s):
            d = datetime.fromisoformat(s)
            return d if d.tzinfo else d.replace(tzinfo=tz)

        e = parse(end) if end else now
        s = parse(start) if start else (now.replace(hour=0, minute=0, second=0, microsecond=0)
                                         - timedelta(days=default_days - 1))
        return s.timestamp(), e.timestamp()

    @app.get("/api/energy", dependencies=[Depends(viewer)])
    async def energy(start: str | None = None, end: str | None = None,
                     group: Literal["hour", "day", "month", "year"] = "hour"):
        s, e = _range(start, end)
        await ems.recorder.save()

        def calc():
            from .economy import add_communities, load_data, price_info
            tz, price = ems.cfg.site.timezone, ems.tariff_price()     # dieselben Tarife wie in der Wirtschaftlichkeit
            rep = energy_report(db, s, e, group, tz, price)
            eg = add_communities(ems.cfg.economy, rep, price, tz, s, e, ems.gridfees)
            rep["prices"] = price_info(ems.cfg.economy, rep, price, tz, s, e, load_data(db, ems.cfg.economy))
            rep["communities"] = eg
            return rep
        res = await db.read(calc)
        res["currency"] = ems.cfg.prices.currency
        return res

    @app.post("/api/analysis/compare", dependencies=[Depends(viewer)])
    async def analysis_compare(body: dict):
        """Zeiträume vergleichen: {periods: [{label, start: JJJJ-MM-TT, end: JJJJ-MM-TT (ausschließlich)}], group?: day|month}"""
        from . import analysis
        periods = body.get("periods") or []
        if not isinstance(periods, list) or not 1 <= len(periods) <= 12:
            raise HTTPException(400, "1 bis 12 Zeiträume angeben")
        await ems.recorder.save()
        try:
            for p in periods:
                date.fromisoformat(str(p.get("start"))), date.fromisoformat(str(p.get("end")))
            group = body.get("group") if body.get("group") in ("day", "month") else None

            def calc():
                from .economy import add_communities
                tz, price = ems.cfg.site.timezone, ems.tariff_price()
                return analysis.compare(db, periods, tz, price, group, lambda rep, a, b: add_communities(
                    ems.cfg.economy, rep, price, tz, a, b, ems.gridfees))
            res = await db.read(calc)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, f"Zeitraum ungültig: {exc}")
        return {"periods": res, "currency": ems.cfg.prices.currency}

    @app.get("/api/analysis", dependencies=[Depends(viewer)])
    async def analysis_overview():
        """Jahres-/Monatswerte und Hinweise zur Anlage."""
        from . import analysis
        await ems.recorder.save()
        tz = ZoneInfo(ems.cfg.site.timezone)
        res = await db.read(lambda: analysis.analyse(db, ems.cfg.site.timezone, datetime.now(tz).date(),
                                                     ems.cfg.forecast.planes, ems.tariff_price()))
        res["currency"] = ems.cfg.prices.currency
        return res

    def _zero_paid() -> dict:
        try:
            v = json.loads(db.get_meta("zero.paid") or "{}")
        except ValueError:
            v = {}
        return v if isinstance(v, dict) else {}

    @app.put("/api/economy/zero/paid", dependencies=[Depends(admin)])
    def economy_zero_paid(body: dict):
        """Monat als bezahlt markieren ({community, month, paid: true/false, date?})."""
        from .economy import zero_key
        comm, month = str(body.get("community") or ""), str(body.get("month") or "")
        if not comm or not re.fullmatch(r"\d{4}-\d{2}", month):
            raise HTTPException(400, "Gemeinschaft und Monat (JJJJ-MM) angeben")
        paid = _zero_paid()
        key = zero_key(comm, month)
        if body.get("paid"):
            d = str(body.get("date") or datetime.now().date().isoformat())
            try:
                d = date.fromisoformat(d).isoformat() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) else ""
            except ValueError:
                d = ""
            if not d:
                raise HTTPException(400, "Ungültiges Datum (JJJJ-MM-TT)")
            paid[key] = d
        else:
            paid.pop(key, None)
        db.set_meta("zero.paid", json.dumps(paid))
        return {"key": key, "paid": paid.get(key)}

    @app.get("/api/economy/zero", dependencies=[Depends(viewer)])
    async def economy_zero(year: int | None = None, format: str = "json"):
        """Verschenkte Energie (Zero) je Gemeinschaft und Monat, für die Weiterverrechnung an den Empfänger."""
        from .economy import zero_csv, zero_report
        rep = zero_report(ems.cfg.economy, year, _zero_paid())
        if format == "csv":
            name = f"zero-{year or 'alle'}.csv"
            return Response(zero_csv(rep), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})
        return rep

    @app.get("/api/economy", dependencies=[Depends(viewer)])
    async def economy():
        """Wirtschaftlichkeit: Investitionen, Amortisation, Rendite. „as_of“ = Zeitpunkt der Berechnung (siehe eco_cache)."""
        await ems.recorder.save()
        res = await ems.economy.get()
        res["currency"] = ems.cfg.prices.currency
        res["market"] = ems.market.status
        res["online"] = {"spot": ems.market.spot_status, "url": ems.market.url_status}
        res["eg_austria"] = ems.egaustria.info()
        res["eg_info"] = ems.eginfo.info()
        return res

    def _device_kinds() -> dict[str, str]:
        return {d.series_id: d.kind for d in ems.ctrl.devices}

    @app.get("/api/economy/devices", dependencies=[Depends(viewer)])
    async def economy_devices():
        """Geräte, die einer Kostenstelle zugeordnet werden können."""
        from .costcenters import candidates
        return await db.read(candidates, db, _device_kinds())

    @app.post("/api/economy/market/check", dependencies=[Depends(admin)])
    async def economy_market_check():
        """Online-Tarife (Marktpreis, Börse, Tarifseiten) jetzt abrufen."""
        return await ems.market.check_all()

    @app.post("/api/economy/egaustria/connect", dependencies=[Depends(admin)])
    async def egaustria_connect(body: dict):
        """Mit dem EG-Austria-Portal verbinden. Der Token wird nur lokal gespeichert und nie zurückgegeben."""
        from .egaustria import PortalError
        try:
            return await ems.egaustria.connect(str(body.get("token") or ""), bool(body.get("create_token", True)))
        except PortalError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/economy/egaustria/sync", dependencies=[Depends(admin)])
    async def egaustria_sync():
        return await ems.egaustria.sync()

    @app.delete("/api/economy/egaustria", dependencies=[Depends(admin)])
    async def egaustria_disconnect():
        """Zugang im EMS löschen (ein Zugangstoken bleibt im Portal gültig, bis er abläuft)."""
        ems.egaustria.disconnect()
        return ems.egaustria.info()

    @app.post("/api/economy/eginfo/connect", dependencies=[Depends(admin)])
    async def eginfo_connect(body: dict):
        """Mit eg.info verbinden. E-Mail und Passwort werden nur lokal gespeichert und nie zurückgegeben."""
        from .eginfo import PlatformError
        try:
            return await ems.eginfo.connect(str(body.get("email") or ""), str(body.get("password") or ""))
        except PlatformError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/economy/eginfo/sync", dependencies=[Depends(admin)])
    async def eginfo_sync():
        return await ems.eginfo.sync()

    @app.delete("/api/economy/eginfo", dependencies=[Depends(admin)])
    async def eginfo_disconnect():
        ems.eginfo.disconnect()
        return ems.eginfo.info()

    # ------------------------------------------------------------------ PV-Prognose
    @app.get("/api/forecast", dependencies=[Depends(viewer)])
    def forecast_status():
        return {**ems.forecast.status(), "control": ems.ctrl.forecast_info}

    @app.get("/api/forecast/accuracy", dependencies=[Depends(viewer)])
    async def forecast_accuracy(days: int = Query(30, ge=1, le=400), date_from: str | None = Query(None, alias="from"),
                                date_to: str | None = Query(None, alias="to")):
        """Prognose (Vortag, kurzfristig, Modell) im Vergleich zur gemessenen PV-Erzeugung je Tag."""
        from .forecast import ForecastError
        try:
            return await ems.db.read(ems.forecast.accuracy, days, None, date_from, date_to)
        except ForecastError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/pv-modules", dependencies=[Depends(viewer)])
    async def pv_modules(q: str = Query("", max_length=80)):
        """Suche in der mitgelieferten Modulliste (Leistung, Wirkungsgrad, Temperaturkoeffizient, NOCT)."""
        from . import pvmodules
        return await asyncio.to_thread(pvmodules.search, q)

    @app.get("/api/forecast/day", dependencies=[Depends(viewer)])
    async def forecast_day(date: str):
        """Prognose und Messung eines Tages je Stunde."""
        from .forecast import ForecastError
        await ems.recorder.save()
        try:
            return await ems.db.read(ems.forecast.day, date)
        except ForecastError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/forecast/geocode", dependencies=[Depends(admin)])
    async def forecast_geocode(body: dict):
        from .forecast import ForecastError
        try:
            return {"results": await ems.forecast.geocode(str(body.get("address") or ""))}
        except ForecastError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/forecast/refresh", dependencies=[Depends(admin)])
    async def forecast_refresh():
        from .forecast import ForecastError
        try:
            return await ems.forecast.refresh()
        except ForecastError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/forecast/log-range", dependencies=[Depends(admin)])
    async def forecast_log_range():
        return await ems.db.run(ems.forecast.log_range)

    @app.post("/api/forecast/recalculate", dependencies=[Depends(admin)])
    async def forecast_recalculate(body: dict = Body(...)):
        """Protokollierte Prognosen eines Zeitraums mit der aktuellen Anlagenbeschreibung neu berechnen."""
        from .forecast import ForecastError
        try:
            return await ems.forecast.recalculate(str(body.get("from") or ""), str(body.get("to") or ""))
        except ForecastError as e:
            raise HTTPException(400, str(e)) from None

    # ------------------------------------------------------------------ Schnittstellen: smart1-Portal
    def _smart1_call(fn):
        from .smart1 import Smart1Error

        async def wrapped(*a):
            try:
                r = fn(*a)
                return await r if hasattr(r, "__await__") else r
            except Smart1Error as e:
                raise HTTPException(400, str(e)) from None
        return wrapped

    @app.get("/api/integrations", dependencies=[Depends(admin)])
    async def integrations():
        return {"smart1": ems.smart1.info(), "eg_austria": ems.egaustria.info(), "eg_info": ems.eginfo.info(),
                "mqtt": ems.cfg.mqtt.enabled, "mqtt_prefix": ems.cfg.mqtt.topic_prefix, "api_keys": len(auth.list_keys()) + bool(ems.boot.api.api_key),
                "modbus_server": ems.modbus_server.status(), "loxone": ems.loxone.status()}

    @app.post("/api/integrations/smart1/connect", dependencies=[Depends(admin)])
    async def smart1_connect(body: dict):
        return await _smart1_call(ems.smart1.connect)(str(body.get("api_key") or ""))

    @app.put("/api/integrations/smart1", dependencies=[Depends(admin)])
    async def smart1_configure(body: dict):
        if body.get("plant") and body["plant"] != ems.smart1.info()["plant"]:
            await _smart1_call(ems.smart1.select_plant)(str(body["plant"]))
        mapping = body.get("mapping")
        return await _smart1_call(ems.smart1.configure)(
            mapping if isinstance(mapping, dict) else None,
            bool(body["auto"]) if "auto" in body else None,
            str(body["import_from"] or "") if "import_from" in body else None)

    @app.post("/api/integrations/smart1/sync", dependencies=[Depends(admin)])
    async def smart1_sync():
        return await ems.smart1.sync()

    @app.delete("/api/integrations/smart1/imported", dependencies=[Depends(admin)])
    async def smart1_remove_imported():
        n = ems.smart1.remove_imported()
        return {**ems.smart1.info(), "removed_days": n}

    @app.delete("/api/integrations/smart1", dependencies=[Depends(admin)])
    async def smart1_disconnect():
        ems.smart1.disconnect()
        return ems.smart1.info()

    @app.post("/api/economy/invoice", dependencies=[Depends(admin)])
    async def economy_invoice(request: Request):
        """Abrechnung einer Energiegemeinschaft (PDF im Body) auslesen. Speichert nichts: Die Oberfläche zeigt die
        Werte an und übernimmt sie erst beim Speichern. Die PDF-Datei selbst wird nicht aufbewahrt."""
        import asyncio
        from .eginvoice import parse_invoices, pdf_text
        data = await request.body()
        if not data or len(data) > 5_000_000:
            raise HTTPException(400, "Bitte eine PDF-Datei bis 5 MB senden")
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, "Das ist keine PDF-Datei")
        try:
            text = await asyncio.to_thread(pdf_text, data)
            res = parse_invoices(text)
        except (ValueError, RuntimeError) as e:
            raise HTTPException(422, str(e))
        except Exception:
            raise HTTPException(422, "Die PDF-Datei konnte nicht gelesen werden")
        from urllib.parse import unquote
        await _archive(data, "eeg", _eeg_meta(res), unquote(request.headers.get("X-Filename") or "abrechnung.pdf"))
        return res

    # ------------------------------------------------------------------ OeMAG-Gutschriften (Einspeisevergütung)
    @app.post("/api/economy/oemag", dependencies=[Depends(admin)])
    async def economy_oemag_upload(request: Request):
        """Gutschrift der OeMAG (PDF im Body) einlesen und speichern. Übernommen werden nur Beleg-Nr., Zeiträume,
        kWh, Tarif und Beträge; die PDF-Datei selbst wird nicht aufbewahrt."""
        import asyncio
        from . import oemag
        from .eginvoice import pdf_text
        data = await request.body()
        if not data or len(data) > 5_000_000:
            raise HTTPException(400, "Bitte eine PDF-Datei bis 5 MB senden")
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, "Das ist keine PDF-Datei")
        try:
            text = await asyncio.to_thread(pdf_text, data)
            st = oemag.parse(text)
        except (ValueError, RuntimeError) as e:
            raise HTTPException(422, str(e))
        except Exception:
            raise HTTPException(422, "Die PDF-Datei konnte nicht gelesen werden")
        new = await db.run(oemag.store, db, st)
        from urllib.parse import unquote
        await _archive(data, "oemag", _oemag_meta(st), unquote(request.headers.get("X-Filename") or "gutschrift.pdf"))
        return {"new": new, **st}

    @app.get("/api/economy/oemag", dependencies=[Depends(viewer)])
    async def economy_oemag_list():
        from . import oemag
        return await db.run(oemag.statements, db)

    @app.delete("/api/economy/oemag/{number}", dependencies=[Depends(admin)])
    async def economy_oemag_delete(number: str):
        from . import oemag
        if not await db.run(oemag.delete, db, number):
            raise HTTPException(404, "Gutschrift nicht gefunden")
        return {"ok": True}

    # ------------------------------------------------------------------ Belege (Rechnungen, Gutschriften) + Archiv
    async def _apply_estmk(periods_import: list, periods_export: list) -> dict:
        """Preise einer Stromrechnung als Tarife in die Wirtschaftlichkeit übernehmen."""
        from . import estmk
        eco = ems.cfg.economy.model_dump()
        eco["import_tariffs"] = estmk.merge(eco.get("import_tariffs") or [], periods_import, True)
        eco["export_tariffs"] = estmk.merge(eco.get("export_tariffs") or [], periods_export, False)
        model = type(ems.cfg.economy).model_validate(eco)
        await ems.set_settings("economy", model.model_dump())
        return {"import": len(periods_import), "export": len(periods_export)}

    def _doc_text(data: bytes) -> tuple[str, dict]:
        """PDF → (Art, Auswertung). Unterstützt: Stromrechnung Energie Steiermark, Gutschrift OeMAG."""
        from . import estmk, oemag
        from .eginvoice import pdf_text
        text = estmk.pdf_text(data)
        if estmk.is_estmk(text):
            return "estmk", estmk.parse(text)
        plain = pdf_text(data)
        if oemag.is_oemag(plain):
            st = oemag.parse(plain)
            return "oemag", st
        from . import nakpdf, ocr
        if nakpdf.is_nak(text) or nakpdf.is_nak(plain):
            return "nak", _nak_parse(text, plain)
        if ocr.is_scan(plain) and ocr.is_scan(text):         # eingescannt: nur NAKs per Texterkennung
            if not ocr.available():
                raise ValueError("Das PDF ist eingescannt, und die Texterkennung ist nicht installiert "
                                 "(Pakete tesseract-ocr, tesseract-ocr-deu, poppler-utils)")
            scan = ocr.pdf_text(data)
            if nakpdf.is_nak(scan):
                return "nak", {**_nak_parse(scan, scan), "ocr": "used"}
            raise ValueError("Das PDF ist eingescannt und wurde nicht als Netzanschlusskonzept erkannt – Rechnungen "
                             "bitte als Original-PDF einlesen")
        try:
            from .eginvoice import parse_invoices
            return "eeg", {"items": parse_invoices(plain)}
        except ValueError:
            pass
        raise ValueError("Beleg nicht erkannt – unterstützt werden Stromrechnungen der Energie Steiermark, "
                         "Gutschriften der OeMAG und Abrechnungen von Energiegemeinschaften")

    def _nak_parse(text: str, plain: str) -> dict:
        from . import nakpdf
        res = nakpdf.parse(text)
        alt = nakpdf.parse(plain)
        for part in ("values", "curves"):
            for k, v in alt[part].items():
                res[part].setdefault(k, v)
        res["issued"] = res["issued"] or alt["issued"]
        res["number"] = res["number"] or alt["number"]
        res["missing"] = [k for k in res["missing"] if k not in res["values"] and k not in res["curves"]]
        res["found"] = sorted(list(res["values"]) + list(res["curves"]))
        return res

    def _nak_meta(st: dict) -> dict:
        ev = "ev_max_kw" in st["values"]
        return {"number": st.get("number"), "title": "Netzanschlusskonzept" + (" Ladeeinrichtung" if ev else ""),
                "period_from": None, "period_to": None, "issued": st.get("issued"), "total_eur": None,
                "info": {"doc_type": "nak", "valid_until": st["values"].get("valid_until"),
                         "values": st["values"], "curves": st["curves"], "missing": st["missing"],
                         "ocr": st.get("ocr") == "used"}}

    async def _nak_apply(st: dict) -> dict:
        """Gelesene NAK-Werte übernehmen – nicht, wenn das NAK älter ist als das eingetragene."""
        from . import nakpdf
        cur = ems.cfg.nak
        vu = st["values"].get("valid_until")
        ev = "ev_max_kw" in st["values"]
        if not ev and cur.valid_until and vu and vu < cur.valid_until:
            return {"skipped": f"älter als das eingetragene NAK (gültig bis {cur.valid_until}) – nur abgelegt", "changed": []}
        res = st
        if ev:                                   # NAK der Wallbox: nur die Ladeleistung übernehmen
            res = {"values": {"ev_max_kw": st["values"]["ev_max_kw"]}, "curves": {}}
        new, changed = nakpdf.apply(cur.model_dump(), res)
        if changed:
            await ems.set_settings("nak", new)
        return {"changed": changed}

    def _eeg_meta(items: list[dict]) -> dict:
        from . import documents as docs
        return docs.eeg_meta(items)

    def _oemag_meta(st: dict) -> dict:
        lines = st["lines"]
        return {"number": st["number"], "title": "Jahresabrechnung" if st["kind"] == "annual" else "Monatsabrechnung",
                "period_from": min(x["from"] for x in lines), "period_to": max(x["to"] for x in lines),
                "issued": st.get("issued"), "total_eur": st.get("total_eur"),
                "info": {"kwh": round(sum(x["kwh"] for x in lines), 1), "ct": sorted({x["ct"] for x in lines})}}

    async def _archive(data: bytes, kind: str, meta: dict, name: str) -> tuple[int, bool]:
        from . import documents as docs
        return await db.run(docs.add, db, data, kind, meta, name)

    # ------------------------------------------------------------------ Netzbetreiber: Unterlagen und Formulare
    def _op_store() -> dict:
        try:
            return json.loads(ems.db.get_meta("operator_docs", "{}")) or {}
        except ValueError:
            return {}

    def _pdf_pages(data: bytes) -> list[str]:
        import logging
        from pypdf import PdfReader
        logging.getLogger("pypdf").setLevel(logging.ERROR)
        r = PdfReader(io.BytesIO(data))
        out = []
        for p in r.pages:
            try:
                out.append(p.extract_text(extraction_mode="layout") or "")
            except Exception:                               # z. B. Seite ohne Inhalt
                out.append("")
        return out

    async def _apply_area(area_id: int | None) -> list[str]:
        """Hüllkurve des Nahbereichs aus dem Konzept in die Einstellungen übernehmen."""
        from . import gridrules
        seasons = gridrules.envelope_for(_op_store().get("envelope"), area_id)
        if not seasons:
            return []
        env = ems.cfg.envelope.model_dump()
        env["seasons"] = {**env["seasons"], **seasons}
        await ems.set_settings("envelope", env)
        return [f"Hüllkurve Nahbereich {area_id}"]

    async def _operator_doc(data: bytes, name: str, title: str | None, issued: str | None) -> dict | None:
        """Unterlage des Netzbetreibers erkennen (Anschlussregeln, Hüllkurvenkonzept, Formular), auswerten, ablegen.
        None: Es ist ein Netzanschlusskonzept und wird als solches eingelesen."""
        import asyncio
        from . import documents as docs, forms, gridrules, nakpdf, ocr
        from .eginvoice import pdf_text as _plain
        pdf = data.startswith(b"%PDF")
        try:
            pages = await asyncio.to_thread(_pdf_pages, data) if pdf else []
        except Exception:
            raise HTTPException(422, "Die PDF-Datei konnte nicht gelesen werden")
        text = "\n".join(pages)
        store, out, res = _op_store(), {"kind": "plant"}, None
        if pdf and gridrules.is_envelope(text):
            dt, res = "envelope_concept", gridrules.parse_envelope(pages, name)
            out["envelope"] = {"date": res["date"], "areas": [{"id": a["id"], "name": a["name"]} for a in res["areas"]]}
        elif pdf and gridrules.is_rules(text):
            plain = await asyncio.to_thread(_plain, data)
            res = gridrules.parse_rules(plain, name)
            alt = gridrules.parse_rules(text, name)
            for part in ("limits", "curves"):
                for k, v in alt[part].items():
                    res[part].setdefault(k, v)
            res["wlv_stages"] = res["wlv_stages"] or alt["wlv_stages"]
            res["docs"] = sorted(set(res["docs"]) | set(alt["docs"]))
            res["found"] = sorted(list(res["limits"]) + list(res["curves"]))
            dt = "operator_rules"
            out["rules"] = {"date": res["date"], "found": res["found"], "differs": res["differs"]}
        elif await asyncio.to_thread(forms.is_form, data):
            dt = "form"
        else:
            if pdf and (nakpdf.is_nak(text) or
                        ocr.is_scan(text) and nakpdf.is_nak(await asyncio.to_thread(ocr.pdf_text, data))):
                return None
            dt = "other"
        dup = await db.run(docs.by_sha, db, docs.sha(data))
        nice = re.sub(r"\s+", " ", re.sub(r"[-_]+", " ", name.rsplit(".", 1)[0])).strip()
        nice = re.sub(r"^(Formular|Vorlage)\s+|\s+(leer|Vorlage)$", "", nice, flags=re.I).strip() or nice
        nice = re.sub(r"\bfuer\b", "für", re.sub(r"(?i)ausfuehr", lambda m: m[0][:3] + "führ", nice))
        meta = {"number": None, "title": (title or "").strip() or (
                    f"Formular: {nice}"[:200] if dt == "form" else docs.DOC_TYPES[dt]),
                "period_from": None, "period_to": None, "issued": issued or (res or {}).get("date"),
                "total_eur": None, "info": {"doc_type": dt}}
        did = dup["id"] if dup else (await db.run(docs.add, db, data, "plant", meta, name))[0]
        out.update(id=did, doc_type=dt, title=meta["title"], duplicate=bool(dup))
        changed = []
        if res is not None:
            key = "envelope" if dt == "envelope_concept" else "rules"
            store[key] = {**res, "doc_id": did, "filename": name}
            ems.db.set_meta("operator_docs", json.dumps(store))
            if res.get("operator") and not ems.cfg.operator.name:
                await ems.set_settings("operator", {**ems.cfg.operator.model_dump(), "name": res["operator"]})
                changed.append("Netzbetreiber")
            if key == "envelope" and ems.cfg.operator.area_id is not None:
                changed += await _apply_area(ems.cfg.operator.area_id)
        out["operator"] = ems.cfg.operator.name
        out["changed"] = changed
        return out

    @app.get("/api/operator", dependencies=[Depends(admin)])
    async def operator_status():
        from . import documents as docmod, gridrules
        st = _op_store()
        rules, env = st.get("rules"), st.get("envelope")
        lim = gridrules.limits_of(rules)
        pdocs = await db.run(docmod.plant_docs, db)
        return {
            "config": ems.cfg.operator.model_dump(),
            "rules": None if not rules else {
                k: rules.get(k) for k in ("date", "operator", "differs", "docs", "wlv_stages", "doc_id", "filename",
                                          "curves")},
            "limits": [{"key": k, "label": gridrules.LIMIT_LABELS[k][0], "unit": gridrules.LIMIT_LABELS[k][1],
                        "value": lim[k], "from_doc": k in ((rules or {}).get("limits") or {})} for k in gridrules.LIMIT_LABELS],
            "envelope": None if not env else {"date": env.get("date"), "doc_id": env.get("doc_id"),
                                              "filename": env.get("filename"), "months": env.get("months"),
                                              "areas": env.get("areas", [])},
            "forms": [{k: d.get(k) for k in ("id", "title", "doc_type", "filename", "added")}
                      for d in pdocs if d["doc_type"] in ("form", "form_filled")],
        }

    @app.post("/api/operator/envelope", dependencies=[Depends(admin)])
    async def operator_envelope(body: dict):
        """Nahbereichs-ID setzen und die Hüllkurve aus dem Konzept übernehmen."""
        aid = body.get("area_id")
        try:
            aid = None if aid in (None, "") else int(aid)
            await ems.set_settings("operator", {**ems.cfg.operator.model_dump(), "area_id": aid})
        except (ValueError, ValidationError) as exc:
            raise _err(exc)
        changed = await _apply_area(aid)
        if aid is not None and not changed:
            raise HTTPException(404, "Für diese Nahbereichs-ID enthält das Hüllkurvenkonzept keine Tabelle")
        return {"changed": changed}

    def _form_ctx():
        from . import forms
        return forms.context(ems.cfg, list(ems.ctrl.devices), next(iter(_protocols()), None))

    async def _own_doc(user: dict, did: int, level: str = "read") -> None:
        """Netzanschluss (NAK) sieht im gemeinsamen Archiv nur Anlagenunterlagen, keine Rechnungen."""
        from . import documents as docmod
        if permissions.can(user, "economy-documents", level):
            return
        r = await db.run(docmod.get, db, did)
        if not r or r["kind"] not in ("nak", "plant"):
            raise HTTPException(403, "Keine Berechtigung für diesen Beleg")

    async def _form_file(did: int) -> bytes:
        from . import documents as docmod
        f = await db.run(docmod.file, db, did)
        if not f:
            raise HTTPException(404, "Unterlage nicht gefunden")
        return f[0]

    @app.get("/api/forms/{did}")
    async def form_fields(did: int, user: dict = Depends(admin)):
        import asyncio
        from . import forms
        await _own_doc(user, did)
        data = await _form_file(did)
        try:
            return await asyncio.to_thread(forms.analyse, data, _form_ctx())
        except ValueError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/forms/{did}/fill")
    async def form_fill(did: int, body: FormFill, user: dict = Depends(admin)):
        """Formular mit den (geprüften) Werten füllen: herunterladen oder als ausgefülltes Formular ablegen."""
        import asyncio
        from urllib.parse import quote
        from . import documents as docmod, forms
        await _own_doc(user, did)
        data = await _form_file(did)
        src = await db.run(docmod.get, db, did)
        try:
            out, mime = await asyncio.to_thread(forms.fill, data, {k: str(v) for k, v in body.values.items()})
        except Exception as e:
            raise HTTPException(422, f"Formular konnte nicht ausgefüllt werden: {e}")
        base = (src or {}).get("filename") or f"formular-{did}"
        stem, ext = (base.rsplit(".", 1) + [""])[:2]
        fname = f"{stem}_ausgefuellt.{ext or ('xlsx' if mime != 'application/pdf' else 'pdf')}"
        if body.archive:
            title = ((src or {}).get("title") or "Formular").replace("(Vorlage)", "").replace("Vorlage", "").strip(" –")
            meta = {"number": None, "title": f"{title} (ausgefüllt)"[:200], "period_from": None, "period_to": None,
                    "issued": date.today().isoformat(), "total_eur": None, "info": {"doc_type": "form_filled", "source": did}}
            nid, _ = await db.run(docmod.add, db, out, "plant", meta, fname)
            return {"id": nid, "filename": fname}
        return Response(out, media_type=mime, headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}", "Cache-Control": "no-store"})

    @app.post("/api/documents")
    async def documents_upload(request: Request, apply: bool = True,
                               kind: Literal["auto", "nak", "plant", "operator"] = "auto", doc_type: str | None = None,
                               title: str | None = Query(None, max_length=200),
                               issued: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
                               user: dict = Depends(admin)):
        """Beleg (PDF im Body) auswerten, Werte übernehmen und im Archiv ablegen.
        kind=nak: Netzanschlusskonzept (Werte lesen, auch wenn nichts erkannt wird ablegen);
        kind=plant: Anlagenunterlage ohne Auswertung (PDF, JPG oder PNG), doc_type laut DOC_TYPES."""
        import asyncio
        from urllib.parse import unquote
        from . import documents as docs, oemag
        if kind == "auto" and not permissions.can(user, "economy-documents", "write"):
            raise HTTPException(403, "Keine Berechtigung: Belege dürfen Sie nicht einlesen")
        data = await request.body()
        name = unquote(request.headers.get("X-Filename") or "beleg.pdf")[:200] or "beleg.pdf"
        if not data or len(data) > 20_000_000:
            raise HTTPException(400, "Bitte eine Datei bis 20 MB senden")
        mime = docs.mime_of(data)
        if kind == "operator":
            if not mime or mime[1] not in (".pdf", ".xlsx"):
                raise HTTPException(400, "Bitte eine PDF- oder Excel-Datei (.xlsx) senden")
            res = await _operator_doc(data, name, title, issued)
            if res is not None:
                return res
            kind = "nak"                                     # NAK bei den Netzbetreiber-Unterlagen eingelesen
        if kind == "plant":
            if not mime or mime[1] == ".xlsx":
                raise HTTPException(400, "Bitte eine PDF-, JPG- oder PNG-Datei senden")
        elif not data.startswith(b"%PDF"):
            raise HTTPException(400, "Das ist keine PDF-Datei")
        if doc_type is not None and doc_type not in docs.DOC_TYPES:
            raise HTTPException(400, "Unbekannte Art der Unterlage")
        dup = await db.run(docs.by_sha, db, docs.sha(data))
        dup_res = dup and {"duplicate": True, "id": dup["id"], "kind": dup["kind"], "number": dup["number"],
                           "period_from": dup["period_from"], "period_to": dup["period_to"], "title": dup["title"]}
        # NAK, das früher ohne Werte abgelegt wurde (z. B. eingescannt): noch einmal lesen
        old_info = json.loads(dup["info"] or "{}") if dup else {}
        reread = bool(dup) and kind != "plant" and not old_info.get("values") and (
            dup["kind"] == "nak" or dup["kind"] == "plant" and old_info.get("doc_type") in ("nak", "other"))
        if dup and not reread:
            return dup_res
        if kind == "plant":
            dt = doc_type or "other"
            meta = {"number": None, "title": (title or "").strip() or docs.DOC_TYPES[dt], "period_from": None,
                    "period_to": None, "issued": issued, "total_eur": None, "info": {"doc_type": dt}}
            did, _ = await db.run(docs.add, db, data, "plant", meta, name)
            return {"kind": "plant", "id": did, "title": meta["title"], "doc_type": dt, "issued": issued}
        try:
            if kind == "nak":
                from . import estmk, ocr
                from .eginvoice import pdf_text as _plain
                try:
                    t1, t2 = await asyncio.to_thread(lambda: (estmk.pdf_text(data), _plain(data)))
                except Exception:
                    t1 = t2 = ""
                state = None
                if ocr.is_scan(t1) and ocr.is_scan(t2):      # eingescannt: Texterkennung
                    state = "used" if ocr.available() else "unavailable"
                    t1 = t2 = await asyncio.to_thread(ocr.pdf_text, data)
                kind, st = "nak", {**_nak_parse(t1, t2), "ocr": state}
            else:
                kind, st = await asyncio.to_thread(_doc_text, data)
                if dup and kind != "nak":
                    return dup_res
        except (ValueError, RuntimeError) as e:
            if dup:
                return dup_res
            raise HTTPException(422, str(e))
        except Exception:
            raise HTTPException(422, "Die PDF-Datei konnte nicht gelesen werden")
        out: dict = {"kind": kind, "number": st.get("number")}
        if kind == "nak":
            meta = _nak_meta(st)
            if issued:
                meta["issued"] = issued
            if title:
                meta["title"] = title.strip()
            if doc_type:
                meta["info"]["doc_type"] = doc_type
            out["found"], out["missing"], out["ocr"] = st["found"], st["missing"], st.get("ocr")
            out["values"], out["curves"] = st["values"], st["curves"]
            if apply and st["found"]:
                out["applied"] = await _nak_apply(st)
        elif kind == "estmk":
            meta = {k: st[k] for k in ("number", "title", "period_from", "period_to", "issued", "total_eur")}
            meta["info"] = {k: st[k] for k in ("import", "export", "costs", "fixed")}
            if apply and (st["import"] or st["export"]):
                out["applied"] = await _apply_estmk(st["import"], st["export"])
        elif kind == "eeg":
            from .eginvoice import merge_community
            meta = _eeg_meta(st["items"])
            out["number"] = meta["number"]
            if apply:
                comms = [c.model_dump() for c in ems.cfg.economy.communities]
                names = set()
                for inv in st["items"]:
                    comms, nm = merge_community(comms, inv)
                    names.add(nm)
                eco = {**ems.cfg.economy.model_dump(), "communities": comms}
                await ems.set_settings("economy", type(ems.cfg.economy).model_validate(eco).model_dump())
                out["applied"] = {"community": ", ".join(sorted(names)), "months": len(st["items"])}
        else:
            meta = _oemag_meta(st)
            if apply:
                out["applied"] = {"new": await db.run(oemag.store, db, st)}
        if dup:                                              # erneut gelesen: Eintrag im Archiv ergänzen
            if st.get("found"):
                await db.run(docs.reinterpret, db, dup["id"], kind, meta)
            out["reread"] = True
        did, replaced = (dup["id"], False) if dup else await db.run(docs.add, db, data, kind, meta, name)
        return {**out, "id": did, "replaced": replaced, **{k: v for k, v in meta.items() if k != "info"},
                "info": meta["info"]}

    @app.get("/api/economy/loadprofile", dependencies=[Depends(viewer)])
    async def loadprofile(start: str, end: str, kind: str = "import", info: bool = False):
        """Lastprofil je Viertelstunde für den Tarifkalkulator der E-Control (CSV), mit info nur die Kennzahlen."""
        from datetime import date as _date
        from . import loadprofile as lp
        try:
            a, b = _date.fromisoformat(start), _date.fromisoformat(end)
        except ValueError:
            raise HTTPException(400, "Zeitraum als JJJJ-MM-TT angeben")
        g = ems.gridfees
        hourly = g._hourly_fn("site:grid_import") if kind == "import" else g._home_hourly
        try:
            rows, st = await db.run(lp.build, db, ems.cfg.site.timezone, a, b, kind, hourly)
        except ValueError as e:
            raise HTTPException(422, str(e))
        if info:
            return st
        name = f"Lastprofil_{st['name'].split(' ')[0]}_{a.isoformat()}_bis_{b.isoformat()}.csv"
        return Response(lp.csv_bytes(rows), media_type="text/csv; charset=iso-8859-1",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.get("/api/documents/fixed", dependencies=[Depends(admin)])
    async def documents_fixed():
        """Fixgebühren laut archivierten Stromrechnungen je Jahr und Position."""
        from . import documents as docs
        return await db.run(docs.fixed_costs, db)

    @app.get("/api/documents", dependencies=[Depends(admin)])
    async def documents_list():
        from . import documents as docs
        return await db.run(docs.listing, db)

    @app.get("/api/documents/{did}/file")
    async def documents_file(did: int, download: bool = False, user: dict = Depends(admin)):
        from urllib.parse import quote
        from . import documents as docs
        await _own_doc(user, did)
        f = await db.run(docs.file, db, did)
        if not f:
            raise HTTPException(404, "Beleg nicht gefunden")
        data, name = f
        disp = "attachment" if download else "inline"
        return Response(data, media_type=(docs.mime_of(data) or ("application/pdf",))[0],
                        headers={"Content-Disposition": f"{disp}; filename*=UTF-8''{quote(name)}",
                                 "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.patch("/api/documents/{did}", dependencies=[Depends(admin)])
    async def documents_patch(did: int, body: DocMeta):
        """Titel, Datum und Art einer Anlagenunterlage bzw. eines NAK ändern."""
        from . import documents as docs
        r = await db.run(docs.get, db, did)
        if not r:
            raise HTTPException(404, "Beleg nicht gefunden")
        if r["kind"] not in ("nak", "plant"):
            raise HTTPException(400, "Nur Anlagenunterlagen können so geändert werden")
        if body.doc_type is not None and body.doc_type not in docs.DOC_TYPES:
            raise HTTPException(400, "Unbekannte Art der Unterlage")
        await db.run(docs.update_meta, db, did, body.title, body.issued, body.doc_type)
        return await db.run(docs.get, db, did)

    @app.get("/api/documents/zip", dependencies=[Depends(admin)])
    async def documents_zip(ids: str | None = None, name: str = "Belege"):
        """Belege als ZIP (Jahr/Gruppe/…); ids = kommagetrennte Auswahl, ohne: alle."""
        import re as _re
        from urllib.parse import quote
        from . import documents as docs
        sel = None
        if ids:
            try:
                sel = [int(x) for x in ids.split(",") if x.strip()]
            except ValueError:
                raise HTTPException(400, "ids: Zahlen mit Komma getrennt")
        data, n = await db.run(docs.zip_bytes, db, sel)
        if not n:
            raise HTTPException(404, "Keine Belege ausgewählt")
        fn = (_re.sub(r"[^\w.\- ]+", "_", name).strip() or "Belege")[:80] + ".zip"
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fn)}",
                                 "Cache-Control": "no-store"})

    @app.post("/api/documents/apply", dependencies=[Depends(admin)])
    async def documents_apply_all():
        """Alle archivierten Stromrechnungen neu auswerten und erneut als Tarife übernehmen (nach Zeitraum, spätere
        gewinnen) – so bekommen auch früher abgelegte Rechnungen die aktuelle Auswertung (z. B. Fixgebühren)."""
        import asyncio
        from . import documents as docs, estmk

        def reparse(did: int) -> dict | None:
            f = docs.file(db, did)
            try:
                return estmk.parse(estmk.pdf_text(f[0])) if f else None
            except Exception:                                  # noqa: BLE001 – alte Auswertung behalten
                return None
        for r in [r for r in await db.run(docs.listing, db) if r["kind"] == "estmk"]:
            st = await asyncio.to_thread(reparse, r["id"])
            if st:
                await db.run(docs.set_info, db, r["id"], {k: st[k] for k in ("import", "export", "costs", "fixed")})
        rows = [r for r in await db.run(docs.listing, db) if r["kind"] == "estmk"]
        rows.sort(key=lambda r: (r["period_from"] or "", r["issued"] or ""))
        imp = exp = 0
        for r in rows:
            i, e = r["info"].get("import") or [], r["info"].get("export") or []
            if i or e:
                res = await _apply_estmk(i, e)
                imp += res["import"]
                exp += res["export"]
        return {"documents": len(rows), "import": imp, "export": exp}

    @app.delete("/api/documents/{did}")
    async def documents_delete(did: int, undo: bool = True, user: dict = Depends(admin)):
        """Beleg aus dem Archiv löschen; mit undo auch die übernommenen Werte (Tarife bzw. Gutschrift)."""
        from . import documents as docs, estmk, oemag
        await _own_doc(user, did, "write")
        r = await db.run(docs.get, db, did)
        if not r:
            raise HTTPException(404, "Beleg nicht gefunden")
        if undo and r["kind"] == "oemag" and r["number"]:
            await db.run(oemag.delete, db, r["number"])
        if undo and r["kind"] == "eeg":
            from .eginvoice import _norm
            comms = [c.model_dump() for c in ems.cfg.economy.communities]
            for it in r["info"].get("items") or []:
                for c in comms:
                    if _norm(c["name"]) != _norm(r["info"].get("community")) and not (
                            it.get("number") and any(it["number"] in (m.get("refs") or []) for m in c["months"])):
                        continue
                    keep = []
                    for m in c["months"]:
                        if m["month"] == it["month"]:
                            if it["direction"] == "export":
                                m.update(export_kwh=0.0, export_free_kwh=0.0, export_eur=None)
                            else:
                                m.update(import_kwh=0.0, import_eur=None)
                            m["refs"] = [x for x in m.get("refs") or [] if x != it.get("number")]
                            if not (m["export_kwh"] or m["import_kwh"] or m.get("export_eur") is not None
                                    or m.get("import_eur") is not None):
                                continue
                        keep.append(m)
                    c["months"] = keep
            eco = {**ems.cfg.economy.model_dump(), "communities": comms}
            await ems.set_settings("economy", type(ems.cfg.economy).model_validate(eco).model_dump())
        if undo and r["kind"] == "estmk":
            eco = ems.cfg.economy.model_dump()
            mine = lambda p: p.get("label") == estmk.LABEL
            for field, key in (("import_tariffs", "import"), ("export_tariffs", "export")):
                ps = r["info"].get(key) or []
                if ps:
                    eco[field] = estmk.cut(eco.get(field) or [], ps[0]["from_date"], ps[-1]["to_date"], mine)
            await ems.set_settings("economy", type(ems.cfg.economy).model_validate(eco).model_dump())
        await db.run(docs.delete, db, did)
        return {"ok": True}

    # ------------------------------------------------------------------ Strompreise
    @app.get("/api/prices", dependencies=[Depends(viewer)])
    async def get_prices():
        return ems.prices.to_dict()

    @app.post("/api/prices/check", dependencies=[Depends(admin)])
    async def check_prices(body: dict | None = None):
        """Quelle jetzt prüfen. Mit body.source: Probelauf mit ungespeicherten Einstellungen (nichts speichern)."""
        from .config import PriceSource
        from .prices import PriceError, extract_series
        if body and body.get("source"):
            try:
                src = PriceSource.model_validate(body["source"])
            except ValidationError as exc:
                raise _err(exc)
            if src.source != "url":
                return {"ok": True, "ct": src.fixed_ct if src.source == "fixed" else None,
                        "snippet": "Probe nur für Links"}
            try:
                async with ems.prices.client_factory() as c:
                    r = await c.get(src.url)
                    r.raise_for_status()
                ct, snippet, series = extract_series(r.text, src, tz=ems.cfg.site.timezone)
                return {"ok": True, "ct": ct, "snippet": snippet, "series": series}
            except (PriceError, httpx.HTTPError) as exc:
                return {"ok": False, "error": str(exc)}
        return {k: await ems.prices.check(k) for k in ("grid_import", "grid_export")}

    @app.post("/api/prices/candidates", dependencies=[Depends(admin)])
    async def price_candidates(body: dict):
        """Alle Preise auf einer Tarifseite auflisten, damit der Anwender den richtigen Tarif auswählt."""
        from .prices import candidates
        url = str(body.get("url") or "")
        if not url.startswith(("http://", "https://")):
            raise HTTPException(422, "Link muss mit http:// oder https:// beginnen")
        try:
            async with ems.prices.client_factory() as c:
                r = await c.get(url)
                r.raise_for_status()
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Seite nicht abrufbar: {exc}", "candidates": []}
        found = candidates(r.text)
        hint = None if found else ("Keine Preise in ct/kWh oder €/kWh im Seitentext gefunden. Lädt die Seite ihre "
                                   "Preise erst per JavaScript nach, bitte den Link zur Preis-PDF/-Tabelle oder "
                                   "die JSON-Adresse verwenden.")
        return {"ok": True, "candidates": found[:200], "hint": hint}

    @app.put("/api/prices/entries", dependencies=[Depends(admin)])
    async def put_price_entry(body: dict):
        """Preis manuell ab einem Tag eintragen (z. B. Rechnung nachtragen)."""
        key = body.get("key")
        if key not in ("grid_import", "grid_export"):
            raise HTTPException(422, "key muss grid_import oder grid_export sein")
        try:
            day = datetime.fromisoformat(str(body["day"])).replace(tzinfo=ZoneInfo(ems.cfg.site.timezone))
            ct = float(body["ct"])
        except (KeyError, ValueError, TypeError):
            raise HTTPException(422, "day (JJJJ-MM-TT) und ct (Zahl) angeben")
        ems.prices.db.execute("INSERT OR REPLACE INTO prices(key, ts, ct, source) VALUES(?,?,?,?)",
                              (key, int(day.timestamp()), round(ct, 4), "manuell"))
        ems.prices._reload()
        return {"ok": True}

    @app.delete("/api/prices/entries/{key}/{ts}", dependencies=[Depends(admin)])
    async def delete_price_entry(key: str, ts: int):
        ems.prices.delete(key, ts)
        return {"ok": True}

    # ------------------------------------------------------------------ Netzentgelte (SNE-G-V ab 2027)
    def _low_now() -> bool:
        from .gridfees import low_tariff
        tf = ems.gridfees.tariff(datetime.now(ZoneInfo(ems.cfg.site.timezone)).date())
        return bool(tf and tf["snap"] and low_tariff(datetime.now(ZoneInfo(ems.cfg.site.timezone)), tf["windows"]))

    def _gridfee_view() -> dict:
        from .gridfees import area_from_postcode
        g, cfg = ems.gridfees, ems.cfg.grid_fees
        t = g.table
        today = datetime.now(ZoneInfo(ems.cfg.site.timezone)).date()
        day = today
        area = t["areas"].get(cfg.area or "")
        q = ems.ctrl.quarter
        nf = g.new_from(cfg)
        return {"config": cfg.model_dump(), "areas": g.areas(), "table": {k: t.get(k) for k in (
                    "version", "status", "source", "valid_from", "threshold_kw", "min_kw", "snap", "winap")},
                "area": area, "detected": area_from_postcode(cfg.postcode)[0] if cfg.postcode else None,
                "tariff": g.tariff(day, cfg), "tariff_day": day.isoformat(),
                "new_from": nf.isoformat() if nf else None,
                "planned_new_from": (date.fromisoformat(area["transition_end"]) + timedelta(days=1)).isoformat()
                if area and area.get("transition_end") else None,
                "quarter": q.status(ems.ctrl.site.get("grid_power")),
                "checked": g.checked, "error": g.error, "kwh_now": g.kwh_ct(time.time()),
                "kwh_now_low": _low_now(), "auto_included": g.auto_included(),
                "address": ems.cfg.forecast.address}

    @app.get("/api/gridfees", dependencies=[Depends(viewer)])
    def gridfees_get():
        return _gridfee_view()

    @app.post("/api/gridfees/detect", dependencies=[Depends(admin)])
    async def gridfees_detect(body: dict):
        """Netzbereich aus Adresse bzw. Postleitzahl ermitteln (ohne Adresse: Adresse der PV-Prognose)."""
        from .gridfees import area_from_postcode, postcode_from_address
        text = str(body.get("address") or ems.cfg.forecast.address or "")
        plz = postcode_from_address(text)
        if plz is None and len(text.strip()) >= 3:
            try:      # Adresse ohne Postleitzahl: über die Adresssuche ergänzen
                hits = await ems.forecast.geocode(text)
                plz = next((p for p in (postcode_from_address(h["name"]) for h in hits) if p), None)
            except Exception:
                plz = None
        if plz is None:
            raise HTTPException(400, "Keine Postleitzahl gefunden – Adresse mit Postleitzahl eingeben")
        area, hint = area_from_postcode(plz)
        if area is None:
            raise HTTPException(400, hint)
        name = ems.gridfees.table["areas"][area]["name"]
        return {"postcode": plz, "area": area, "area_name": name, "hint": hint}

    @app.post("/api/gridfees/refresh", dependencies=[Depends(admin)])
    async def gridfees_refresh():
        r = await ems.gridfees.refresh()
        return {**r, **_gridfee_view()}

    @app.get("/api/peak", dependencies=[Depends(admin)])
    async def peak_get():
        """Vorlage „Netzspitze 2027“: Voraussetzungen, Ersparnis und Reserve aus den gemessenen Viertelstunden."""
        from . import peakplan
        await ems.recorder.save()
        return {"checks": peakplan.checks(ems), **await db.read(peakplan.report, ems, db)}

    @app.get("/api/peak/history", dependencies=[Depends(admin)])
    async def peak_history(month: str | None = Query(None, pattern=r"^20\d\d-(0[1-9]|1[0-2])$")):
        """Übersicht der Netzspitzen: je Monat, mit month=JJJJ-MM je Tag und die höchsten Viertelstunden."""
        from . import peakplan
        return await (db.read(peakplan.day_peaks, ems, db, month) if month else db.read(peakplan.month_peaks, ems, db))

    @app.get("/api/gridfees/months", dependencies=[Depends(viewer)])
    async def gridfees_months(months: int = Query(13, ge=1, le=60)):
        await ems.recorder.save()
        tz = ZoneInfo(ems.cfg.site.timezone)
        today = datetime.now(tz).date()
        first = today.replace(day=1)
        for _ in range(months - 1):
            first = (first - timedelta(days=1)).replace(day=1)
        q = ems.ctrl.quarter
        live = (q.month_peak_kw, q.month_peak_ts) if q.month_peak_kw else None
        rows = await db.read(ems.gridfees.months, first, today, live)
        return {"months": list(reversed(rows)), "estimate": None}

    # ------------------------------------------------------------------ historische Daten importieren (Solar.web …)
    def _device_import_keys() -> dict[str, str]:
        """Verbrauch einzelner Geräte als Importziel: Schlüssel → Name."""
        from .costcenters import candidates
        return {f"dev:{d['series_id']}:{'import' if d['kind'] == 'meter' else 'in'}": d["name"] or d["series_id"]
                for d in candidates(db, _device_kinds()) if not d["deleted"]}

    @app.post("/api/history/import/preview", dependencies=[Depends(admin)])
    async def history_import_preview(request: Request):
        import secrets
        from . import history_import as hi
        data = await request.body()
        from urllib.parse import unquote
        name = unquote(request.headers.get("X-Filename") or "Import")[:120] or "Import"
        try:
            info = await db.run(lambda: hi.analyse(hi.read_rows(data)))
        except (ValueError, KeyError, IndexError) as exc:
            raise HTTPException(422, f"Datei nicht lesbar: {exc}")
        token = secrets.token_urlsafe(12)
        ems._history_import = {"token": token, "info": info, "name": name, "ts": time.time()}
        tz = ZoneInfo(ems.cfg.site.timezone)
        a = datetime.fromisoformat(info["start"]).replace(tzinfo=tz).timestamp()
        b = datetime.fromisoformat(info["end_excl"]).replace(tzinfo=tz).timestamp()
        own = db.one("SELECT count(DISTINCT bucket) AS n FROM energy WHERE key IN ('site:grid_import','site:pv') "
                     "AND bucket>=? AND bucket<?", (int(a), int(b)))["n"]
        comms = [{"name": c.name, "kind": c.kind, "meter_ids": c.meter_ids} for c in ems.cfg.economy.communities]
        return {"token": token, "name": name, "keys": {**hi.KEYS, **hi.PRICE_KEYS}, "units": hi.UNITS,
                "device_keys": _device_import_keys(), "counter_units": list(hi.COUNTER_UNITS),
                "price_keys": list(hi.PRICE_KEYS), "price_units": hi.PRICE_UNITS, "own_hours": own,
                "communities": comms, **hi.public(info)}

    @app.post("/api/history/import", dependencies=[Depends(admin)])
    async def history_import_apply(body: dict):
        from . import history_import as hi
        st = getattr(ems, "_history_import", None)
        if not st or st["token"] != body.get("token") or time.time() - st["ts"] > 3600:
            raise HTTPException(409, "Datei bitte erneut auswählen")
        mapping, prices = {}, {}
        dev_keys = _device_import_keys()
        for c in body.get("columns") or []:
            if c.get("unit") in hi.COUNTER_UNITS and c.get("key") and c["key"] not in dev_keys:
                raise HTTPException(400, "Zählerstände lassen sich nur dem Verbrauch eines Geräts zuordnen")
            if c.get("key") in dev_keys and c.get("unit") in (*hi.UNITS, *hi.COUNTER_UNITS):
                mapping[int(c["index"])] = {"key": c["key"], "unit": c["unit"]}
                continue
            if c.get("key") in hi.KEYS and c.get("unit") in hi.UNITS:
                mapping[int(c["index"])] = {"key": c["key"], "unit": c["unit"]}
            elif c.get("key") in hi.PRICE_KEYS and c.get("unit") in hi.PRICE_UNITS:
                prices[int(c["index"])] = {"key": c["key"], "unit": c["unit"]}
        if len({m["key"] for m in (*mapping.values(), *prices.values())}) != len(mapping) + len(prices):
            raise HTTPException(400, "Jede Größe nur einer Spalte zuordnen")
        info = st["info"]
        shares = {c["index"]: c for c in info["columns"] if c.get("community_id")}
        assign = []
        for a in body.get("communities") or []:
            col = shares.get(a.get("index"))
            name = str(a.get("community") or "").strip()[:100]
            if col is None or not name:
                continue
            months, first = hi.community_months(info, col["index"], col.get("unit") or "kWh")
            assign.append({"community": name, "new": bool(a.get("new")), "community_id": col["community_id"],
                           "direction": col["direction"], "months": months, "first": first})
        if not mapping and not assign and not prices:
            raise HTTPException(400, "Keine Spalte zugeordnet")
        res: dict = {"energy": 0, "skipped": 0, "keys": {}}
        eco, cst, tst = None, None, None
        try:
            # Einstellungen (Gemeinschaften, Tarife) erst prüfen, damit ein Fehler nichts halb importiert
            changes: dict = {}
            if assign:
                tz = ZoneInfo(ems.cfg.site.timezone)
                comms, cst = hi.merge_communities([c.model_dump() for c in ems.cfg.economy.communities], assign,
                                                  datetime.now(tz).date(), bool(body.get("community_overwrite")))
                changes["communities"] = comms
            if prices:
                label = f"Import: {st['name']}"[:100]
                tst = {"import": 0, "export": 0, "replaced": 0, "label": label}
                for key, periods in hi.price_periods(info, prices).items():
                    field = "import_tariffs" if key == "price_import" else "export_tariffs"
                    plans, n, removed = hi.merge_tariffs(
                        [p.model_dump() for p in getattr(ems.cfg.economy, field)], periods, label,
                        key == "price_import" and bool(body.get("grid_included")))
                    changes[field] = plans
                    tst["import" if key == "price_import" else "export"] = n
                    tst["replaced"] += removed
            if changes:
                eco = type(ems.cfg.economy).model_validate({**ems.cfg.economy.model_dump(), **changes})
            if mapping:
                res = await db.run(hi.apply, db, info, mapping, ems.cfg.site.timezone, st["name"],
                                   bool(body.get("replace")), bool(body.get("end_stamp")))
            if eco is not None:
                await ems.set_settings("economy", eco.model_dump())
                if cst is not None:
                    res["communities"] = cst
                if tst is not None:
                    res["tariffs"] = tst
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, str(exc))
        ems._history_import = None
        parts = []
        if mapping:
            parts.append(f"{res['energy']} Stundenwerte, {res['skipped']} schon vorhanden und beibehalten")
        if tst is not None:
            parts.append(f"Tarife: {tst['import']} Bezug, {tst['export']} Einspeisung")
        if cst is not None:
            parts.append(f"Energiegemeinschaften: {cst['months']} Monate neu, {cst['updated']} aktualisiert, "
                         f"{cst['skipped']} aus Portal/Abrechnung beibehalten")
        msg = f"{st['name']}: " + "; ".join(parts)
        ems.alerts.event("info", "Historische Daten importiert", msg, notify=False)
        return res

    @app.get("/api/history/imports", dependencies=[Depends(viewer)])
    async def history_imports():
        from . import history_import as hi
        return await db.run(hi.list_imports, db)

    @app.delete("/api/history/imports/{iid}", dependencies=[Depends(admin)])
    async def history_import_undo(iid: int):
        from . import history_import as hi
        try:
            n = await db.run(hi.undo, db, iid)
        except KeyError:
            raise HTTPException(404, "Import nicht gefunden")
        return {"ok": True, "rows": n}

    # ------------------------------------------------------------------ InfluxDB 2.x (z. B. ioBroker) importieren
    def _influx_state():
        from . import influx_import as ix
        job = getattr(ems, "_influx_job", None) or {}
        return {"config": ix.public_cfg(ix.load_cfg(db)), "roles": {k: {"name": v[0], "kind": v[1], "units": v[2]}
                for k, v in ix.ROLES.items()}, "job": {k: v for k, v in job.items() if k != "task"}}

    @app.get("/api/history/influx", dependencies=[Depends(admin)])
    def influx_get():
        return _influx_state()

    @app.put("/api/history/influx/connections", dependencies=[Depends(admin)])
    async def influx_conn_put(body: dict):
        """Verbindung anlegen/ändern (Token wird nie zurückgegeben; leer = behalten); die Verbindung wird geprüft."""
        from . import influx_import as ix
        cfg = ix.load_cfg(db)
        cur = ix.upsert_conn(cfg, body)
        try:
            cur["buckets"] = len(await ix.InfluxClient(cur).buckets())
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        db.set_meta(ix.META_KEY, json.dumps(cfg))
        return {**_influx_state(), "saved": cur["id"]}

    @app.delete("/api/history/influx/connections/{cid}", dependencies=[Depends(admin)])
    def influx_conn_delete(cid: str):
        from . import influx_import as ix
        cfg = ix.load_cfg(db)
        cfg["connections"] = [c for c in cfg["connections"] if c["id"] != cid]
        cfg["mapping"] = [m for m in cfg["mapping"] if m.get("conn") != cid]
        db.set_meta(ix.META_KEY, json.dumps(cfg))
        return _influx_state()

    @app.put("/api/history/influx/mapping", dependencies=[Depends(admin)])
    def influx_mapping_put(body: dict):
        from . import influx_import as ix
        cfg = ix.load_cfg(db)
        cfg["mapping"] = ix.clean_mapping(body.get("mapping"), cfg["connections"])
        db.set_meta(ix.META_KEY, json.dumps(cfg))
        return _influx_state()

    async def _influx_call(conn: str, fn):
        from . import influx_import as ix
        try:
            return await fn(ix.InfluxClient(ix.conn_of(ix.load_cfg(db), conn)))
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/history/influx/buckets", dependencies=[Depends(admin)])
    async def influx_buckets(conn: str):
        return await _influx_call(conn, lambda c: c.buckets())

    @app.get("/api/history/influx/measurements", dependencies=[Depends(admin)])
    async def influx_measurements(conn: str, bucket: str):
        return await _influx_call(conn, lambda c: c.measurements(bucket))

    @app.get("/api/history/influx/info", dependencies=[Depends(admin)])
    async def influx_info(conn: str, bucket: str, measurement: str):
        return await _influx_call(conn, lambda c: c.info(bucket, measurement))

    @app.post("/api/history/influx/run", dependencies=[Depends(admin)])
    async def influx_run(body: dict):
        """Import im Hintergrund starten; Fortschritt über GET /api/history/influx (job)."""
        import asyncio
        from . import history_import as hi
        from . import influx_import as ix
        job = getattr(ems, "_influx_job", None)
        if job and job.get("running"):
            raise HTTPException(409, "Ein InfluxDB-Import läuft bereits")
        cfg = ix.load_cfg(db)
        if not cfg["mapping"]:
            raise HTTPException(400, "Zuerst Datenpunkte zuordnen und speichern")
        tz = ZoneInfo(ems.cfg.site.timezone)
        try:
            a = datetime.fromisoformat(str(body.get("start"))[:10]).replace(tzinfo=tz).timestamp()
            b = datetime.fromisoformat(str(body.get("end"))[:10]).replace(tzinfo=tz).timestamp() + 86400
        except ValueError:
            raise HTTPException(400, "Zeitraum im Format JJJJ-MM-TT angeben")
        b = min(b, time.time())
        if b <= a:
            raise HTTPException(400, "„bis“ muss nach „von“ liegen")
        try:
            clients = {c["id"]: ix.InfluxClient(c) for c in cfg["connections"]
                       if any(m["conn"] == c["id"] for m in cfg["mapping"])}
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        replace = bool(body.get("replace"))
        job = ems._influx_job = {"running": True, "done": 0, "total": 0, "current": "", "started": time.time(),
                                 "result": None, "error": None}

        def progress(done, total, cur):
            job.update(done=done, total=total, current=cur)

        async def work():
            try:
                hours, fine = await ix.collect(clients, cfg["mapping"], a, b, progress)
                if not hours and not fine:
                    raise ValueError("Im gewählten Zeitraum keine Werte gefunden")
                names = {c["id"]: c["name"] for c in cfg["connections"]}
                srcs = sorted({f"{names.get(m['conn'], '?')}/{m['bucket']}" for m in cfg["mapping"]})
                name = "InfluxDB " + ", ".join(srcs)[:180]
                meta = {"start": datetime.fromtimestamp(a, tz).isoformat(timespec="minutes")[:16],
                        "end": datetime.fromtimestamp(b, tz).isoformat(timespec="minutes")[:16], "interval_s": ix.SLOT,
                        "source": "influx"}
                res = await db.run(hi.write_import, db, hours, fine, name, meta, replace, None, True)
                job["result"] = {k: res[k] for k in ("id", "energy", "skipped", "series", "keys", "skipped_keys",
                                                     "estimates")}
                ems.alerts.event("info", "Historische Daten aus InfluxDB importiert",
                                 f"{res['energy']} Stundenwerte, {res['series']} Verlaufswerte", notify=False)
            except ValueError as exc:
                job["error"] = str(exc)
            except Exception as exc:                       # noqa: BLE001
                job["error"] = f"Import fehlgeschlagen: {exc}"
            finally:
                job["running"] = False

        job["task"] = asyncio.create_task(work())
        return _influx_state()

    @app.get("/api/history/daily", dependencies=[Depends(viewer)])
    def history_daily(key: str, days: int = Query(31, ge=1, le=800)):
        """Minimum und Maximum je Tag (Ortszeit der Anlage), neueste zuerst."""
        try:
            tz = ZoneInfo(ems.cfg.site.timezone)
        except Exception:
            tz = None
        today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        start = (today - timedelta(days=days - 1)).timestamp()
        rows = db.query("SELECT ts, min, max FROM series WHERE key=? AND ts>=? ORDER BY ts", (key, int(start)))
        cur = ems.recorder.current([key]).get(key)
        if cur:
            rows.append({"ts": cur[0], "min": cur[2], "max": cur[3]})
        out: dict[str, dict] = {}
        for r in rows:
            if r["min"] is None or r["max"] is None:
                continue
            day = datetime.fromtimestamp(r["ts"], tz).date().isoformat()
            o = out.setdefault(day, {"date": day, "min": r["min"], "min_ts": r["ts"], "max": r["max"], "max_ts": r["ts"]})
            if r["min"] < o["min"]:
                o["min"], o["min_ts"] = r["min"], r["ts"]
            if r["max"] > o["max"]:
                o["max"], o["max_ts"] = r["max"], r["ts"]
        return sorted(out.values(), key=lambda o: o["date"], reverse=True)

    @app.get("/api/history", dependencies=[Depends(viewer)])
    async def get_history(keys: str = Query(..., description="Kommagetrennte Schlüssel"),
                          start: str | None = None, end: str | None = None):
        s, e = _range(start, end)
        klist = [k for k in keys.split(",") if k][:20]
        res = await db.read(history, db, klist, s, e)
        fine = ems.recorder.fine(klist, s, e) if e - s <= 12 * 3600 else None
        if fine is not None:
            # kurze Zeiträume: 30-s-Werte aus dem Speicher, davor (z. B. nach Neustart) 5-Minuten-Werte
            for k, rows in fine.items():
                ser = res["series"][k]
                first = rows[0][0] if rows else e
                keep = [i for i, t in enumerate(ser["t"]) if t + 300 <= first]
                for name, idx in (("t", 0), ("avg", 1), ("min", 2), ("max", 3)):
                    ser[name] = [ser[name][i] for i in keep] + [r[idx] for r in rows]
            res["step"] = 30
            return res
        if res["step"] == 300:     # laufendes 5-Minuten-Intervall ergänzen
            for k, (ts, avg, mn, mx) in ems.recorder.current(klist).items():
                ser = res["series"][k]
                if s <= ts < e and (not ser["t"] or ser["t"][-1] < ts):
                    ser["t"].append(ts); ser["avg"].append(avg); ser["min"].append(mn); ser["max"].append(mx)
        return res

    @app.get("/api/series", dependencies=[Depends(viewer)])
    def series_keys():
        """Verfügbare Verläufe mit Beschriftung (auch von gelöschten Geräten)."""
        names = db.series_names()
        # neue Geräte stehen bis zum ersten abgeschlossenen Intervall nur im Arbeitsspeicher
        keys = set(db.keys("series")) | set(list(ems.recorder._acc))
        out = []
        for k in keys:
            if k.startswith("dev:"):
                _, sid, rest = k.split(":", 2)
                info = names.get(sid, {"name": sid, "deleted": True})
                metric = rest[2:] if rest.startswith("m:") else rest
                out.append({"key": k, "device": info["name"], "deleted": info.get("deleted", False),
                            "metric": metric})
            else:
                out.append({"key": k, "device": "Anlage", "deleted": False, "metric": k[5:]})
        return sorted(out, key=lambda x: (x["device"] != "Anlage", x["deleted"], x["device"], x["metric"]))

    # ------------------------------------------------------------------ Alarme & Ereignisse
    @app.get("/api/alerts", dependencies=[Depends(viewer)])
    def get_alerts():
        return {"rules": ems.alerts.rules, "site_metrics": SITE_METRICS, "metrics": CANONICAL}

    @app.post("/api/alerts", dependencies=[Depends(admin)])
    def add_alert(body: AlertIn):
        db.execute("INSERT INTO alerts(name,device_id,metric,op,threshold,hysteresis,delay_s,enabled) "
                   "VALUES(?,?,?,?,?,?,?,?)", (body.name, body.device_id, body.metric, body.op, body.threshold,
                                                body.hysteresis, body.delay_s, int(body.enabled)))
        ems.alerts.reload()
        return {"ok": True}

    @app.put("/api/alerts/{aid}", dependencies=[Depends(admin)])
    def update_alert(aid: int, body: AlertIn):
        db.execute("UPDATE alerts SET name=?, device_id=?, metric=?, op=?, threshold=?, hysteresis=?, delay_s=?, "
                   "enabled=?, active=0 WHERE id=?", (body.name, body.device_id, body.metric, body.op,
                                                       body.threshold, body.hysteresis, body.delay_s,
                                                       int(body.enabled), aid))
        ems.alerts.reload()
        return {"ok": True}

    @app.delete("/api/alerts/{aid}", dependencies=[Depends(admin)])
    def delete_alert(aid: int):
        db.execute("DELETE FROM alerts WHERE id=?", (aid,))
        ems.alerts.reload()
        return {"ok": True}

    @app.get("/api/events", dependencies=[Depends(viewer)])
    def events(limit: int = Query(100, le=1000)):
        return db.query("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ Meldungsarchiv (gelesene Hinweise)
    @app.get("/api/notices", dependencies=[Depends(viewer)])
    def notices():
        return db.query("SELECT * FROM notices ORDER BY ts DESC")

    @app.put("/api/notices")
    def notice_ack(body: NoticeIn, user=Depends(admin)):
        """Hinweis als gelesen und bestätigt ins Meldungsarchiv legen."""
        db.execute("INSERT OR REPLACE INTO notices(key, title, text, sig, value, ts, username) VALUES(?,?,?,?,?,?,?)",
                   (body.key, body.title, body.text, body.sig, body.value, time.time(), user["username"]))
        return {"ok": True}

    @app.delete("/api/notices", dependencies=[Depends(admin)])
    def notice_restore(key: str):
        """Hinweis aus dem Archiv nehmen – er wird wieder angezeigt, solange er zutrifft."""
        if not db.execute("DELETE FROM notices WHERE key=?", (key,)).rowcount:
            raise HTTPException(404, "Meldung nicht gefunden")
        return {"ok": True}

    @app.post("/api/notify/test", dependencies=[Depends(admin)])
    async def notify_test():
        res = await ems.notifier.send_now("Testnachricht", "Die Benachrichtigung funktioniert.", "info")
        if not res:
            raise HTTPException(400, "Kein Benachrichtigungskanal aktiviert")
        return res

    # ------------------------------------------------------------------ System
    @app.get("/api/system", dependencies=[Depends(admin)])
    def system():
        size = 0
        try:
            size = os.path.getsize(ems.boot.database)
        except OSError:
            pass
        return {"version": __version__, "uptime_s": round(time.time() - ems.started_at),
                "database": ems.boot.database, "database_size": size, "demo": ems.cfg.system.demo,
                "devices": len(ems.devices),
                "cycle_ms": round(ems.ctrl.last_cycle_ms, 1), "mqtt": ems.mqtt.info()}

    # ------------------------------------------------------------------ HTTPS
    @app.get(CA_PATH, include_in_schema=False)
    def ca_file():
        """Stammzertifikat zum Installieren am Handy oder PC. Es ist öffentlich, der Schlüssel dazu bleibt im EMS.
        Ohne Content-Disposition: sonst legt das iPhone es als Datei ab, statt es zum Installieren anzubieten."""
        if not ems.cfg.web.https or not ems.https.certs.ca.exists():
            raise HTTPException(404, "HTTPS ist nicht eingeschaltet")
        return Response(ems.https.certs.ca.read_bytes(), media_type="application/x-x509-ca-cert",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/https", dependencies=[Depends(admin)])
    def https_status(request: Request):
        return {**ems.https.status(), "secure": request.url.scheme == "https"}

    @app.post("/api/https", dependencies=[Depends(admin)])
    async def https_new():
        """Neues Stammzertifikat, z. B. für einen neuen Namen. Es muss danach auf allen Geräten neu installiert werden."""
        if not ems.cfg.web.https:
            raise HTTPException(400, "HTTPS ist nicht eingeschaltet")
        try:
            await ems.https.new_ca()
        except RuntimeError as exc:
            raise HTTPException(500, str(exc))
        return ems.https.status()

    @app.get("/api/system/update", dependencies=[Depends(admin)])
    def update_status():
        return ems.updater.status()

    @app.post("/api/system/update/check", dependencies=[Depends(admin)])
    async def update_check():
        try:
            await ems.updater.check(force=True)
        except Exception as exc:
            raise HTTPException(502, f"Update-Prüfung fehlgeschlagen: {exc}")
        return ems.updater.status()

    @app.post("/api/system/update", dependencies=[Depends(admin)])
    async def update_start(body: dict | None = Body(None)):
        body = body or {}
        action = str(body.get("action") or "update")
        try:
            commit = await ems.updater.known_commit(body.get("commit")) if action == "rollback" else None
            ems.updater.request(action, commit, body.get("restore_db") or None)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if action == "rollback":
            ems.alerts.event("info", "Rückkehr zu früherer Version gestartet",
                             f"Version {str(body.get('commit'))[:7]}" + (", mit Datenbank-Sicherung" if body.get("restore_db") else ""),
                             notify=False)
        else:
            ems.alerts.event("info", "Update gestartet", "über die Weboberfläche", notify=False)
        return ems.updater.status()

    @app.get("/api/system/update/versions", dependencies=[Depends(admin)])
    async def update_versions():
        """Frühere Stände: zuvor installierte (mit Datenbank-Sicherung) und die letzten Stände auf GitHub."""
        try:
            commits = await ems.updater.commits()
            err = None
        except Exception as exc:
            commits, err = [], f"GitHub nicht erreichbar: {exc}"
        return {"installed": ems.updater.installed(), "history": ems.updater.history(),
                "backups": ems.updater.backups(), "commits": commits, "error": err}

    @app.get("/api/system/update/changes", dependencies=[Depends(admin)])
    async def update_changes(base: str = "", head: str = ""):
        """Änderungen zwischen zwei Ständen. Ohne Angabe: base = zuvor installierter Stand (nach einem Update)
        bzw. installierter Stand (Vorschau, wenn head fehlt: neuester Stand auf GitHub)."""
        up = ems.updater
        inst = up.installed().get("commit") or ""
        if not head:
            if base:
                head = inst
            else:                                      # Vorschau: installiert → neuester Stand
                rem = up._remote or {}
                base, head = inst, rem.get("commit") or ""
        if not base:
            hist = up.history()
            base = hist[0]["commit"] if hist else ""
        if not base or not head:
            return {"base": base or None, "head": head or None, "direction": "unknown", "commits": [], "total": 0}
        try:
            return await up.changes(base, head)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:                       # noqa: BLE001 – GitHub nicht erreichbar
            return {"base": base, "head": head, "direction": "unknown", "commits": [], "total": 0,
                    "error": f"Änderungsliste nicht abrufbar: {str(exc)[:120]}"}

    @app.get("/api/system/api_keys", dependencies=[Depends(admin)])
    def api_keys():
        """API-Keys externer Systeme (ohne die Schlüssel selbst)."""
        return {"keys": auth.list_keys(), "config_key": bool(ems.boot.api.api_key)}

    @app.post("/api/system/api_keys", dependencies=[Depends(admin)])
    def api_key_create(body: ApiKeyIn):
        """Neuen API-Key mit Namen erzeugen; der Schlüssel wird nur in dieser Antwort geliefert."""
        try:
            kid, key = auth.create_key(body.name)
        except ValueError as exc:
            raise _err(exc)
        name = " ".join(body.name.split())
        ems.alerts.event("info", "API-Key erzeugt", name, notify=False)
        return {"id": kid, "name": name, "key": key}

    @app.put("/api/system/api_keys/{kid}", dependencies=[Depends(admin)])
    def api_key_rename(kid: int, body: ApiKeyIn):
        try:
            if not auth.rename_key(kid, body.name):
                raise HTTPException(404, "API-Key nicht gefunden")
        except ValueError as exc:
            raise _err(exc)
        return {"ok": True}

    @app.delete("/api/system/api_keys/{kid}", dependencies=[Depends(admin)])
    def api_key_delete(kid: int):
        """Einen API-Key löschen – alle anderen bleiben gültig."""
        name = auth.delete_key(kid)
        if name is None:
            raise HTTPException(404, "API-Key nicht gefunden")
        ems.alerts.event("info", "API-Key gelöscht", name, notify=False)
        return {"ok": True}

    @app.get("/api/system/backup", dependencies=[Depends(admin)])
    async def backup():
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        await db.run(db.backup, path)
        name = f"ems-backup-{datetime.now().strftime('%Y%m%d-%H%M')}.db"
        return FileResponse(path, filename=name, media_type="application/octet-stream",
                            background=BackgroundTask(os.unlink, path))

    @app.get("/api/system/dbexport", dependencies=[Depends(admin)])
    async def db_export(series: bool = True):
        """Datenbank zur Analyse: komprimierte Kopie ohne Zugangsdaten (Passwörter, Sitzungen, Tokens, Schlüssel)."""
        from .dbexport import export
        await ems.recorder.save()
        fd, path = tempfile.mkstemp(suffix=".db.gz")
        os.close(fd)
        cfg = ems.cfg.model_dump(mode="json")
        try:
            await db.run(export, db, path, cfg, series)
        except Exception:
            os.unlink(path)
            raise
        name = f"ems-analyse-{datetime.now().strftime('%Y%m%d-%H%M')}.db.gz"
        return FileResponse(path, filename=name, media_type="application/gzip", background=BackgroundTask(os.unlink, path))

    # ------------------------------------------------------------------ Vorgaben (externe Systeme)
    @app.get("/api/setpoints", dependencies=[Depends(viewer)])
    def get_setpoints():
        return ems.ctrl.external.to_dict(ems.cfg.external.timeout_s)

    @app.post("/api/setpoints", dependencies=[Depends(operator)])
    def set_setpoints(sp: SetpointsIn):
        """Externe Vorgaben setzen. Nur übergebene Felder werden geändert. Sie verfallen nach external.timeout_s
        und müssen deshalb regelmäßig erneut gesendet werden."""
        for k, v in sp.model_dump(exclude_unset=True).items():
            ems.ctrl.external.set(k, v, "rest")
        return ems.ctrl.external.to_dict(ems.cfg.external.timeout_s)

    @app.delete("/api/setpoints", dependencies=[Depends(operator)])
    def clear_setpoints():
        ems.ctrl.external.clear()
        return {}

    @app.put("/api/modes", dependencies=[Depends(operator)])
    def set_modes(m: ModesIn):
        """Betriebsarten ändern (werden gespeichert)."""
        ems.ctrl.update_modes(**m.model_dump(exclude_unset=True))
        ems.persist_modes()
        return ems.ctrl.status()["modes"]

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics(request: Request):
        if not ems.cfg.system.public_metrics or not local_name(request.headers.get("host"), trusted):
            viewer(request)
        lines = []

        def g(name, value, labels=""):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                lines.append(f"ems_{name}{{{labels}}} {float(value)}")

        ctrl = ems.ctrl
        for k in ("grid_power", "pv_power", "battery_power", "battery_soc", "load_power", "inverter_ac_power",
                  "ev_power", "heater_power"):
            g(f"site_{k}", ctrl.site.get(k))
        g("target_pv_limit_total_w", ctrl.targets.get("pv_limit_total_w"))
        g("target_battery_total_w", ctrl.targets.get("battery_total_w"))
        for d in ctrl.devices:
            lab = f'device="{d.id}",name="{d.name.replace(chr(34), "")}"'
            g("device_online", 1 if d.state.online else 0, lab)
            for k, v in d.state.values.items():
                g(f"device_{k}", v, lab)
            g("device_pv_limit_w", d.pv_sp.value, lab)
            g("device_battery_setpoint_w", d.batt_sp.value, lab)
        return "\n".join(lines) + "\n"

    return app
