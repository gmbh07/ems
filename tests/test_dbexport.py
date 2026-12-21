"""Analyse-Export der Datenbank ohne Zugangsdaten (erfundene Werte)."""
import gzip
import json
import sqlite3

from ems.db import Database
from ems.dbexport import clean, export


def test_clean_removes_secrets_but_keeps_data():
    d = {"host": "192.0.2.5", "password": "x", "user": "u", "nested": {"api_key": "k", "token": "t", "kwp": 9.5},
         "list": [{"smtp_password": "p", "smtp_user": "u", "email_to": "a@example.org", "to": "a"}], "key": "pv", "empty_password": "", "price_ct": 12.3}
    c = clean(d)
    assert c["password"] == c["user"] == c["nested"]["api_key"] == c["nested"]["token"] == "<entfernt>"
    assert c["list"][0]["smtp_password"] == c["list"][0]["smtp_user"] == c["list"][0]["email_to"] == "<entfernt>"
    assert c["list"][0]["to"] == "a"
    assert c["host"] == "192.0.2.5" and c["key"] == "pv" and c["nested"]["kwp"] == 9.5 and c["empty_password"] == ""


def test_export_strips_credentials_keeps_energy(tmp_path):
    db = Database(str(tmp_path / "e.db"))
    db.execute("INSERT INTO users(username, pw_hash, role) VALUES('maxmuster', 'hash', 'admin')")
    db.execute("INSERT INTO sessions(token_hash, user_id) VALUES('abc', 1)")
    db.set_meta("egaustria.token", "geheim")
    db.set_meta("eginfo.password", "geheim")
    db.set_meta("smart1.apikey", "geheim")
    db.set_meta("zero.paid", json.dumps({"2026-08": 1}))
    db.execute("INSERT INTO settings(section, data) VALUES('notify', ?)", (json.dumps({"smtp_password": "geheim", "smtp_port": 587}),))
    db.execute("INSERT INTO devices(id, name, config, series_id) VALUES('d1', 'WR', ?, 's1')",
               (json.dumps({"host": "192.0.2.7", "password": "geheim"}),))
    db.executemany("INSERT INTO energy(key, bucket, wh) VALUES(?,?,?)", [("site:pv", 3600 * i, 100.0) for i in range(50)])
    db.execute("INSERT INTO series(key, ts, avg, min, max) VALUES('site:pv_power', 0, 1, 1, 1)")
    out = str(tmp_path / "x.db.gz")
    info = export(db, out, {"economy": {"investments": [{"amount": 1000}]}, "eginfo": {"password": "geheim"}})
    raw = gzip.open(out).read()
    assert b"geheim" not in raw and b"maxmuster" not in raw            # auch nicht in freien Seiten (VACUUM)
    (tmp_path / "x.db").write_bytes(raw)
    con = sqlite3.connect(str(tmp_path / "x.db"))
    assert con.execute("SELECT COUNT(*) FROM energy").fetchone()[0] == 50
    assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    assert con.execute("SELECT username, pw_hash FROM users").fetchone() == ("admin1", "")
    assert con.execute("SELECT value FROM meta WHERE key='zero.paid'").fetchone()[0]
    assert json.loads(con.execute("SELECT data FROM settings").fetchone()[0])["smtp_port"] == 587
    cfg = json.loads(con.execute("SELECT value FROM export_info WHERE key='config'").fetchone()[0])
    assert cfg["economy"]["investments"][0]["amount"] == 1000 and cfg["eginfo"]["password"] == "<entfernt>"
    assert info["sessions"] == 1 and "egaustria.token" in info["meta_dropped"]
    out2 = str(tmp_path / "y.db.gz")
    export(db, out2, series=False)
    (tmp_path / "y.db").write_bytes(gzip.open(out2).read())
    assert sqlite3.connect(str(tmp_path / "y.db")).execute("SELECT COUNT(*) FROM series").fetchone()[0] == 0
