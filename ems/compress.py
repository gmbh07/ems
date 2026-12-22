"""Antworten komprimiert ausliefern: weniger Daten bei Fernzugriff und im WLAN.

* Dateien der Oberfläche: einmal je Dateistand komprimiert und im Speicher gehalten.
* Antworten der Schnittstelle (JSON, CSV, Text): ab 1 KB, schnelle Stufe. Downloads und laufende Übertragungen
  (Datenbank, PDF, ZIP) bleiben unverändert.
"""
from __future__ import annotations

import gzip
from pathlib import Path

from anyio import to_thread
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles

MIN_BYTES = 1024
TEXT = ("application/json", "text/", "application/javascript", "image/svg+xml")


def accepts_gzip(scope) -> bool:
    for part in Headers(scope=scope).get("accept-encoding", "").lower().split(","):
        name, _, q = part.partition(";")
        if name.strip() == "gzip":
            return q.replace(" ", "") not in ("q=0", "q=0.0")
    return False


class PackedStatic(StaticFiles):
    """Statische Dateien, komprimiert, wenn der Browser es kann. Er fragt immer kurz nach (304 bei unverändert)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._packed: dict[str, tuple[tuple, bytes]] = {}      # Datei -> Stand, Inhalt

    def _pack(self, path: str) -> bytes:
        st = Path(path).stat()
        state = (st.st_mtime_ns, st.st_size)
        hit = self._packed.get(path)
        if hit is None or hit[0] != state:
            hit = self._packed[path] = (state, gzip.compress(Path(path).read_bytes(), 9, mtime=0))
        return hit[1]

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers.setdefault("Cache-Control", "no-cache")
        if not str(path).endswith((".mjs", ".js", ".css", ".svg", ".json", ".html")):
            return resp
        resp.headers.add_vary_header("Accept-Encoding")
        if not isinstance(resp, FileResponse) or resp.status_code != 200 or not accepts_gzip(scope):
            return resp
        body = await to_thread.run_sync(self._pack, str(resp.path))
        headers = {k: v for k, v in resp.headers.items() if k not in ("content-length", "accept-ranges")}
        return Response(body, headers={**headers, "content-encoding": "gzip"})


class CompressText:
    """ASGI-Zwischenschicht: vollständige Textantworten komprimieren."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not accepts_gzip(scope):
            return await self.app(scope, receive, send)
        start = None

        async def pack(msg):
            nonlocal start
            if msg["type"] == "http.response.start":
                h = Headers(raw=msg["headers"])
                if h.get("content-type", "").startswith(TEXT) and "content-encoding" not in h:
                    start = msg                        # erst mit dem Inhalt weitergeben
                    return
            elif start is not None and msg["type"] == "http.response.body":
                body = msg.get("body", b"")
                if not msg.get("more_body") and len(body) >= MIN_BYTES:
                    body = gzip.compress(body, 4, mtime=0)
                    h = MutableHeaders(raw=start["headers"])
                    h["Content-Encoding"] = "gzip"
                    h["Content-Length"] = str(len(body))
                    h.add_vary_header("Accept-Encoding")
                    msg = {**msg, "body": body}
                first, start = start, None
                await send(first)
            await send(msg)
        await self.app(scope, receive, pack)
