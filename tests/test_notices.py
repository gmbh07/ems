"""Hinweise bestätigen und Meldungsarchiv."""
from tests.test_oemag import H, client  # noqa: F401  (Fixture)

U = "/api/notices"


async def test_ack_archive_and_restore(client):  # noqa: F811
    n = {"key": "gap:2024-01-01:2025-01-01", "title": "Abweichung 2024", "text": "Text", "value": -123.0}
    assert (await client.get(U)).json() == []
    assert (await client.put(U, json=n, headers=H)).status_code == 200
    assert (await client.put(U, json={**n, "value": -300.0}, headers=H)).status_code == 200    # erneut bestätigt: ersetzt
    lst = (await client.get(U)).json()
    assert len(lst) == 1 and lst[0]["value"] == -300.0 and lst[0]["ts"] and lst[0]["username"]
    # Betrachter: Archiv lesen, aber nichts bestätigen
    await client.post("/api/users", json={"username": "gast", "password": "geheim456", "role": "viewer"}, headers=H)
    admin = dict(client.cookies)
    await client.post("/api/auth/login", json={"username": "gast", "password": "geheim456"}, headers=H)
    assert len((await client.get(U)).json()) == 1
    assert (await client.put(U, json=n, headers=H)).status_code == 403
    assert (await client.delete(U, params={"key": n["key"]}, headers=H)).status_code == 403
    client.cookies.clear()
    client.cookies.update(admin)
    assert (await client.delete(U, params={"key": n["key"]}, headers=H)).status_code == 200
    assert (await client.delete(U, params={"key": n["key"]}, headers=H)).status_code == 404
    assert (await client.get(U)).json() == []
