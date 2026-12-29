"""SQLite-Datenbank: Einstellungen, Geräte, Benutzer, Langzeitstatistik, Alarme, Ereignisse.

Archiv-Prinzip:
  * Geräte werden nie hart gelöscht, nur als gelöscht markiert (deleted_at).
  * Messreihen hängen an einer series_id, nicht an der Geräte-ID. Ein Ersatzgerät kann die
    series_id seines Vorgängers übernehmen. Die Statistik läuft dann nahtlos weiter.
  * Anlagenwerte (Netz, PV, Batterie, Verbrauch) sind geräteunabhängig gespeichert.

Verbindungen: Geschrieben wird über eine gemeinsame Verbindung (_conn, mit Sperre). Gelesen wird über eigene
Verbindungen (WAL): Eine große Auswertung hält so weder die Regelung noch das Speichern auf.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS settings(section TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at REAL);
CREATE TABLE IF NOT EXISTS devices(
  id TEXT PRIMARY KEY, name TEXT, driver TEXT, kind TEXT, config TEXT NOT NULL,
  series_id TEXT NOT NULL, demo INTEGER DEFAULT 0,
  created_at REAL, updated_at REAL, deleted_at REAL);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
  role TEXT NOT NULL, created_at REAL, last_login REAL, email TEXT, recovery_hash TEXT);
CREATE TABLE IF NOT EXISTS perm_models(id INTEGER PRIMARY KEY, name TEXT NOT NULL, perms TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pw_resets(user_id INTEGER PRIMARY KEY, code_hash TEXT NOT NULL, created_at REAL, expires_at REAL,
  tries INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
  created_at REAL, expires_at REAL);
CREATE TABLE IF NOT EXISTS api_keys(id INTEGER PRIMARY KEY, name TEXT NOT NULL, key_hash TEXT UNIQUE NOT NULL,
  hint TEXT, created_at REAL, last_used REAL);
CREATE TABLE IF NOT EXISTS notices(key TEXT PRIMARY KEY, title TEXT NOT NULL, text TEXT, sig TEXT, value REAL,
  ts REAL, username TEXT);
CREATE TABLE IF NOT EXISTS energy(key TEXT NOT NULL, bucket INTEGER NOT NULL, wh REAL NOT NULL,
  PRIMARY KEY(key, bucket)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS series(key TEXT NOT NULL, ts INTEGER NOT NULL, avg REAL, min REAL, max REAL,
  PRIMARY KEY(key, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, name TEXT, device_id TEXT, metric TEXT, op TEXT, threshold REAL,
  hysteresis REAL DEFAULT 0, delay_s REAL DEFAULT 0, enabled INTEGER DEFAULT 1,
  active INTEGER DEFAULT 0, since REAL, last_value REAL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, level TEXT, title TEXT,
  message TEXT, device_id TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS prices(key TEXT NOT NULL, ts INTEGER NOT NULL, ct REAL NOT NULL, source TEXT,
  PRIMARY KEY(key, ts)) WITHOUT ROWID;
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db")
        self._read_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="db-read")
        self._readers: list[sqlite3.Connection] = []     # freie Leseverbindungen (höchstens so viele wie Threads)
        self._closed = False
        self._tx_thread: int | None = None               # Thread mit offener Transaktion (sieht nur dort seine Änderungen)
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(users)")}
            for col in ("email", "recovery_hash"):           # Datenbanken früherer Versionen
                if col not in have:
                    self._conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")

    # ------------------------------------------------------------------ Grundfunktionen
    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def sync(self) -> None:
        """Bisherige Änderungen sofort fest auf den Datenträger schreiben. Messwerte brauchen das nicht (nach einem
        Stromausfall fehlen höchstens die letzten Sekunden), eine gerade gespeicherte Einstellung schon."""
        try:
            self.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        except sqlite3.Error as exc:                 # z. B. gerade gesperrt: SQLite holt es selbst nach
            log.debug("Checkpoint: %s", exc)

    def executemany(self, sql: str, rows) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            self._tx_thread = threading.get_ident()
            try:
                self._conn.executemany(sql, rows)
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:        # bei vollem Datenträger rollt SQLite teils selbst zurück
                    self._conn.execute("ROLLBACK")
                raise
            finally:
                self._tx_thread = None

    def _fetch(self, sql: str, params=()) -> tuple[list[str], list[tuple]]:
        """Lesen: Spaltennamen und Zeilen. Innerhalb einer Transaktion und bei „:memory:“ über die Hauptverbindung."""
        if self.path == ":memory:" or self._tx_thread == threading.get_ident():
            with self._lock:
                cur = self._conn.execute(sql, params)
                return [d[0] for d in cur.description or ()], cur.fetchall()
        try:
            con = self._readers.pop()
        except IndexError:
            con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            con.execute("PRAGMA query_only=ON")
        try:
            cur = con.execute(sql, params)
            return [d[0] for d in cur.description or ()], cur.fetchall()
        finally:
            if self._closed:
                con.close()
            else:
                self._readers.append(con)

    def query(self, sql: str, params=()) -> list[dict]:
        cols, rows = self._fetch(sql, params)
        return [dict(zip(cols, r)) for r in rows]

    def rows(self, sql: str, params=()) -> list[tuple]:
        """Wie query, aber als Tupel – für Auswertungen mit vielen Zeilen deutlich schneller."""
        return self._fetch(sql, params)[1]

    def keys(self, table: str, prefix: str = "") -> list[str]:
        """Vorhandene Schlüssel von energy bzw. series. Springt im Index von einem zum nächsten (DISTINCT läse die
        ganze Tabelle)."""
        out: list[str] = []
        cur = prefix
        op = ">="
        while (r := self.rows(f"SELECT key FROM {table} WHERE key {op} ? ORDER BY key LIMIT 1", (cur,))) \
                and r[0][0].startswith(prefix):
            cur, op = r[0][0], ">"
            out.append(cur)
        return out

    def one(self, sql: str, params=()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    async def run(self, fn, *args):
        """Funktion im Datenbank-Thread ausführen, der Reihe nach (blockiert die Regelung nicht)."""
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    async def read(self, fn, *args):
        """Auswertung (nur lesen) in einem eigenen Thread: weder das Speichern noch andere Abfragen warten darauf."""
        return await asyncio.get_running_loop().run_in_executor(self._read_pool, fn, *args)

    def close(self) -> None:
        self._read_pool.shutdown(wait=False, cancel_futures=True)
        self._pool.shutdown(wait=True)                   # noch wartende Messwerte speichern
        self._closed = True
        while self._readers:
            self._readers.pop().close()
        with self._lock:
            self._conn.close()

    def backup(self, target: str) -> None:
        """Vollständige Kopie. Eigene Verbindung: Das Kopieren dauert bei großen Datenbanken Sekunden."""
        dst = sqlite3.connect(target)
        try:
            if self.path == ":memory:":
                with self._lock:
                    self._conn.backup(dst)
            else:
                src = sqlite3.connect(self.path)
                try:
                    src.backup(dst)
                finally:
                    src.close()
        finally:
            dst.close()

    # ------------------------------------------------------------------ Meta
    def get_meta(self, key: str, default=None):
        r = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return r["value"] if r else default

    def set_meta(self, key: str, value) -> None:
        self.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, str(value)))

    # ------------------------------------------------------------------ Einstellungen
    def get_settings(self) -> dict[str, dict]:
        return {r["section"]: json.loads(r["data"]) for r in self.query("SELECT section, data FROM settings")}

    def set_setting(self, section: str, data: dict) -> None:
        self.execute("INSERT INTO settings(section,data,updated_at) VALUES(?,?,?) "
                     "ON CONFLICT(section) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                     (section, json.dumps(data), time.time()))
        self.sync()

    # ------------------------------------------------------------------ Geräte
    @staticmethod
    def new_id() -> str:
        return "d" + secrets.token_hex(4)

    def list_devices(self, include_deleted: bool = False) -> list[dict]:
        sql = "SELECT * FROM devices" + ("" if include_deleted else " WHERE deleted_at IS NULL") + " ORDER BY created_at"
        rows = self.query(sql)
        for r in rows:
            r["config"] = json.loads(r["config"])
        return rows

    def get_device(self, dev_id: str) -> dict | None:
        r = self.one("SELECT * FROM devices WHERE id=?", (dev_id,))
        if r:
            r["config"] = json.loads(r["config"])
        return r

    def add_device(self, config: dict, series_id: str | None = None, demo: bool = False) -> str:
        dev_id = config.get("id") or self.new_id()
        config = {**config, "id": dev_id}
        now = time.time()
        self.execute("INSERT INTO devices(id,name,driver,kind,config,series_id,demo,created_at,updated_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?)",
                     (dev_id, config.get("name") or dev_id, config["driver"], config.get("kind"),
                      json.dumps(config), series_id or dev_id, 1 if demo else 0, now, now))
        self.sync()
        return dev_id

    def update_device(self, dev_id: str, config: dict) -> None:
        self.execute("UPDATE devices SET name=?, driver=?, kind=?, config=?, updated_at=? WHERE id=?",
                     (config.get("name") or dev_id, config["driver"], config.get("kind"),
                      json.dumps({**config, "id": dev_id}), time.time(), dev_id))
        self.sync()

    def delete_device(self, dev_id: str) -> None:
        """Gerät aus dem Betrieb nehmen – Messdaten bleiben im Archiv."""
        self.execute("UPDATE devices SET deleted_at=? WHERE id=? AND deleted_at IS NULL", (time.time(), dev_id))

    def purge_device(self, dev_id: str) -> None:
        """Gerät inklusive Messdaten endgültig entfernen (nur Demo-Geräte)."""
        r = self.get_device(dev_id)
        if not r:
            return
        sid = r["series_id"]
        others = self.one("SELECT COUNT(*) n FROM devices WHERE series_id=? AND id<>?", (sid, dev_id))["n"]
        with self._lock:
            self._conn.execute("DELETE FROM devices WHERE id=?", (dev_id,))
            if not others:
                self._conn.execute("DELETE FROM energy WHERE key LIKE ?", (f"dev:{sid}:%",))
                self._conn.execute("DELETE FROM series WHERE key LIKE ?", (f"dev:{sid}:%",))

    def series_names(self) -> dict[str, dict]:
        """series_id -> Name, Typ und Status (das jüngste Gerät der Reihe bestimmt den Namen)."""
        out: dict[str, dict] = {}
        for r in self.query("SELECT id, name, kind, series_id, deleted_at, created_at FROM devices ORDER BY created_at"):
            out[r["series_id"]] = {"name": r["name"], "kind": r["kind"], "device_id": r["id"],
                                   "deleted": r["deleted_at"] is not None}
        return out

    # ------------------------------------------------------------------ Benutzer
    def count_users(self) -> int:
        return self.one("SELECT COUNT(*) n FROM users")["n"]

    # ------------------------------------------------------------------ Ereignisse
    def add_event(self, level: str, title: str, message: str = "", device_id: str | None = None) -> None:
        self.execute("INSERT INTO events(ts,level,title,message,device_id) VALUES(?,?,?,?,?)",
                     (time.time(), level, title, message, device_id))
        self.execute("DELETE FROM events WHERE id IN (SELECT id FROM events ORDER BY ts DESC LIMIT -1 OFFSET 2000)")
