"""Update aus der Weboberfläche: Anforderung, Status, Prüfung gegen GitHub (nachgebildet)."""
import json

import httpx
import pytest

from ems import __version__, updater

REAL_CLIENT = httpx.AsyncClient


@pytest.fixture
def env(tmp_path, monkeypatch):
    app, state = tmp_path / "opt", tmp_path / "state"
    app.mkdir()
    state.mkdir()
    unit = tmp_path / "ems-update.path"
    monkeypatch.setattr(updater, "APP_DIR", app)
    monkeypatch.setattr(updater, "STATE_DIR", state)
    monkeypatch.setattr(updater, "PATH_UNIT", unit)
    return app, state, unit


def fake_github(monkeypatch, sha, version):
    def handler(req: httpx.Request):
        if req.url.host == "api.github.com":
            assert req.url.path == "/repos/gmbh07/ems/commits/main"
            return httpx.Response(200, json={"sha": sha, "commit": {"message": "Neue Funktion\n\nDetails",
                                                                    "committer": {"date": "2026-12-17T10:00:00Z"}}})
        return httpx.Response(200, text=f'__version__ = "{version}"\n')
    monkeypatch.setattr(updater.httpx, "AsyncClient",
                        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))


def test_not_supported_without_systemd_unit(env):
    u = updater.Updater()
    st = u.status()
    assert st["supported"] is False and "ems-setup" in st["reason"]
    with pytest.raises(RuntimeError):
        u.request()


def test_request_and_status(env):
    app, state, unit = env
    unit.write_text("[Path]\n")
    (app / "install-info.json").write_text(json.dumps({"repo": "https://github.com/gmbh07/ems.git",
                                                       "branch": "main", "commit": "a" * 40}))
    u = updater.Updater()
    assert u.status()["installed"]["commit"] == "a" * 40
    u.request()
    assert (state / "update-request").exists()
    assert u.status()["update"]["state"] == "requested"
    with pytest.raises(RuntimeError):                 # nicht doppelt starten
        u.request()
    (state / "update-request").unlink()
    (state / "update.status").write_text('{"state": "ok", "time": 1, "message": "Update abgeschlossen"}')
    (state / "update.log").write_text("\x1b[1;92m✓\x1b[m Dienst ems läuft\n")
    st = u.status()
    assert st["update"]["state"] == "ok" and st["log"] == "✓ Dienst ems läuft\n"


async def test_check_detects_new_commit(env, monkeypatch):
    app, _, _ = env
    (app / "install-info.json").write_text(json.dumps({"repo": "https://github.com/gmbh07/ems.git",
                                                       "branch": "main", "commit": "a" * 40}))
    u = updater.Updater()
    fake_github(monkeypatch, "b" * 40, "9.9.9")
    r = await u.check(force=True)
    assert r["available"] is True and r["version"] == "9.9.9" and r["subject"] == "Neue Funktion"
    fake_github(monkeypatch, "a" * 40, __version__)
    assert (await u.check(force=True))["available"] is False


async def test_check_without_install_info_uses_version(env, monkeypatch):
    u = updater.Updater()
    fake_github(monkeypatch, "c" * 40, __version__)
    assert (await u.check(force=True))["available"] is False
    fake_github(monkeypatch, "c" * 40, "99.0.0")
    assert (await u.check(force=True))["available"] is True


def test_rollback_request_history_and_backups(env):
    app, state, unit = env
    unit.write_text("[Path]\n")
    (app / "install-info.json").write_text(json.dumps({"repo": "https://github.com/gmbh07/ems.git",
                                                       "branch": "main", "commit": "a" * 40}))
    (state / "backups").mkdir()
    (state / "backups" / "ems-20261218-101500-bbbbbbb.db").write_bytes(b"x")
    (state / "update-history.json").write_text(json.dumps([
        {"commit": "b" * 40, "subject": "Vorher", "version": "1.0", "backup": "ems-20261218-101500-bbbbbbb.db"},
        {"commit": "c" * 40, "subject": "Älter", "backup": "ems-weg.db"},
        {"commit": "kein-sha"}]))
    u = updater.Updater()
    h = u.history()
    assert [x["commit"] for x in h] == ["b" * 40, "c" * 40]
    assert h[0]["backup"] == "ems-20261218-101500-bbbbbbb.db" and h[1]["backup"] is None   # Sicherung fehlt
    for bad in ({"commit": "xyz"}, {"commit": "a" * 40}, {"commit": "b" * 40, "restore_db": "../ems.db"}):
        with pytest.raises(ValueError):
            u.request("rollback", **bad)
    u.request("rollback", "B" * 40, "ems-20261218-101500-bbbbbbb.db")
    job = json.loads((state / "update-action.json").read_text())
    assert job == {"action": "rollback", "commit": "b" * 40, "restore_db": "ems-20261218-101500-bbbbbbb.db"}
    assert (state / "update-request").exists()


def test_update_script_syntax():
    import subprocess
    from pathlib import Path
    script = Path(__file__).resolve().parent.parent / "deploy" / "update.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0


async def test_changes_between_versions(env, monkeypatch):
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    calls = []

    def commit(sha, msg):
        return {"sha": sha, "commit": {"message": msg, "committer": {"date": "2026-12-19T10:00:00Z"}}}

    def handler(req: httpx.Request):
        calls.append(req.url.path)
        if req.url.path == f"/repos/gmbh07/ems/compare/{a}...{c}":
            return httpx.Response(200, json={"status": "ahead", "total_commits": 2, "commits": [
                commit(b, "Erste Änderung\n\n- Punkt eins\n  mit Folgezeile\n\nCo-Authored-By: X <x@y>"),
                commit(c, "Zweite Änderung")]})
        if req.url.path == f"/repos/gmbh07/ems/compare/{c}...{a}":
            return httpx.Response(200, json={"status": "behind", "commits": []})
        return httpx.Response(404)

    monkeypatch.setattr(updater.httpx, "AsyncClient",
                        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    up = updater.Updater()
    ch = await up.changes(a, c)
    assert ch["direction"] == "ahead" and ch["total"] == 2
    assert [x["subject"] for x in ch["commits"]] == ["Zweite Änderung", "Erste Änderung"]      # neueste zuerst
    assert ch["commits"][1]["body"] == ["- Punkt eins", "  mit Folgezeile"]                    # ohne Trailer
    # Rückkehr: Änderungen, die entfallen
    back = await up.changes(c, a)
    assert back["direction"] == "behind" and len(back["commits"]) == 2
    n = len(calls)
    await up.changes(a, c)
    assert len(calls) == n                                                                    # zwischengespeichert
    with pytest.raises(ValueError):
        await up.changes("main; rm", c)
