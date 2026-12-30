"""Berechtigungsmodelle, Benutzer ohne Passwort und „Passwort vergessen“."""
import re
import sqlite3
from pathlib import Path

import pytest

from ems import permissions as perm
from ems.config import SETTINGS_SECTIONS
from ems.db import Database
from tests.test_oemag import H, client  # noqa: F401  (Fixture)

UI = Path(__file__).parents[1] / "ems" / "static" / "app.mjs"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """Bremsen gegen Durchprobieren im Test abschalten."""
    import asyncio
    real = asyncio.sleep
    monkeypatch.setattr("ems.api.time.sleep", lambda s: None)
    monkeypatch.setattr("ems.api.asyncio.sleep", lambda s: real(0))


async def login(c, name, password=""):
    r = await c.post("/api/auth/login", json={"username": name, "password": password}, headers=H)
    return r.status_code


async def user_with(c, perms, name="anna"):
    """Modell mit diesen Rechten anlegen, Benutzer zuweisen und anmelden."""
    r = await c.post("/api/perm-models", json={"name": f"Modell {name}", "perms": perms}, headers=H)
    assert r.status_code == 200, r.text
    r = await c.post("/api/users", json={"username": name, "password": "geheim456", "role": r.json()["id"]}, headers=H)
    assert r.status_code == 200, r.text
    assert await login(c, name, "geheim456") == 200


# ---------------------------------------------------------------------- Vollständigkeit
def test_pages_match_ui():
    src = UI.read_text(encoding="utf-8")
    block = src[src.index("const PAGES = ["):src.index("];", src.index("const PAGES = ["))]
    ui = [(m[1], m[2], m[3]) for m in re.finditer(
        r'\["([a-z-]+)", "([^"]+)", "[^"]+", \w+, (?:true|false)(?:, "([a-z]+)")?\]', block)]
    assert ui == perm.PAGES


async def test_every_route_has_a_rule(client):  # noqa: F811
    """Neue Schnittstellen müssen einem Menüpunkt zugeordnet oder bewusst dem Administrator vorbehalten werden."""
    open_ = {"/api/auth/state", "/api/auth/setup", "/api/auth/login", "/api/auth/logout", "/api/auth/forgot", "/api/auth/reset",
             "/api/loxone/values", "/api/loxone/cmd/{cmd}/{value}"}           # eigene Prüfung bzw. ohne Anmeldung
    routes = {(m, r.path) for r in client._transport.app.routes if getattr(r, "methods", None)
              for m in r.methods if m != "HEAD" and r.path.startswith("/api/")}
    known = set(perm.RULES) | set(perm.RULES_READ) | perm.ADMIN_ONLY
    assert {x for x in routes if x[1] not in open_} - known == set()
    assert {x for x in known if x[1] not in open_ and x[1] != "/metrics"} - routes == set()
    assert {p for pages in perm.RULES.values() if pages != perm.ANY for p in pages} <= set(perm.PAGE_IDS)


async def test_every_route_checks_the_user(client):  # noqa: F811
    """Ohne Anmeldung kommt niemand an eine der Schnittstellen."""
    client.cookies.clear()
    for method, path in [*perm.RULES, *perm.RULES_READ, *perm.ADMIN_ONLY]:
        if path in ("/api/auth/state",):
            continue
        r = await client.request(method, re.sub(r"\{\w+\}", "1", path), headers=H)
        assert r.status_code == 401, (method, path, r.status_code)


def test_every_setting_belongs_to_a_page():
    assert set(perm.SECTIONS) == set(SETTINGS_SECTIONS)
    for name, s in perm.SECTIONS.items():
        if isinstance(s, dict):
            assert set(s) == set(SETTINGS_SECTIONS[name].model_fields), name


# ---------------------------------------------------------------------- Rechte
async def test_model_limits_reading_and_writing(client):  # noqa: F811
    await user_with(client, {"overview": "read", "control-pv": "write", "control-battery": "read", "energy": "none"})
    me = (await client.get("/api/auth/state")).json()["user"]
    assert me["perms"] == {"overview": "read", "control-pv": "write", "control-battery": "read"}
    assert me["role_name"] == "Modell anna"
    assert (await client.get("/api/status")).status_code == 200
    for path in ("/api/users", "/api/events", "/api/economy", "/api/system", "/api/system/backup", "/api/documents", "/api/logic"):
        assert (await client.get(path)).status_code == 403, path
    s = (await client.get("/api/settings")).json()
    assert set(s) == {"pv_control", "battery_control", "site"}
    put = lambda sec, body: client.put(f"/api/settings/{sec}", json=body, headers=H)  # noqa: E731
    assert (await put("pv_control", s["pv_control"])).status_code == 200
    r = await put("battery_control", s["battery_control"])
    assert r.status_code == 403 and "nur lesen" in r.json()["detail"]
    for sec in ("site", "system", "economy", "gibtsnicht"):
        assert (await put(sec, {})).status_code == 403, sec
    assert (await client.put("/api/devices/x/mode", json={"mode": "off"}, headers=H)).status_code == 403


async def test_shared_section_only_own_fields(client):  # noqa: F811
    inv = [{"label": "Anlage", "date": "2024-01-01", "amount": 1000}]
    eco = (await client.get("/api/settings")).json()["economy"]
    await client.put("/api/settings/economy", json={**eco, "investments": inv, "annual_costs": 50}, headers=H)
    await user_with(client, {"economy-costs": "write"})
    eco = (await client.get("/api/settings")).json()["economy"]
    assert set(eco) == {"cost_centers"}
    r = await client.put("/api/settings/economy", json={"cost_centers": [{"name": "Heizung"}], "annual_costs": 0,
                                                        "investments": []}, headers=H)
    assert r.status_code == 200 and set(r.json()) == {"cost_centers"}
    await login(client, "admin", "geheim123")
    eco = (await client.get("/api/settings")).json()["economy"]
    assert eco["annual_costs"] == 50 and len(eco["investments"]) == 1 and eco["cost_centers"][0]["name"] == "Heizung"


async def test_secrets_hidden_without_write(client):  # noqa: F811
    n = (await client.get("/api/settings")).json()["notify"]
    await client.put("/api/settings/notify", json={**n, "smtp_password": "sehrgeheim", "telegram_token": "tok123"}, headers=H)
    r = await client.post("/api/devices", json={"config": {"driver": "sunspec", "host": "192.0.2.1", "id": "a", "enabled": False,
                                                           "options": {"password": "geraetgeheim"}}}, headers=H)
    assert r.status_code == 200, r.text
    assert "geraetgeheim" in (await client.get("/api/devices")).text
    await user_with(client, {"alerts": "read", "devices": "read"})
    text = (await client.get("/api/settings")).text + (await client.get("/api/devices")).text \
        + (await client.get("/api/devices/a")).text
    assert "sehrgeheim" not in text and "tok123" not in text and "geraetgeheim" not in text and "ntfy_topic" in text
    assert "smtp_host" not in text                                  # Mailserver: nur der Administrator


async def test_models_manage(client):  # noqa: F811
    post = lambda **b: client.post("/api/perm-models", json=b, headers=H)  # noqa: E731
    assert (await post(name="Familie", perms={})).status_code == 400
    assert (await post(name="Familie", perms={"overview": "alles"})).status_code == 400
    mid = (await post(name=" Familie ", perms={"overview": "write", "users": "write", "setup": "write", "history": "write",
                                               "unbekannt": "write"})).json()["id"]
    assert (await post(name="familie", perms={"overview": "read"})).status_code == 400
    assert (await post(name="Betrachter", perms={"overview": "read"})).status_code == 400
    m = (await client.get("/api/perm-models")).json()
    assert [x["name"] for x in m["models"]] == ["Administrator", "Betrachter", "Familie"]
    # Benutzer verwalten und Einrichtung bleiben beim Administrator, Verlauf ist nur Anzeige
    assert m["models"][2]["perms"] == {"overview": "write", "users": "read", "history": "read"}
    assert (await client.put("/api/perm-models/viewer", json={"name": "x", "perms": {"overview": "read"}}, headers=H)).status_code == 400
    assert (await client.delete("/api/perm-models/admin", headers=H)).status_code == 400
    assert (await client.delete("/api/perm-models/m99", headers=H)).status_code == 404
    uid = (await client.post("/api/users", json={"username": "oma", "password": "geheim456", "role": mid}, headers=H)).json()["id"]
    assert (await client.delete(f"/api/perm-models/{mid}", headers=H)).status_code == 400      # noch zugewiesen
    # Änderung am Modell gilt sofort, auch für angemeldete Benutzer
    boss = dict(client.cookies)
    await login(client, "oma", "geheim456")
    oma = dict(client.cookies)
    client.cookies.clear(); client.cookies.update(boss)
    r = await client.put(f"/api/perm-models/{mid}", json={"name": "Familie", "perms": {"events": "read"}}, headers=H)
    assert r.status_code == 200
    client.cookies.clear(); client.cookies.update(oma)
    assert (await client.get("/api/status")).status_code == 403 and (await client.get("/api/events")).status_code == 200
    client.cookies.clear(); client.cookies.update(boss)
    assert (await client.put(f"/api/users/{uid}", json={"role": "m99"}, headers=H)).status_code == 400
    assert (await client.put(f"/api/users/{uid}", json={"role": "viewer"}, headers=H)).status_code == 200
    assert (await client.delete(f"/api/perm-models/{mid}", headers=H)).status_code == 200


async def test_wallbox_page_cannot_change_other_devices(client):  # noqa: F811
    await client.post("/api/devices", json={"config": {"driver": "sunspec", "host": "192.0.2.1", "id": "a"}}, headers=H)
    await user_with(client, {"control-wallbox": "write"})
    r = await client.put("/api/devices/a", json={"config": {"driver": "sunspec", "host": "192.0.2.9", "id": "a"}}, headers=H)
    assert r.status_code == 403
    assert (await client.delete("/api/devices/a", headers=H)).status_code == 403


async def test_nak_page_sees_no_invoices(client, tmp_path):  # noqa: F811
    from ems import documents as docs
    db = Database(tmp_path / "ems.db")
    meta = {"number": "1", "title": "Rechnung", "period_from": None, "period_to": None, "issued": None, "total_eur": 1, "info": {}}
    bill, _ = docs.add(db, b"%PDF-1", "estmk", meta, "r.pdf")
    plan, _ = docs.add(db, b"%PDF-2", "plant", {**meta, "number": None, "title": "Schema"}, "s.pdf")
    db.close()
    await user_with(client, {"control-nak": "write"})
    assert (await client.get(f"/api/documents/{plan}/file")).status_code == 200
    assert (await client.get(f"/api/documents/{bill}/file")).status_code == 403
    assert (await client.delete(f"/api/documents/{bill}", headers=H)).status_code == 403
    assert (await client.get("/api/documents")).status_code == 403
    assert (await client.post("/api/documents", content=b"%PDF-3", headers=H)).status_code == 403


# ---------------------------------------------------------------------- Benutzer ohne Passwort
async def test_user_without_password_reads_only(client):  # noqa: F811
    r = await client.post("/api/perm-models", json={"name": "Tablet", "perms": {"overview": "write", "control-pv": "write"}}, headers=H)
    role = r.json()["id"]
    add = lambda **b: client.post("/api/users", json=b, headers=H)  # noqa: E731
    assert (await add(username="x", role=role)).status_code == 400                       # Passwort vergessen einzugeben
    assert (await add(username="x", role="admin", no_password=True)).status_code == 400
    uid = (await add(username="tablet", role=role, no_password=True)).json()["id"]
    client.cookies.clear()
    assert "tablet" not in (await client.get("/api/auth/state")).text                    # Namen nicht verraten
    assert await login(client, "tablet", "irgendwas") == 401
    assert await login(client, "admin") == 401                                           # nur ohne Passwort angelegte
    assert await login(client, "tablet") == 200
    me = (await client.get("/api/auth/state")).json()
    assert me["user"]["guest"] and me["user"]["perms"] == {"overview": "read", "control-pv": "read"}
    assert (await client.get("/api/status")).status_code == 200
    s = (await client.get("/api/settings")).json()
    assert (await client.put("/api/settings/pv_control", json=s["pv_control"], headers=H)).status_code == 403
    # ein Gast darf sich kein Passwort geben und damit andere aussperren
    for method, path, body in (("PUT", "password", {"old_password": "", "new_password": "geheim999"}),
                               ("PUT", "account", {"password": "", "email": "a@example.org"}),
                               ("POST", "recovery", {"password": ""})):
        assert (await client.request(method, f"/api/auth/{path}", json=body, headers=H)).status_code == 400, path
    await login(client, "admin", "geheim123")
    assert (await client.put(f"/api/users/{uid}", json={"role": "admin"}, headers=H)).status_code == 400
    assert (await client.put(f"/api/users/{uid}", json={"password": "geheim456"}, headers=H)).status_code == 200
    assert await login(client, "tablet") == 401 and await login(client, "tablet", "geheim456") == 200
    assert not (await client.get("/api/auth/state")).json()["user"]["guest"]


# ---------------------------------------------------------------------- Passwort vergessen
async def test_reset_by_mail(client, monkeypatch):  # noqa: F811
    import asyncio
    sent = []
    monkeypatch.setattr("ems.notify.Notifier._email", lambda self, t, m, to=None: sent.append((to, m)))
    forgot = lambda n: client.post("/api/auth/forgot", json={"username": n}, headers=H)  # noqa: E731
    reset = lambda c, n="admin", p="ganzneu123": client.post(  # noqa: E731
        "/api/auth/reset", json={"username": n, "code": c, "new_password": p}, headers=H)
    assert (await forgot("admin")).status_code == 400                                    # kein Mailserver
    n = (await client.get("/api/settings")).json()["notify"]
    await client.put("/api/settings/notify", json={**n, "smtp_host": "mail.example.org", "email_from": "ems@example.org"}, headers=H)
    r = await client.put("/api/auth/account", json={"password": "falsch", "email": "chef@example.org"}, headers=H)
    assert r.status_code == 400
    for mail, code in (("kein at", 400), ("a@b.c\nBcc: x@y.z", 400), ("chef@example.org", 200)):
        r = await client.put("/api/auth/account", json={"password": "geheim123", "email": mail}, headers=H)
        assert r.status_code == code, mail
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert (await client.get("/api/auth/state")).json()["reset_mail"] is True
    assert (await forgot("gibtsnicht")).json() == (await forgot("ADMIN")).json() == {"ok": True}
    await forgot("admin")                                                                # gleich nochmals: keine zweite Mail
    for _ in range(2000):
        await asyncio.sleep(0)
        if sent:
            break
    assert len(sent) == 1 and sent[0][0] == "chef@example.org"
    code = re.search(r"Code: (\d{8})", sent[0][1])[1]
    assert (await reset(code, p="kurz")).status_code == 400                             # zählt nicht als Fehlversuch
    assert (await reset("00000000" if code != "00000000" else "1")).status_code == 400
    assert (await reset(code)).status_code == 200
    assert (await reset(code)).status_code == 400                                       # Code gilt nur einmal
    client.cookies.update(cookies)
    assert (await client.get("/api/auth/state")).json()["user"] is None                 # alte Sitzungen beendet
    assert await login(client, "admin", "geheim123") == 401 and await login(client, "admin", "ganzneu123") == 200


async def test_reset_code_tries_and_expiry(tmp_path, monkeypatch):
    from ems import auth as mod
    db = Database(tmp_path / "a.db")
    a = mod.Auth(db)
    a.create_user("admin", "geheim123", "admin", "chef@example.org")
    code = a.start_reset("admin")[2]
    bad = "11111111" if code != "11111111" else "22222222"
    assert [a.finish_reset("admin", bad, "neu45678") for _ in range(mod.RESET_TRIES)] == [None] * mod.RESET_TRIES
    assert a.finish_reset("admin", code, "neu45678") is None                             # gesperrt
    now = mod.time.time()
    monkeypatch.setattr(mod.time, "time", lambda: now + 61)
    code = a.start_reset("admin")[2]
    monkeypatch.setattr(mod.time, "time", lambda: now + 61 + mod.RESET_MINUTES * 60 + 1)
    assert a.finish_reset("admin", code, "neu45678") is None                             # abgelaufen
    db.close()


async def test_recovery_code(client):  # noqa: F811
    assert (await client.post("/api/auth/recovery", json={"password": "falsch"}, headers=H)).status_code == 400
    code = (await client.post("/api/auth/recovery", json={"password": "geheim123"}, headers=H)).json()["code"]
    assert re.fullmatch(r"([A-Z2-9]{5}-){3}[A-Z2-9]{5}", code)
    assert (await client.get("/api/users")).json()[0]["recovery"] is True
    client.cookies.clear()
    body = {"username": "admin", "code": code.lower().replace("-", " "), "new_password": "ganzneu123"}
    assert (await client.post("/api/auth/reset", json={**body, "code": "AAAAA" * 4}, headers=H)).status_code == 400
    assert (await client.post("/api/auth/reset", json=body, headers=H)).status_code == 200
    assert (await client.post("/api/auth/reset", json=body, headers=H)).status_code == 400
    assert await login(client, "admin", "ganzneu123") == 200
    assert (await client.get("/api/auth/state")).json()["user"]["recovery"] is False


# ---------------------------------------------------------------------- Bestand
def test_old_database_and_export(tmp_path):
    from ems.auth import Auth
    from ems.dbexport import export
    path = tmp_path / "alt.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL, "
                "role TEXT NOT NULL, created_at REAL, last_login REAL)")
    con.execute("INSERT INTO users VALUES(1,'alt','','admin',1,1)")
    con.commit(); con.close()
    db = Database(path)
    a = Auth(db)
    assert a.login("alt", "") is None                      # leeres Passwortfeld ist kein „Benutzer ohne Passwort“
    a.update_user(1, password="geheim123")
    a.new_recovery_code(1)
    mid = a.save_model("Familie Muster", {"overview": "read"})
    a.create_user("oma", None, mid, "oma@example.org")
    a.create_user("opa", "geheim456", mid, "opa@example.org")
    a.start_reset("opa")
    export(db, str(tmp_path / "x.gz"))
    db.close()
    import gzip
    raw = gzip.decompress((tmp_path / "x.gz").read_bytes())
    assert b"example.org" not in raw and b"Muster" not in raw and b"oma" not in raw
    (tmp_path / "x.db").write_bytes(raw)
    con = sqlite3.connect(tmp_path / "x.db")
    assert con.execute("SELECT COUNT(*) FROM users WHERE recovery_hash IS NOT NULL OR pw_hash<>''").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM pw_resets").fetchone()[0] == 0
    con.close()
