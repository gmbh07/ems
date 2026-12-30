"""Schutz der Weboberfläche und der Schnittstellen.

* LoginGuard: bremst das Durchprobieren von Passwörtern je Gegenstelle, ohne jemanden dauerhaft auszusperren.
* local_name: erkennt, ob die Oberfläche unter ihrer IP bzw. einem lokalen Namen aufgerufen wird. Eine fremde Webseite
  kann ihren eigenen Namen auf die Adresse des EMS zeigen lassen (DNS-Rebinding) und so aus dem Browser heraus zugreifen.
* BodyLimit: Obergrenze für Anfragen, ohne Anmeldung sehr niedrig – sonst füllt eine einzige Anfrage den Speicher.
* SecurityHeaders: Vorgaben an den Browser (keine fremden Skripte, kein Einbetten in fremde Seiten).
* CappedClient: Abrufe aus dem Internet mit begrenzter Größe und Dauer.
"""
from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import re
import threading
import time
from urllib.parse import quote, urlsplit

import httpx
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, RedirectResponse

CA_PATH = "/ems-zertifikat.crt"               # Stammzertifikat zum Installieren (öffentlich, ohne Schlüssel)


# ---------------------------------------------------------------------- Anmeldung
class LoginGuard:
    """Wartezeit nach Fehlversuchen: die ersten FREE sofort, danach 5, 10, 20 … Sekunden bis höchstens 15 Minuten."""
    FREE, MAX_WAIT, FORGET, MAX_KEYS = 5, 900.0, 3600.0, 5000

    def __init__(self, clock=time.monotonic):
        self._d: dict[str, tuple[int, float]] = {}
        self._told: dict[str, float] = {}
        self._clock = clock
        self._lock = threading.Lock()

    def attempt(self, key: str) -> float:
        """Versuch anmelden → 0 = erlaubt, sonst Sekunden bis zum nächsten. Gezählt wird vor der Prüfung, damit
        gleichzeitige Anfragen nicht mehr Versuche bekommen."""
        now = self._clock()
        with self._lock:
            n, last = self._d.get(key, (0, now))
            if now - last > self.FORGET:
                n = 0
            if n >= self.FREE:
                left = last + min(self.MAX_WAIT, 5.0 * 2 ** min(n - self.FREE, 10)) - now
                if left > 0:
                    return left
            if key not in self._d and len(self._d) >= self.MAX_KEYS:
                for k in sorted(self._d, key=lambda k: self._d[k][1])[:self.MAX_KEYS // 10]:
                    del self._d[k]
            self._d[key] = (n + 1, now)
            return 0.0

    def ok(self, key: str) -> None:
        with self._lock:
            self._d.pop(key, None)

    def report(self, key: str) -> int:
        """Anzahl der Versuche, wenn jetzt eine Meldung fällig ist (je Gegenstelle höchstens eine pro Stunde), sonst 0."""
        now = self._clock()
        with self._lock:
            n = self._d.get(key, (0, 0.0))[0]
            if n < self.FREE or now - self._told.get(key, -self.FORGET) < self.FORGET:
                return 0
            if len(self._told) >= self.MAX_KEYS:
                self._told.clear()
            self._told[key] = now
            return n


def peer(request) -> str:
    """Gegenstelle für die Zählung: IPv4-Adresse, bei IPv6 das Netz (/64), weil ein Gerät dort beliebig viele Adressen hat."""
    host = request.client.host if request.client else "?"
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host[:64]
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return str(ip) if ip.version == 4 else str(ipaddress.ip_network((ip, 64), strict=False))


# ---------------------------------------------------------------------- Rechnername
LOCAL_SUFFIX = (".local", ".lan", ".home", ".internal", ".intranet", ".localdomain", ".localhost", ".home.arpa",
                ".fritz.box", ".private", ".corp")


def host_of(value: str | None) -> str:
    """Rechnername aus „name:port“, „[::1]:8080“ oder einer Adresse mit http://."""
    v = (value or "").strip()
    try:
        return (urlsplit(v if "://" in v else f"//{v}").hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def local_name(host: str | None, trusted=()) -> bool:
    """IP-Adresse, Name ohne Punkt, übliche Endung im Heimnetz oder in der config.yaml eingetragen (api.trusted_hosts)."""
    h = host_of(host)
    if not h:
        return False
    try:
        ipaddress.ip_address(h.split("%")[0])
        return True
    except ValueError:
        pass
    return "." not in h or h.endswith(LOCAL_SUFFIX) or h in {str(t).strip().lower() for t in trusted}


def foreign_origin(headers, trusted=()) -> bool:
    """True, wenn eine Webseite von einem anderen Rechner die Verbindung öffnet. Geräte schicken keinen Origin, manche
    Wallboxen „file://“ (Vorgabe einer verbreiteten ESP-Bibliothek); eine Webseite aus dem Netz kann das nicht."""
    origin = headers.get("origin")
    if not origin or origin.lower().startswith("file:"):
        return False
    return host_of(origin) != host_of(headers.get("host")) or not local_name(headers.get("host"), trusted)


# ---------------------------------------------------------------------- nur über HTTPS
def plain(scope) -> bool:
    """Unverschlüsselt? Hinter einem Reverse-Proxy mit HTTPS ist nur das letzte Stück unverschlüsselt."""
    return scope.get("scheme") in ("http", "ws") and Headers(scope=scope).get("x-forwarded-proto", "").lower() != "https"


class HttpsOnly:
    """Oberfläche und Anmeldung nur über HTTPS, wenn so eingestellt. Geräte und Programme (Wallboxen, Loxone, API-Keys,
    Metriken) kommen weiter über HTTP; angemeldete Benutzer erkennt api.py über HTTP dann nicht an."""

    def __init__(self, app, https):
        self.app, self.https = app, https

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.https.only or not plain(scope):
            return await self.app(scope, receive, send)
        path, host = scope["path"], host_of(Headers(scope=scope).get("host")) or "localhost"
        base = f"https://{f'[{host}]' if ':' in host else host}" + ("" if self.https.port == 443 else f":{self.https.port}")
        if path.startswith("/api/auth/") and path != "/api/auth/state":
            return await JSONResponse({"detail": f"Anmelden geht nur verschlüsselt: {base}/"}, 403)(scope, receive, send)
        if scope["method"] in ("GET", "HEAD") and not path.startswith("/api/") and path not in ("/metrics", CA_PATH):
            query = scope.get("query_string", b"").decode("latin-1")
            url = base + quote(path) + (f"?{query}" if query else "")
            return await RedirectResponse(url, 307, headers={"Cache-Control": "no-store"})(scope, receive, send)
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------- Größe der Anfragen
MB = 1024 * 1024
UPLOADS = {"/api/history/import/preview": 201 * MB, "/api/documents": 21 * MB, "/api/smart1/config/upload": 21 * MB}


class BodyLimit:
    """ASGI-Zwischenschicht. known(scope) → angemeldet? Wird nur bei größeren Anfragen gefragt."""
    ANON, SIGNED_IN = 64 * 1024, 10 * MB

    def __init__(self, app, known):
        self.app, self.known = app, known

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers, limit, total = Headers(scope=scope), None, 0

        async def allowed(size: int) -> bool:
            nonlocal limit
            if size <= self.ANON:
                return True
            if limit is None:
                ok = await asyncio.to_thread(self.known, scope)
                limit = UPLOADS.get(scope["path"], self.SIGNED_IN) if ok else self.ANON
            return size <= limit

        text = "Die Anfrage ist zu groß"
        length = headers.get("content-length", "")
        if length and not (length.isascii() and length.isdigit() and len(length) < 16 and await allowed(int(length))):
            return await JSONResponse({"detail": text}, 413, headers={"Connection": "close"})(scope, receive, send)

        async def counted():
            nonlocal total
            msg = await receive()
            if msg["type"] == "http.request":
                total += len(msg.get("body", b""))
                if not await allowed(total):
                    raise HTTPException(413, text, headers={"Connection": "close"})
            return msg
        await self.app(scope, counted, send)


# ---------------------------------------------------------------------- Kopfzeilen
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'")
HEADERS = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN", "Referrer-Policy": "same-origin"}


class SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def add(msg):
            if msg["type"] == "http.response.start":
                h = MutableHeaders(scope=msg)
                for k, v in HEADERS.items():
                    h.setdefault(k, v)
                if h.get("content-type", "").startswith("text/html"):
                    h.setdefault("Content-Security-Policy", CSP)
                if scope["path"].startswith("/api/"):
                    h.setdefault("Cache-Control", "no-store")
            await send(msg)
        await self.app(scope, receive, add)


# ---------------------------------------------------------------------- Abrufe aus dem Internet
class CappedClient(httpx.AsyncClient):
    """Wie AsyncClient, bricht aber ab, wenn eine Seite zu groß ist oder endlos sendet."""
    MAX_BYTES, MAX_SECONDS = 20 * MB, 60.0

    async def send(self, request, *, stream=False, **kw):
        if stream:
            return await super().send(request, stream=True, **kw)
        try:
            return await asyncio.wait_for(self._capped(request, kw), self.MAX_SECONDS)
        except asyncio.TimeoutError:
            raise httpx.ReadTimeout("Die Antwort dauert zu lange", request=request) from None

    async def _capped(self, request, kw):
        r = await super().send(request, stream=True, **kw)
        try:
            parts, size = [], 0
            async for chunk in r.aiter_bytes():
                size += len(chunk)
                if size > self.MAX_BYTES:
                    raise httpx.DecodingError("Die Antwort ist zu groß", request=request)
                parts.append(chunk)
            r._content = b"".join(parts)                 # wie Response.aread()
            return r
        finally:
            await r.aclose()


# ---------------------------------------------------------------------- Beschreibung der Schnittstelle
def docs_page(spec: dict) -> str:
    """/api/docs ohne Skripte aus dem Internet: alle Aufrufe mit Parametern und Feldern."""
    esc, schemas = html.escape, (spec.get("components") or {}).get("schemas") or {}

    def typ(s: dict) -> str:
        if "$ref" in s:
            return s["$ref"].rsplit("/", 1)[-1]
        if "anyOf" in s:
            return " | ".join(typ(x) for x in s["anyOf"])
        if "enum" in s:
            return " | ".join(json.dumps(x, ensure_ascii=False) for x in s["enum"])
        return f"[{typ(s.get('items') or {})}]" if s.get("type") == "array" else str(s.get("type", "beliebig"))

    def rows(items) -> str:
        return "".join(f"<tr><td><code>{esc(n)}</code>{' *' if req else ''}</td><td>{esc(typ(s))}</td>"
                       f"<td>{esc(str(s.get('description') or d or ''))}</td></tr>" for n, req, s, d in items)
    out = []
    for path, ops in (spec.get("paths") or {}).items():
        for method, op in ops.items():
            table = rows((p["name"], p.get("required"), p.get("schema") or {}, p.get("description")) for p in op.get("parameters") or [])
            body = (((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema") or {}
            model = schemas.get(typ(body)) if body else None
            if model:
                need = model.get("required") or []
                table += rows((n, n in need, s, None) for n, s in (model.get("properties") or {}).items())
            text = re.sub(r"\s+", " ", op.get("description") or "")
            out.append(f"<details><summary><b class=\"{esc(method)}\">{esc(method.upper())}</b> <code>{esc(path)}</code> "
                       f"<span>{esc(text[:110])}{'…' if len(text) > 110 else ''}</span></summary><p>{esc(text)}</p>"
                       + (f"<table><tr><th>Feld (* nötig)</th><th>Typ</th><th>Bedeutung</th></tr>{table}</table>" if table else "")
                       + "</details>")
    return f"""<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><title>EMS-API</title>
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="light dark">
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:1000px;margin:24px auto;padding:0 16px}}
details{{border-bottom:1px solid #8884;padding:6px 0}}summary{{cursor:pointer}}summary span{{opacity:.7}}
b{{display:inline-block;min-width:4.5em}}.post,.put,.patch{{color:#b45309}}.delete{{color:#b91c1c}}.get{{color:#0369a1}}
table{{border-collapse:collapse;margin:6px 0 12px}}td,th{{border:1px solid #8886;padding:3px 8px;text-align:left}}</style></head><body>
<h1>EMS-API {esc(str((spec.get('info') or {}).get('version') or ''))}</h1>
<p>Anmeldung externer Systeme: Kopfzeile <code>X-API-Key</code>. Mit API-Key sind Werte lesbar und Vorgaben sowie Betriebsarten
änderbar (<code>/api/setpoints</code>, <code>/api/modes</code>); Einstellungen, Geräte und Benutzer nicht.
Maschinenlesbar: <a href="/api/openapi.json">/api/openapi.json</a></p>{''.join(out)}</body></html>"""
