"""Schutz gegen Angriffe: Anmeldung, Schnittstellen ohne Anmeldung, Eingaben aus dem Netzwerk, Update als root."""
import asyncio
import json
import math
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from ems import gridcode, modbus_server, updater, websec
from ems.auth import Auth
from ems.config import Config
from ems.control.controller import ExternalSetpoints
from ems.db import Database
from ems.drivers.profile_driver import find_profile
from ems.expr import evaluate
from ems.ocpp import MAX_MEASURANDS, MAX_UNKNOWN, ChargePoint, OcppServer
from tests.test_oemag import H, client  # noqa: F401  (Fixture)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr("ems.api.asyncio.sleep", lambda s: real(0))


# ---------------------------------------------------------------------- Anmeldung
def test_login_guard_slows_down():
    now = [0.0]
    g = websec.LoginGuard(lambda: now[0])
    assert [g.attempt("a") for _ in range(5)] == [0] * 5
    assert g.attempt("a") == 5 and g.attempt("b") == 0            # andere Gegenstelle bleibt frei
    waits = []
    for _ in range(12):
        left = g.attempt("a")
        waits.append(round(left))
        now[0] += left
        assert g.attempt("a") == 0
    assert waits[:4] == [5, 10, 20, 40] and max(waits) == 900     # nie dauerhaft gesperrt
    g.ok("a")
    assert g.attempt("a") == 0 and g.report("a") == 0
    for _ in range(4):
        g.attempt("a")
    assert g.report("a") == 5 and g.report("a") == 0              # eine Meldung je Stunde
    now[0] += 3600
    assert g.report("a") == 5
    for i in range(6000):
        g.attempt(f"x{i}")
    assert len(g._d) <= g.MAX_KEYS


async def test_login_is_throttled(client):  # noqa: F811
    post = lambda p: client.post("/api/auth/login", json={"username": "admin", "password": p}, headers=H)  # noqa: E731
    codes = [r.status_code for r in await asyncio.gather(*[post(f"falsch{i}") for i in range(30)])]
    assert codes.count(401) == 5 and codes.count(429) == 25       # auch gleichzeitig nicht mehr Versuche
    r = await post("geheim123")
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1 and "Fehlversuche" in r.json()["detail"]
    assert (await client.get("/api/status")).status_code == 200   # wer angemeldet ist, merkt davon nichts
    rows = [e for e in (await client.get("/api/events")).json() if "Wiederholt falsche" in json.dumps(e, ensure_ascii=False)]
    assert len(rows) == 1 and "admin" not in json.dumps(rows)     # gemeldet, aber nur einmal


async def test_own_password_check_is_throttled(client):  # noqa: F811
    codes = [(await client.put("/api/auth/password", json={"old_password": f"x{i}", "new_password": "neugeheim1"},
                                headers=H)).status_code for i in range(8)]
    assert codes == [400] * 5 + [429] * 3


def test_unknown_user_takes_as_long(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("ems.auth.verify_password", lambda p, h: calls.append(h) or False)
    a = Auth(Database(str(tmp_path / "a.db")))
    assert a.login("gibtsnicht", "x") is None and len(calls) == 1


# ---------------------------------------------------------------------- Rechnername, Kopfzeilen, Größe
def test_local_names():
    for h in ("192.0.2.5:8080", "[fd00::1]:8080", "ems", "ems.local", "EMS.fritz.box:8080", "localhost", "a.home.arpa"):
        assert websec.local_name(h), h
    for h in ("evil.example", "192.0.2.5.evil.example", "", None, "ems.example.org"):
        assert not websec.local_name(h), h
    assert websec.local_name("EMS.example.org:443", ["ems.example.org"])
    f = websec.foreign_origin
    assert not f({"host": "192.0.2.5:8080"}) and not f({"host": "192.0.2.5:8080", "origin": "http://192.0.2.5:8080"})
    assert f({"host": "192.0.2.5:8080", "origin": "https://evil.example"}) and f({"host": "192.0.2.5", "origin": "null"})
    assert not f({"host": "192.0.2.5:8080", "origin": "file://"})                           # manche Wallboxen
    assert f({"host": "evil.example", "origin": "http://evil.example"})                     # DNS-Rebinding


async def test_foreign_name_needs_password(client):  # noqa: F811
    r = await client.post("/api/users", json={"username": "gast", "no_password": True, "role": "viewer"}, headers=H)
    assert r.status_code == 200, r.text
    client.cookies.clear()
    evil = {**H, "Host": "evil.example"}
    login = lambda h, u, p: client.post("/api/auth/login", json={"username": u, "password": p}, headers=h)  # noqa: E731
    assert (await login(evil, "gast", "")).status_code == 403
    assert (await login(H, "gast", "")).status_code == 200
    assert (await login(evil, "admin", "geheim123")).status_code == 200                       # niemand wird ausgesperrt


async def test_setup_and_metrics_only_local(client):  # noqa: F811
    s = (await client.get("/api/settings")).json()["system"]
    await client.put("/api/settings/system", json={**s, "public_metrics": True}, headers=H)
    client.cookies.clear()
    assert (await client.get("/metrics")).status_code == 200
    assert (await client.get("/metrics", headers={"Host": "evil.example"})).status_code == 401


async def test_headers_and_docs(client):  # noqa: F811
    r = await client.get("/")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp.split("style-src")[0] and "frame-ancestors" in csp
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "SAMEORIGIN"
    assert (await client.get("/api/status")).headers["cache-control"] == "no-store"
    page = (await client.get("/api/docs")).text
    assert "/api/setpoints" in page and "battery_power_w" in page and "<script" not in page and "//cdn" not in page
    assert "/api/setpoints" in (await client.get("/api/openapi.json")).json()["paths"]
    assert (await client.get("/api/auth/state")).json()["version"]
    client.cookies.clear()
    assert (await client.get("/api/docs")).status_code == 401 and (await client.get("/api/openapi.json")).status_code == 401
    assert (await client.get("/api/auth/state")).json()["version"] is None                    # Fassung nicht verraten


def test_print_page_script_matches_its_policy():
    page = gridcode.render_html({"id": 1, "ts": 0, "user": "<script>alert(1)</script>", "devices": []}, Config())
    assert page.count("<script>") == 1 and f"<script>{gridcode.PRINT_JS}</script>" in page and "sha256-" in gridcode.PRINT_CSP


async def test_body_limit(client):  # noqa: F811
    big = b'{"username": "a", "password": "' + b"x" * 200_000 + b'"}'
    hj = {**H, "Content-Type": "application/json"}

    async def chunks():
        for i in range(0, len(big), 50_000):
            yield big[i:i + 50_000]
    assert (await client.post("/api/devices", content=big, headers=hj)).status_code != 413     # angemeldet erlaubt
    client.cookies.clear()
    assert (await client.post("/api/auth/login", content=big, headers=hj)).status_code == 413
    assert (await client.post("/api/auth/login", content=chunks(), headers=hj)).status_code == 413
    assert (await client.post("/api/history/import/preview", content=big, headers=hj)).status_code == 413
    assert (await client.post("/api/auth/login", content=b"{}", headers={**hj, "Content-Length": "-5"})).status_code == 413


async def test_upload_paths_exist(client):  # noqa: F811
    paths = {r.path for r in client._transport.app.routes}
    assert set(websec.UPLOADS) <= paths


async def test_capped_client():
    def handler(req):
        return httpx.Response(200, content=b"x" * (3000 if req.url.path == "/big" else 10))
    async with websec.CappedClient(transport=httpx.MockTransport(handler)) as c:
        c.MAX_BYTES = 1000
        assert (await c.get("http://a.test/ok")).text == "x" * 10
        with pytest.raises(httpx.HTTPError):
            await c.get("http://a.test/big")


# ---------------------------------------------------------------------- Eingaben aus dem Netzwerk
def _sample(value, mult=None, **kw):
    return {"value": value, "unitOfMeasure": {"unit": "W", **({} if mult is None else {"multiplier": mult})}, **kw}


async def test_ocpp_bad_values_do_not_stop_the_ems():
    srv, cp = OcppServer(), ChargePoint("x")

    def meter(*s):
        srv._meter(cp, list(s))
    meter(_sample("1", 400_000_000, measurand="Power.Active.Import"), _sample("nan", measurand="Voltage"),
          _sample("1e308", 12, measurand="Voltage"), _sample("5", "9", measurand="Voltage"), _sample("5", math.nan, measurand="Voltage"))
    assert not cp.measurands
    meter(_sample("7.36", 3, measurand="Power.Active.Import"))
    assert cp.values["power"] == 7360
    for i in range(500):
        meter(_sample("1", measurand=f"M{i}" + "y" * 5000))
    assert len(cp.measurands) == MAX_MEASURANDS and max(map(len, cp.measurands)) < 300


def test_ocpp_limits_unknown_points():
    srv = OcppServer()
    srv.known.add("WB-1")
    for i in range(MAX_UNKNOWN):
        assert srv.admit(f"u{i}")
        srv.point(f"u{i}").connected = True
    assert not srv.admit("noch-einer") and srv.admit("WB-1") and srv.admit("u3")
    srv.points["u3"].connected = False
    assert srv.admit("noch-einer") and "u3" not in srv.points      # getrennte machen Platz
    assert not srv.admit("x" * 65) and not srv.admit("") and not srv.admit("a\nb")
    srv.passwords["WB-1"] = "geheim"
    assert srv.check_auth("WB-1", "Basic V0ItMTpnZWhlaW0=") and not srv.check_auth("WB-1", "Basic V0ItMTpmYWxzY2g=")


@pytest.mark.parametrize("src", ["9**9**9**9", "2**99999999", "(-8)**0.5", "1 << 10**9", "'a' * 10**9", "10.0**400", "0**-1"])
def test_expressions_cannot_hang(src):
    assert evaluate(src, {}) is None


def test_expressions_still_work():
    assert evaluate("2**10", {}) == 1024 and isinstance(evaluate("2**10", {}), int)
    assert evaluate("raw * 10**sf", {"raw": 125, "sf": -1}) == pytest.approx(12.5)
    assert evaluate("(hi << 16) | lo", {"hi": 1, "lo": 2}) == 65538


def test_profile_name_is_not_a_path():
    for n in ("../../../etc/ems/config", "/etc/ems/config", "..", "a/b", "", "a\\b", "a\n"):
        with pytest.raises(FileNotFoundError):
            find_profile(n)
    for f in (ROOT / "ems" / "profiles").glob("*.yaml"):
        assert find_profile(f.stem)


def test_numbers_must_be_finite():
    ext = ExternalSetpoints()
    for v in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            ext.set("battery_power_w", v, "mqtt")
        with pytest.raises(ValidationError):
            Config.model_validate({"site": {"max_export_w": v}})


async def test_setpoint_nan_by_rest(client):  # noqa: F811
    r = await client.post("/api/setpoints", content=b'{"battery_power_w": NaN}', headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 422 and "NaN" not in r.text


async def test_modbus_server_limits_connections(client, monkeypatch):  # noqa: F811
    from tests.test_modbus_server import _read, free_port
    monkeypatch.setattr(modbus_server, "MAX_CONNS", 3)
    monkeypatch.setattr(modbus_server, "IDLE_S", 0.5)
    port = free_port()
    cfg = (await client.get("/api/modbus-server")).json()["config"]
    r = await client.put("/api/modbus-server", json={**cfg, "enabled": True, "port": port, "bind": "127.0.0.1"}, headers=H)
    assert r.status_code == 200, r.text
    for _ in range(50):
        try:
            idle = [await asyncio.open_connection("127.0.0.1", port)]
            break
        except OSError:
            await asyncio.to_thread(time.sleep, 0.1)
    idle += [await asyncio.open_connection("127.0.0.1", port) for _ in range(2)]
    extra, w = await asyncio.open_connection("127.0.0.1", port)
    assert await asyncio.wait_for(extra.read(1), 3) == b""         # die vierte wird sofort beendet
    w.close()
    assert await asyncio.wait_for(idle[0][0].read(1), 3) == b""    # wer nichts fragt, wird getrennt
    await asyncio.to_thread(time.sleep, 0.2)
    assert (await _read(port, 0, 1))[0] in (0x03, 0x83)            # danach ist wieder Platz
    for _, wr in idle:
        wr.close()


# ---------------------------------------------------------------------- Mailserver
async def test_mail_server_only_for_admin(client):  # noqa: F811
    from tests.test_permissions import user_with
    n = (await client.get("/api/settings")).json()["notify"]
    await client.put("/api/settings/notify", json={**n, "smtp_host": "mail.example.org", "smtp_password": "sehrgeheim"}, headers=H)
    await user_with(client, {"alerts": "write"})
    n = (await client.get("/api/settings")).json()["notify"]
    assert "smtp_host" not in n and "ntfy_topic" in n
    r = await client.put("/api/settings/notify", json={**n, "ntfy_topic": "neu", "smtp_host": "evil.example"}, headers=H)
    assert r.status_code == 200, r.text
    await client.post("/api/auth/login", json={"username": "admin", "password": "geheim123"}, headers=H)
    n = (await client.get("/api/settings")).json()["notify"]
    assert (n["smtp_host"], n["smtp_password"], n["ntfy_topic"]) == ("mail.example.org", "sehrgeheim", "neu")


# ---------------------------------------------------------------------- Update als root
async def test_rollback_only_to_known_versions(monkeypatch):
    up = updater.Updater()
    a, b = "a" * 40, "b" * 40

    async def commits():
        return [{"commit": b}]
    monkeypatch.setattr(up, "history", lambda: [{"commit": a}])
    monkeypatch.setattr(up, "commits", commits)
    assert await up.known_commit("aaaaaaa") == a and await up.known_commit(b.upper()) == b
    for bad in ("c" * 40, "", None, "main", "aaaaaa", "$(id)aaaa"):
        with pytest.raises(ValueError):
            await up.known_commit(bad)


def git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def box(tmp_path):
    """Kleines Projekt mit zwei Versionen auf main und einer fremden, die der Server ebenfalls ausliefert (wie bei GitHub)."""
    repo, app, state = tmp_path / "repo", tmp_path / "app", tmp_path / "state"
    for d in (repo / "deploy", app / "ems", state):
        d.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    git(repo, "config", "uploadpack.allowFilter", "true")
    shas = {}
    for name in ("alt", "neu", "fremd"):
        if name == "fremd":
            git(repo, "checkout", "-q", "-b", "fork", shas["alt"])
        (repo / "deploy" / "install.sh").write_text(f"echo {name} >> '{tmp_path}/installiert'\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", name)
        shas[name] = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    (app / "install-info.json").write_text(json.dumps({"repo": f"file://{repo}", "branch": "main", "commit": shas["neu"]}))
    (app / "ems" / "__init__.py").write_text('__version__ = "1.2.3"\n')

    def run(**action):
        (state / "update-action.json").write_text(json.dumps(action))
        r = subprocess.run(["bash", str(ROOT / "deploy" / "update.sh")], timeout=60, capture_output=True, text=True, env={
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(tmp_path), "EMS_STATE_DIR": str(state), "EMS_APP_DIR": str(app),
            "EMS_SRC_DIR": str(tmp_path / "src"), "EMS_CONF": str(tmp_path / "keine.yaml"), "EMS_PYTHON": sys.executable})
        done = (tmp_path / "installiert").read_text().split() if (tmp_path / "installiert").exists() else []
        return r.returncode, json.loads((state / "update.status").read_text()), (state / "update.log").read_text(), done
    return run, shas, state, tmp_path


def test_update_script_rejects_foreign_commit(box):
    run, shas, state, _ = box
    rc, st, log, done = run(action="rollback", commit=shas["fremd"])
    assert rc != 0 and st["state"] == "failed" and "gehört nicht" in st["message"] and done == [], log
    rc, st, log, done = run(action="rollback", commit=shas["alt"])
    assert rc == 0 and st["state"] == "ok" and done == ["alt"] and "Rückkehr abgeschlossen" in log, log
    rc, st, log, done = run(action="update")
    assert rc == 0 and st["state"] == "ok" and done == ["alt", "neu"], log
    assert not (state / "update-action.json").exists()
    assert json.loads((state / "update-history.json").read_text())[0]["commit"] == shas["neu"]


def test_update_script_does_not_follow_planted_links(box):
    run, _, state, tmp = box
    victim = tmp / "wichtig"
    victim.write_text("unverändert")
    for name in ("update.log", "update.status", "update.status.tmp"):
        (state / name).symlink_to(victim)
    rc, st, _, _ = run(action="update")
    assert rc == 0 and st["state"] == "ok" and victim.read_text() == "unverändert"


def test_program_belongs_to_root():
    sh = (ROOT / "deploy" / "install.sh").read_text()
    assert 'chown -R root:root "$APP_DIR"' in sh and 'chown -R ems:ems "$APP_DIR"' not in sh
