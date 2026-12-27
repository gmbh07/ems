"""Reihenfolge der Menüpunkte je Benutzer."""
from tests.test_oemag import H, client  # noqa: F401  (Fixture)


async def test_menu_order_per_user(client):  # noqa: F811
    async def state():
        return (await client.get("/api/auth/state")).json()["menu_order"]
    assert await state() == []
    r = await client.put("/api/auth/menu-order", json={"order": ["devices", "overview", "devices"]}, headers=H)
    assert r.status_code == 200, r.text
    assert await state() == ["devices", "overview"]
    assert (await client.put("/api/auth/menu-order", json={"order": ["<b>"]}, headers=H)).status_code == 422
    # anderer Benutzer: eigene Reihenfolge, auch mit „Nur Ansicht“
    await client.post("/api/users", json={"username": "gast", "password": "geheim456", "role": "viewer"}, headers=H)
    await client.post("/api/auth/login", json={"username": "gast", "password": "geheim456"}, headers=H)
    assert await state() == []
    assert (await client.put("/api/auth/menu-order", json={"order": ["history"]}, headers=H)).status_code == 200
    assert await state() == ["history"]
    assert (await client.put("/api/auth/menu-order", json={"order": []}, headers=H)).status_code == 200
    assert await state() == []


async def test_design_per_user(client):  # noqa: F811
    async def state():
        return (await client.get("/api/auth/state")).json()["design"]

    assert await state() == "neu"
    assert (await client.put("/api/auth/design", json={"design": "bunt"}, headers=H)).status_code == 422
    assert (await client.get("/api/auth/state")).json()["picture"] == "haus"
    assert (await client.put("/api/auth/design", json={"picture": "bild"}, headers=H)).status_code == 422
    assert (await client.put("/api/auth/design", json={"picture": "strom"}, headers=H)).status_code == 200
    assert await state() == "neu"                                       # das Bild ändert die Ansicht nicht
    assert (await client.put("/api/auth/design", json={"design": "klassisch"}, headers=H)).status_code == 200
    assert (await client.get("/api/auth/state")).json()["picture"] == "strom"
    assert await state() == "klassisch"
    assert (await client.put("/api/auth/design", json={"design": "neu"}, headers=H)).status_code == 200
    assert await state() == "neu"
