"""Benutzer und Anmeldung: Administrator (alles) und Betrachter (nur lesen).

Passwörter werden mit scrypt gehasht. Sitzungen liegen in der Datenbank (nur der Hash des Tokens).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from .db import Database

SESSION_DAYS = 30
ROLES = ("admin", "viewer")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    h = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, h = stored.split("$")
        calc = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                              dklen=len(base64.b64decode(h)))
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, db: Database):
        self.db = db

    def validate_new(self, username: str, password: str, role: str) -> None:
        if not username or len(username) > 64 or not username.replace(".", "").replace("-", "").replace("_", "").isalnum():
            raise ValueError("Benutzername: nur Buchstaben, Ziffern, Punkt, Binde- und Unterstrich")
        if len(password) < 8:
            raise ValueError("Das Passwort muss mindestens 8 Zeichen lang sein")
        if role not in ROLES:
            raise ValueError("Ungültige Rolle")

    def create_user(self, username: str, password: str, role: str = "viewer") -> int:
        self.validate_new(username, password, role)
        if self.db.one("SELECT id FROM users WHERE lower(username)=lower(?)", (username,)):
            raise ValueError("Benutzername ist bereits vergeben")
        cur = self.db.execute("INSERT INTO users(username,pw_hash,role,created_at) VALUES(?,?,?,?)",
                              (username, hash_password(password), role, time.time()))
        return cur.lastrowid

    def list_users(self) -> list[dict]:
        return self.db.query("SELECT id, username, role, created_at, last_login FROM users ORDER BY username")

    def update_user(self, user_id: int, password: str | None = None, role: str | None = None) -> None:
        if role is not None:
            if role not in ROLES:
                raise ValueError("Ungültige Rolle")
            if role != "admin" and self._is_last_admin(user_id):
                raise ValueError("Der letzte Administrator kann nicht herabgestuft werden")
            self.db.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
        if password is not None:
            if len(password) < 8:
                raise ValueError("Das Passwort muss mindestens 8 Zeichen lang sein")
            self.db.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_password(password), user_id))
            self.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def delete_user(self, user_id: int) -> None:
        if self._is_last_admin(user_id):
            raise ValueError("Der letzte Administrator kann nicht gelöscht werden")
        self.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        self.db.execute("DELETE FROM users WHERE id=?", (user_id,))

    def _is_last_admin(self, user_id: int) -> bool:
        u = self.db.one("SELECT role FROM users WHERE id=?", (user_id,))
        if not u or u["role"] != "admin":
            return False
        return self.db.one("SELECT COUNT(*) n FROM users WHERE role='admin'")["n"] <= 1

    def login(self, username: str, password: str) -> str | None:
        u = self.db.one("SELECT * FROM users WHERE lower(username)=lower(?)", (username,))
        if not u or not verify_password(password, u["pw_hash"]):
            return None
        token = secrets.token_urlsafe(32)
        now = time.time()
        self.db.execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
                        (_token_hash(token), u["id"], now, now + SESSION_DAYS * 86400))
        self.db.execute("UPDATE users SET last_login=? WHERE id=?", (now, u["id"]))
        self.db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        return token

    def logout(self, token: str) -> None:
        self.db.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))

    def user_for_token(self, token: str | None) -> dict | None:
        if not token:
            return None
        return self.db.one(
            "SELECT u.id, u.username, u.role FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash=? AND s.expires_at > ?", (_token_hash(token), time.time()))
