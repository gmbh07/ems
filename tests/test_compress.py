"""Komprimierte Auslieferung von Oberfläche und Schnittstelle."""
import gzip

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from ems.compress import CompressText, PackedStatic

BIG = {"werte": list(range(2000))}


@pytest.fixture
async def web(tmp_path):
    (tmp_path / "app.mjs").write_text("// Oberfläche\n" * 500, encoding="utf-8")
    (tmp_path / "bild.png").write_bytes(b"\x89PNG" * 500)
    app = FastAPI()
    app.add_middleware(CompressText)
    app.get("/big")(lambda: JSONResponse(BIG))
    app.get("/small")(lambda: {"ok": True})
    app.get("/pdf")(lambda: Response(b"%PDF" * 1000, media_type="application/pdf"))
    app.get("/csv")(lambda: PlainTextResponse("a;b\n" * 1000, media_type="text/csv"))
    app.get("/stream")(lambda: StreamingResponse(iter([b"x" * 2000, b"y" * 2000]), media_type="text/plain"))
    app.mount("/static", PackedStatic(directory=tmp_path), name="static")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c, tmp_path


async def test_api_text_is_compressed_only_when_useful(web):
    c, _ = web
    r = await c.get("/big")
    assert r.headers["content-encoding"] == "gzip" and r.json() == BIG and r.headers["vary"] == "Accept-Encoding"
    assert int(r.headers["content-length"]) < 6000
    assert (await c.get("/csv")).headers["content-encoding"] == "gzip"
    for path in ("/small", "/pdf", "/stream"):
        r = await c.get(path)
        assert r.status_code == 200 and "content-encoding" not in r.headers, path
    assert (await c.get("/stream")).content == b"x" * 2000 + b"y" * 2000
    for enc in ("identity", "br", "gzip;q=0"):
        r = await c.get("/big", headers={"Accept-Encoding": enc})
        assert "content-encoding" not in r.headers and r.json() == BIG


async def test_static_files_packed_revalidated_and_updated(web):
    c, path = web
    r = await c.get("/static/app.mjs")
    assert r.headers["content-encoding"] == "gzip" and r.headers["cache-control"] == "no-cache"
    assert "javascript" in r.headers["content-type"] and r.text == "// Oberfläche\n" * 500
    n = await c.get("/static/app.mjs", headers={"If-None-Match": r.headers["etag"]})
    assert n.status_code == 304 and not n.content and n.headers["cache-control"] == "no-cache"
    plain = await c.get("/static/app.mjs", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.text == r.text
    (path / "app.mjs").write_text("// neu\n" * 300, encoding="utf-8")           # Update
    assert (await c.get("/static/app.mjs")).text == "// neu\n" * 300
    png = await c.get("/static/bild.png")
    assert "content-encoding" not in png.headers and png.content == b"\x89PNG" * 500
    assert (await c.get("/static/fehlt.mjs")).status_code == 404
    assert gzip.decompress(PackedStatic(directory=path)._pack(str(path / "app.mjs"))).startswith(b"// neu")
