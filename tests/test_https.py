"""HTTPS: eigenes Zertifikat, zweiter Webserver, Umleitung, Cookies und Verhalten bei Fehlern."""
import asyncio
import json
import socket
import ssl
import subprocess
import time

import httpx
import pytest
import uvicorn
import websockets

from ems import https as tls
from ems.api import COOKIE, COOKIE_TLS, create_app
from ems.app import EmsApp
from ems.config import Config, WebConfig

H = {"X-Requested-With": "ems"}
ADMIN = {"username": "admin", "password": "geheim123"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def until(cond, seconds=15.0):
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, "Zeitüberschreitung"
        await asyncio.sleep(0.05)


class Box:
    """EMS mit beiden Webservern wie im Betrieb."""

    async def start(self, tmp_path):
        self.http_port, self.tls_port = free_port(), free_port()
        raw = {"database": str(tmp_path / "ems.db"), "api": {"host": "127.0.0.1", "port": self.http_port}}
        self.ems = EmsApp(Config.model_validate(raw), raw)
        await self.ems.start()
        self.stop_ev, app = asyncio.Event(), create_app(self.ems)
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.http_port, **tls.LIMITS))
        self.tasks = [asyncio.create_task(self.server.serve()), asyncio.create_task(self.ems.https.run(app, self.stop_ev))]
        await until(lambda: self.server.started)
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.http_port}")
        assert (await self.http.post("/api/auth/setup", json=ADMIN, headers=H)).status_code == 200
        return self

    async def on(self, **kw):
        r = await self.http.put("/api/settings/web", json={"https": True, "https_port": self.tls_port, **kw}, headers=H)
        assert r.status_code == 200, r.text
        await until(lambda: self.ems.https.port)
        self.ca = (await self.http.get("/ems-zertifikat.crt")).text
        self.tls = httpx.AsyncClient(base_url=f"https://127.0.0.1:{self.tls_port}", verify=self.ctx())

    def ctx(self):
        return ssl.create_default_context(cadata=self.ca)

    async def close(self):
        self.stop_ev.set()
        self.server.should_exit = True
        await asyncio.wait_for(asyncio.gather(*self.tasks), 15)
        await self.http.aclose()
        if hasattr(self, "tls"):
            await self.tls.aclose()
        await self.ems.stop()


@pytest.fixture
async def box(tmp_path):
    b = await Box().start(tmp_path)
    yield b
    await b.close()


# ---------------------------------------------------------------------- Zertifikat
def sign(folder, name, kind="DNS"):
    """Mit dem Stammzertifikat des EMS ein Zertifikat für einen beliebigen Namen ausstellen (gestohlener Schlüssel)."""
    (folder / "x.cnf").write_text(f"[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nO=x\n[s]\nsubjectAltName={kind}:{name}\n")
    run = lambda *a: subprocess.run(["openssl", *a], cwd=folder, check=True, capture_output=True)  # noqa: E731
    run("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-config", "x.cnf", "-keyout", "x.key", "-out", "x.csr")
    run("x509", "-req", "-in", "x.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-set_serial", "7", "-days", "5", "-extfile", "x.cnf",
        "-extensions", "s", "-out", "x.crt")
    return subprocess.run(["openssl", "verify", "-CAfile", "ca.crt", "x.crt"], cwd=folder, capture_output=True, text=True)


def test_certificate_only_for_the_home_network(tmp_path):
    c = tls.Certificates(tmp_path / "tls")
    names = ["ems", "ems.local", "192.0.2.7", "10.1.2.3"]
    assert c.ensure(names) and not c.ensure(names)                 # beim zweiten Mal unverändert
    assert (tmp_path / "tls").stat().st_mode & 0o77 == 0 and c.key.stat().st_mode & 0o77 == 0
    assert not list(c.dir.glob("tmp*"))
    for ok in ("ems.fritz.box", "ems"):
        assert sign(c.dir, ok).returncode == 0
    assert sign(c.dir, "192.168.1.5", "IP").returncode == 0
    for name, kind in (("www.example.com", "DNS"), ("8.8.8.8", "IP")):
        r = sign(c.dir, name, kind)
        assert r.returncode != 0 and "permitted subtree" in r.stdout + r.stderr


def test_certificate_renewal_keeps_the_root(tmp_path, monkeypatch):
    c = tls.Certificates(tmp_path)
    c.ensure(["ems", "10.0.0.5"])
    ca, crt = c.ca.read_bytes(), c.crt.read_bytes()
    assert c.ensure(["ems", "10.0.0.99"]) and c.ca.read_bytes() == ca and c.crt.read_bytes() != crt      # neue IP-Adresse
    crt = c.crt.read_bytes()
    real = time.time
    monkeypatch.setattr(tls.time, "time", lambda: real() + (tls.DAYS - 59) * 86400)                       # läuft bald ab
    assert c.ensure(["ems"]) and c.ca.read_bytes() == ca and c.crt.read_bytes() != crt
    monkeypatch.setattr(tls.time, "time", real)
    c.key.write_text("kaputt")
    assert c.ensure(["ems"]) and c._usable() and c.ca.read_bytes() == ca
    c.ensure(["ems", "neu.example.org"])
    assert c.missing == ["neu.example.org"]                        # dafür braucht es ein neues Stammzertifikat
    assert c.ensure(["ems", "neu.example.org"], new_ca=True) and not c.missing and c.ca.read_bytes() != ca


def test_names_cannot_break_the_openssl_file(monkeypatch):
    monkeypatch.setattr(tls, "own_addresses", lambda: ["10.0.0.5"])
    monkeypatch.setattr(tls.socket, "gethostname", lambda: "Bö se\n[x]")
    names = tls.own_names(["ok.example.org", "a\nb", "[san]", "x y", "", "-a", "*.example.org"])
    assert "ok.example.org" in names and "10.0.0.5" in names and all(all(ch not in n for ch in "\n[] *") for n in names)


# ---------------------------------------------------------------------- Betrieb
async def test_https_next_to_http(box):
    assert (await box.http.get("/api/auth/state")).json()["https"] is None
    assert (await box.http.get("/ems-zertifikat.crt")).status_code == 404
    await box.on()
    st = (await box.http.get("/api/https")).json()
    assert st["running"] and st["port"] == box.tls_port and "127.0.0.1" in st["names"] and len(st["fingerprint"]) == 95
    # Anmeldung über HTTPS: eigenes, sicheres Cookie; das unverschlüsselte gilt dort nicht
    box.tls.cookies.set(COOKIE, box.http.cookies[COOKIE])
    assert (await box.tls.get("/api/status")).status_code == 401
    r = await box.tls.post("/api/auth/login", json=ADMIN, headers=H)
    cookie = r.headers["set-cookie"]
    assert r.status_code == 200 and cookie.startswith(COOKIE_TLS + "=") and "Secure" in cookie and "HttpOnly" in cookie
    assert (await box.tls.get("/api/status")).status_code == 200
    # ohne Umleitung geht beides, Wallboxen auf beiden Wegen
    assert (await box.http.get("/api/status")).status_code == 200
    async with websockets.connect(f"wss://127.0.0.1:{box.tls_port}/ocpp/T-1", subprotocols=["ocpp1.6"], ssl=box.ctx()) as ws:
        await ws.send(json.dumps([2, "1", "Heartbeat", {}]))
        assert json.loads(await ws.recv())[0] == 3
    assert (await box.tls.post("/api/auth/logout", headers=H)).status_code == 200
    assert (await box.tls.get("/api/status")).status_code == 401


async def test_old_protocols_are_refused(box):
    await box.on()

    def shake(version):
        c = box.ctx()
        c.minimum_version, c.maximum_version = ssl.TLSVersion.MINIMUM_SUPPORTED, version
        c.set_ciphers("ALL:@SECLEVEL=0")
        with socket.create_connection(("127.0.0.1", box.tls_port), 5) as s, c.wrap_socket(s, server_hostname="127.0.0.1") as t:
            return t.version()
    assert await asyncio.to_thread(shake, ssl.TLSVersion.TLSv1_3) == "TLSv1.3"
    assert await asyncio.to_thread(shake, ssl.TLSVersion.TLSv1_2) == "TLSv1.2"
    with pytest.raises((ssl.SSLError, OSError)):
        await asyncio.to_thread(shake, ssl.TLSVersion.TLSv1_1)


async def test_redirect(box):
    await box.on()
    web = {"https": True, "https_port": box.tls_port, "redirect": True}
    key = (await box.http.post("/api/system/api_keys", json={"name": "Test"}, headers=H)).json()["key"]
    r = await box.http.put("/api/settings/web", json=web, headers=H)
    assert r.status_code == 400 and "https://" in r.json()["detail"]                    # nur von einer HTTPS-Seite aus
    await box.tls.post("/api/auth/login", json=ADMIN, headers=H)
    assert (await box.tls.put("/api/settings/web", json=web, headers=H)).status_code == 200
    base = f"https://127.0.0.1:{box.tls_port}"
    for path in ("/", "/static/app.mjs?v=1", "/manifest.webmanifest"):
        r = await box.http.get(path)
        assert r.status_code == 307 and r.headers["location"] == base + path
    assert (await box.http.get("//evil.example/x")).headers["location"].startswith(base + "/")
    # Anmelden und bestehende Sitzungen nur noch verschlüsselt
    r = await box.http.post("/api/auth/login", json=ADMIN, headers=H)
    assert r.status_code == 403 and base in r.json()["detail"]
    assert (await box.http.get("/api/status")).status_code == 401
    assert (await box.http.get("/api/auth/state")).json()["https"]["only"] is True
    # Geräte und Programme weiter über HTTP
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{box.http_port}") as c:
        assert (await c.get("/api/status", headers={"X-API-Key": key})).status_code == 200
        assert (await c.post("/api/setpoints", json={"pv_limit_pct": 60}, headers={"X-API-Key": key})).status_code == 200
        assert (await c.get("/metrics", headers={"X-API-Key": key})).status_code == 200
        assert (await c.get("/ems-zertifikat.crt")).status_code == 200
        # hinter einem Reverse-Proxy mit HTTPS keine Schleife
        assert (await c.get("/", headers={"X-Forwarded-Proto": "https", "Host": "ems.example.org"})).status_code == 200
    async with websockets.connect(f"ws://127.0.0.1:{box.http_port}/ocpp/T-2", subprotocols=["ocpp1.6"]) as ws:
        await ws.send(json.dumps([2, "1", "Heartbeat", {}]))
        assert json.loads(await ws.recv())[0] == 3
    # HTTPS aus: Oberfläche wieder über HTTP
    assert (await box.tls.put("/api/settings/web", json={**web, "https": False}, headers=H)).json()["redirect"] is False
    await until(lambda: box.ems.https.port is None)
    assert (await box.http.get("/")).status_code == 200 and (await box.http.get("/api/status")).status_code == 200


async def test_occupied_port_does_not_lock_out(box, monkeypatch):
    monkeypatch.setattr(tls, "RETRY_S", 0.2)
    busy = socket.create_server(("127.0.0.1", box.tls_port))
    try:
        await box.ems.set_settings("web", {"https": True, "https_port": box.tls_port, "redirect": True})
        await until(lambda: box.ems.https.error)
        assert "belegt" in box.ems.https.error and not box.ems.https.only
        assert (await box.http.get("/")).status_code == 200 and (await box.http.get("/api/status")).status_code == 200
    finally:
        busy.close()
    await until(lambda: box.ems.https.port)                         # Port frei: läuft von selbst an
    assert box.ems.https.error is None and (await box.http.get("/")).status_code == 307
    titles = [e["title"] for e in box.ems.db.query("SELECT title FROM events")]
    assert titles.count("HTTPS nicht verfügbar") == 1


async def test_port_change_and_new_certificate(box, monkeypatch):
    await box.on()
    new = free_port()
    await box.ems.set_settings("web", {"https": True, "https_port": new})
    await until(lambda: box.ems.https.port == new)
    async with httpx.AsyncClient(base_url=f"https://127.0.0.1:{new}", verify=box.ctx()) as c:
        assert (await c.get("/api/auth/state")).status_code == 200
    # neue IP-Adresse: das laufende Zertifikat wird ohne Neustart getauscht
    old = box.ems.https.certs.crt.read_text()
    monkeypatch.setattr(tls, "own_addresses", lambda: ["10.9.8.7"])
    box.ems.https.changed.set()
    await until(lambda: box.ems.https.certs.crt.read_text() != old)
    served = lambda: ssl.PEM_cert_to_DER_cert(ssl.get_server_certificate(("127.0.0.1", new)))  # noqa: E731
    want = ssl.PEM_cert_to_DER_cert(box.ems.https.certs.crt.read_text())
    for _ in range(50):
        if await asyncio.to_thread(served) == want:
            break
        await asyncio.sleep(0.05)
    assert await asyncio.to_thread(served) == want and box.ems.https.port == new
    # neues Stammzertifikat: dem alten wird nicht mehr vertraut
    assert (await box.http.post("/api/https", headers=H)).status_code == 200
    await asyncio.sleep(0.5)
    async with httpx.AsyncClient(verify=box.ctx()) as c:
        with pytest.raises(httpx.ConnectError):
            await c.get(f"https://127.0.0.1:{new}/")


async def test_missing_openssl(box, monkeypatch):
    def run(*a, **k):
        raise FileNotFoundError("openssl")
    monkeypatch.setattr(tls.subprocess, "run", run)
    await box.ems.set_settings("web", {"https": True, "https_port": box.tls_port})
    await until(lambda: box.ems.https.error)
    assert "apt install openssl" in box.ems.https.error and (await box.http.get("/")).status_code == 200


def test_redirect_needs_https():
    assert WebConfig(redirect=True).redirect is False
    assert WebConfig(https=True, redirect=True).redirect is True


def test_command_line(tmp_path, capsys):
    from ems.__main__ import _cli
    from ems.db import Database
    conf = tmp_path / "c.yaml"
    conf.write_text(f"database: {tmp_path}/ems.db\n")

    class A:
        cmd, config, state = "https", str(conf), "on"
    out = []
    for A.state in ("status", "on", "off"):
        assert _cli(A) == 0
        out.append(capsys.readouterr().out.strip())
    assert out == ["aus", "ein (Port 443)", "aus"]
    db = Database(f"{tmp_path}/ems.db")
    assert db.get_settings()["web"]["https"] is False
    db.close()
