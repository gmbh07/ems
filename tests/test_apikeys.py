"""Mehrere benannte API-Keys für externe Systeme."""
from ems.app import EmsApp
from ems.config import Config
from tests.test_oemag import H, client  # noqa: F401  (Fixture)

U = "/api/system/api_keys"


async def test_named_keys_deleted_individually(client):  # noqa: F811
    a = (await client.post(U, json={"name": " Home  Assistant "}, headers=H)).json()
    b = (await client.post(U, json={"name": "Vermarkter"}, headers=H)).json()
    assert a["name"] == "Home Assistant" and a["key"] != b["key"]
    assert (await client.post(U, json={"name": "home assistant"}, headers=H)).status_code == 400   # Name vergeben
    assert (await client.post(U, json={"name": "  "}, headers=H)).status_code == 400
    lst = (await client.get(U)).json()["keys"]
    assert [k["name"] for k in lst] == ["Home Assistant", "Vermarkter"] and lst[0]["last_used"] is None
    assert a["key"] not in str(lst) and lst[0]["hint"] == a["key"][-4:]

    async def get(key, path="/api/status"):
        return (await client.get(path, headers={"X-API-Key": key})).status_code
    assert await get(a["key"]) == await get(b["key"]) == 200
    assert await get(a["key"], U) == 403                                   # Schlüssel verwalten nur als Administrator
    assert await get("ungültig".encode()) == 401
    assert (await client.get(U)).json()["keys"][0]["last_used"]
    assert (await client.put(f"{U}/{b['id']}", json={"name": "Direktvermarkter"}, headers=H)).status_code == 200
    assert (await client.delete(f"{U}/{a['id']}", headers=H)).status_code == 200
    assert await get(a["key"]) == 401 and await get(b["key"]) == 200
    assert (await client.delete(f"{U}/{a['id']}", headers=H)).status_code == 404
    assert [k["name"] for k in (await client.get(U)).json()["keys"]] == ["Direktvermarkter"]


async def test_old_single_key_is_adopted(tmp_path):
    raw = {"database": str(tmp_path / "e.db"), "system": {"demo_port": 5341}}
    app = EmsApp(Config.model_validate(raw), raw)
    app.db.set_setting("system", {**app.cfg.system.model_dump(), "api_key": "alter-schluessel-1234567"})
    app.db.set_meta("initialized", "1")                                    # bestehende Installation
    app.db.close()
    for _ in range(2):                                                     # auch nach dem zweiten Start nur einmal
        app = EmsApp(Config.model_validate(raw), raw)
        await app.start()
        assert [k["name"] for k in app.auth.list_keys()] == ["Bisheriger API-Key"]
        assert app.auth.key_for("alter-schluessel-1234567") and app.cfg.system.api_key is None
        await app.stop()
