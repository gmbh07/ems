"""Benutzer und Anmeldung. Was ein Benutzer darf, bestimmt sein Berechtigungsmodell (permissions.py).

users.role: "admin", "viewer" (beide fest eingebaut) oder "m<Nummer>" für ein eigenes Modell.
Passwörter werden mit scrypt gehasht. Sitzungen liegen in der Datenbank (nur der Hash des Tokens).
Benutzer ohne Passwort (pw_hash = NO_PASSWORD) dürfen immer nur lesen, egal was ihr Modell erlaubt.
Passwort vergessen: Code per E-Mail oder ein vorher erzeugter Wiederherstellungscode (gespeichert nur als Hash).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time

from . import permissions
from .db import Database

SESSION_DAYS = 30
NO_PASSWORD = "none"                         # nicht leer: bereinigte Kopien der Datenbank haben leere Passwörter
RESET_MINUTES, RESET_TRIES = 15, 5           # Code per E-Mail: Gültigkeit und Fehlversuche
RESET_PAUSE_S = 60                           # frühestens dann ein neuer Code
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"        # ohne 0/O und 1/I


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
        self._check_password(password)
        self._check_role(role)

    @staticmethod
    def _check_password(password: str) -> None:
        if len(password) < 8:
            raise ValueError("Das Passwort muss mindestens 8 Zeichen lang sein")

    def _check_role(self, role: str) -> None:
        if role not in permissions.BUILTIN and self.model(role) is None:
            raise ValueError("Unbekanntes Berechtigungsmodell")

    def _check_email(self, email: str | None, own_id: int | None = None) -> str | None:
        email = (email or "").strip()
        if not email:
            return None
        if len(email) > 254 or not re.fullmatch(r"[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+", email):
            raise ValueError("Bitte eine gültige E-Mail-Adresse angeben")
        return email

    # ------------------------------------------------------------------ Berechtigungsmodelle
    def models(self) -> list[dict]:
        used = {r["role"]: r["n"] for r in self.db.query("SELECT role, COUNT(*) n FROM users GROUP BY role")}
        own = [{"id": f"m{r['id']}", "name": r["name"], "perms": json.loads(r["perms"]), "builtin": False}
               for r in self.db.query("SELECT id, name, perms FROM perm_models ORDER BY name COLLATE NOCASE")]
        return [{**m, "users": used.get(m["id"], 0)}
                for m in [*({"id": k, **v, "builtin": True} for k, v in permissions.BUILTIN.items()), *own]]

    def model(self, role: str) -> dict | None:
        if role in permissions.BUILTIN:
            return permissions.BUILTIN[role]
        if not re.fullmatch(r"m\d{1,9}", role or ""):
            return None
        r = self.db.one("SELECT name, perms FROM perm_models WHERE id=?", (int(role[1:]),))
        return {"name": r["name"], "perms": json.loads(r["perms"])} if r else None

    def save_model(self, name: str, perms: dict, model_id: str | None = None) -> str:
        name = " ".join((name or "").split())
        if not name or len(name) > 60:
            raise ValueError("Bitte einen Namen mit höchstens 60 Zeichen angeben, z. B. „Familie“")
        if any(m["name"].casefold() == name.casefold() and m["id"] != model_id for m in self.models()):
            raise ValueError("Es gibt schon ein Berechtigungsmodell mit diesem Namen")
        data = json.dumps(permissions.clean_perms(perms))
        if model_id is None:
            return f"m{self.db.execute('INSERT INTO perm_models(name, perms) VALUES(?,?)', (name, data)).lastrowid}"
        self._own_model(model_id)
        self.db.execute("UPDATE perm_models SET name=?, perms=? WHERE id=?", (name, data, int(model_id[1:])))
        return model_id

    def _own_model(self, model_id: str) -> None:
        if model_id in permissions.BUILTIN:
            raise ValueError("Dieses Modell ist fest eingebaut. Zum Anpassen eine Kopie anlegen.")
        if self.model(model_id) is None:
            raise KeyError(model_id)

    def delete_model(self, model_id: str) -> None:
        self._own_model(model_id)
        n = self.db.one("SELECT COUNT(*) n FROM users WHERE role=?", (model_id,))["n"]
        if n:
            raise ValueError(f"Das Modell ist noch {n} Benutzer{'n' if n > 1 else ''} zugewiesen")
        self.db.execute("DELETE FROM perm_models WHERE id=?", (int(model_id[1:]),))

    # ------------------------------------------------------------------ Benutzer
    def create_user(self, username: str, password: str | None, role: str = "viewer", email: str | None = None) -> int:
        """password None = Benutzer ohne Passwort (nur lesen)."""
        self.validate_new(username, "x" * 8 if password is None else password, role)
        if password is None and role == "admin":
            raise ValueError("Ein Administrator braucht ein Passwort")
        email = self._check_email(email)
        if self.db.one("SELECT id FROM users WHERE lower(username)=lower(?)", (username,)):
            raise ValueError("Benutzername ist bereits vergeben")
        cur = self.db.execute("INSERT INTO users(username,pw_hash,role,created_at,email) VALUES(?,?,?,?,?)",
                              (username, NO_PASSWORD if password is None else hash_password(password), role,
                               time.time(), email))
        self.db.sync()
        return cur.lastrowid

    def list_users(self) -> list[dict]:
        names = {m["id"]: m["name"] for m in self.models()}
        return [{**u, "role_name": names.get(u["role"], "–"), "no_password": bool(u["no_password"]),
                 "recovery": bool(u["recovery"])} for u in self.db.query(
            "SELECT id, username, role, created_at, last_login, email, pw_hash=? AS no_password, "
            "recovery_hash IS NOT NULL AS recovery FROM users ORDER BY username", (NO_PASSWORD,))]

    def update_user(self, user_id: int, password: str | None = None, role: str | None = None,
                    no_password: bool = False, email: str | None = None) -> None:
        """Nur Angegebenes ändern (email "" = löschen). Erst alles prüfen, dann speichern."""
        u = self.db.one("SELECT role, pw_hash FROM users WHERE id=?", (user_id,))
        if not u:
            raise ValueError("Benutzer nicht gefunden")
        new_role = role if role is not None else u["role"]
        if role is not None:
            self._check_role(role)
            if role != "admin" and self._is_last_admin(user_id):
                raise ValueError("Der letzte Administrator kann nicht herabgestuft werden")
        if password is not None:
            self._check_password(password)
        if new_role == "admin" and password is None and (no_password or u["pw_hash"] == NO_PASSWORD):
            raise ValueError("Ein Administrator braucht ein Passwort")
        if email is not None:
            self.db.execute("UPDATE users SET email=? WHERE id=?", (self._check_email(email), user_id))
        if role is not None:
            self.db.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
        if password is not None or no_password:
            self.db.execute("UPDATE users SET pw_hash=? WHERE id=?",
                            (NO_PASSWORD if password is None else hash_password(password), user_id))
            if password is None:
                self.db.execute("UPDATE users SET recovery_hash=NULL WHERE id=?", (user_id,))
            self.db.execute("DELETE FROM pw_resets WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        self.db.sync()

    def delete_user(self, user_id: int) -> None:
        if self._is_last_admin(user_id):
            raise ValueError("Der letzte Administrator kann nicht gelöscht werden")
        self.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        self.db.execute("DELETE FROM pw_resets WHERE user_id=?", (user_id,))
        self.db.execute("DELETE FROM users WHERE id=?", (user_id,))

    def _is_last_admin(self, user_id: int) -> bool:
        u = self.db.one("SELECT role FROM users WHERE id=?", (user_id,))
        if not u or u["role"] != "admin":
            return False
        return self.db.one("SELECT COUNT(*) n FROM users WHERE role='admin'")["n"] <= 1

    # ------------------------------------------------------------------ API-Keys externer Systeme
    # Gespeichert wird nur der Hash; der Schlüssel selbst ist einmalig beim Erzeugen sichtbar.
    def _key_name(self, name: str, own_id: int | None = None) -> str:
        name = " ".join((name or "").split())
        if not name or len(name) > 60:
            raise ValueError("Bitte einen Namen mit höchstens 60 Zeichen angeben, z. B. „Home Assistant“")
        if any(r["name"].casefold() == name.casefold() and r["id"] != own_id for r in self.list_keys()):
            raise ValueError("Es gibt schon einen API-Key mit diesem Namen")
        return name

    def list_keys(self) -> list[dict]:
        return self.db.query("SELECT id, name, hint, created_at, last_used FROM api_keys ORDER BY id")

    def create_key(self, name: str, key: str | None = None) -> tuple[int, str]:
        name = self._key_name(name)
        key = key or secrets.token_urlsafe(24)
        cur = self.db.execute("INSERT INTO api_keys(name, key_hash, hint, created_at) VALUES(?,?,?,?)",
                              (name, _token_hash(key), key[-4:] if len(key) >= 16 else "", time.time()))
        return cur.lastrowid, key

    def adopt_key(self, key: str) -> None:
        """Den einzigen API-Key früherer Versionen übernehmen, damit angebundene Systeme weiterlaufen."""
        if not self.db.one("SELECT id FROM api_keys WHERE key_hash=?", (_token_hash(key),)):
            names = {r["name"] for r in self.list_keys()}
            name, n = "Bisheriger API-Key", 2
            while name in names:
                name, n = f"Bisheriger API-Key {n}", n + 1
            self.create_key(name, key)

    def rename_key(self, key_id: int, name: str) -> bool:
        return self.db.execute("UPDATE api_keys SET name=? WHERE id=?",
                               (self._key_name(name, key_id), key_id)).rowcount > 0

    def delete_key(self, key_id: int) -> str | None:
        """Löscht den Schlüssel → Name (None, wenn es ihn nicht gibt)."""
        r = self.db.one("SELECT name FROM api_keys WHERE id=?", (key_id,))
        self.db.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
        return r["name"] if r else None

    def key_for(self, key: str) -> dict | None:
        r = self.db.one("SELECT id, name, last_used FROM api_keys WHERE key_hash=?", (_token_hash(key),))
        now = time.time()
        if r and now - (r["last_used"] or 0) > 60:          # höchstens einmal je Minute schreiben
            self.db.execute("UPDATE api_keys SET last_used=? WHERE id=?", (now, r["id"]))
        return r

    def login(self, username: str, password: str) -> str | None:
        u = self.db.one("SELECT * FROM users WHERE lower(username)=lower(?)", (username,))
        if not u:
            return None
        if u["pw_hash"] == NO_PASSWORD:
            if password or u["role"] == "admin":
                return None
        elif not verify_password(password, u["pw_hash"]):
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
        u = self.db.one(
            "SELECT u.id, u.username, u.role, u.email, u.pw_hash=? AS guest, u.recovery_hash IS NOT NULL AS recovery "
            "FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash=? AND s.expires_at > ?", (NO_PASSWORD, _token_hash(token), time.time()))
        if not u:
            return None
        model = self.model(u["role"]) or {"name": "–", "perms": {}}
        return {**u, "guest": bool(u["guest"]), "recovery": bool(u["recovery"]), "role_name": model["name"],
                "perms": permissions.read_only(model["perms"]) if u["guest"] else dict(model["perms"])}

    def guests(self) -> list[str]:
        """Benutzer ohne Passwort (Auswahl auf der Anmeldeseite)."""
        return [r["username"] for r in self.db.query(
            "SELECT username FROM users WHERE pw_hash=? AND role<>'admin' ORDER BY username", (NO_PASSWORD,))]

    # ------------------------------------------------------------------ Passwort vergessen
    def check_password(self, user_id: int, password: str) -> bool:
        r = self.db.one("SELECT pw_hash FROM users WHERE id=?", (user_id,))
        return bool(r) and verify_password(password, r["pw_hash"])

    def new_recovery_code(self, user_id: int) -> str:
        """Wiederherstellungscode erzeugen (ersetzt den alten); sichtbar ist er nur dieses eine Mal."""
        code = "-".join("".join(secrets.choice(CODE_CHARS) for _ in range(5)) for _ in range(4))
        self.db.execute("UPDATE users SET recovery_hash=? WHERE id=?", (_token_hash(code.replace("-", "")), user_id))
        self.db.sync()
        return code

    def start_reset(self, name: str) -> tuple[str, str, str] | None:
        """Code für „Passwort vergessen“ → (E-Mail, Benutzername, Code); None, wenn nichts zu senden ist."""
        u = self.db.one("SELECT id, username, email FROM users WHERE lower(username)=lower(?) AND pw_hash<>?",
                        ((name or "").strip(), NO_PASSWORD))
        if not u or not u["email"]:
            return None
        now = time.time()
        old = self.db.one("SELECT created_at FROM pw_resets WHERE user_id=?", (u["id"],))
        if old and 0 <= now - old["created_at"] < RESET_PAUSE_S:
            return None
        code = f"{secrets.randbelow(10 ** 8):08d}"
        self.db.execute("INSERT OR REPLACE INTO pw_resets(user_id, code_hash, created_at, expires_at, tries) VALUES(?,?,?,?,0)",
                        (u["id"], _token_hash(f"{u['id']}:{code}"), now, now + RESET_MINUTES * 60))
        return u["email"], u["username"], code

    def finish_reset(self, name: str, code: str, password: str) -> str | None:
        """Neues Passwort mit Code aus der E-Mail oder Wiederherstellungscode setzen → Benutzername, None = Code falsch."""
        self._check_password(password)
        u = self.db.one("SELECT id, username, recovery_hash FROM users WHERE lower(username)=lower(?) AND pw_hash<>?",
                        ((name or "").strip(), NO_PASSWORD))
        if not u:
            return None
        code = re.sub(r"[\s-]", "", code or "").upper()
        if u["recovery_hash"] and hmac.compare_digest(_token_hash(code), u["recovery_hash"]):
            self.db.execute("UPDATE users SET recovery_hash=NULL WHERE id=?", (u["id"],))      # gilt nur einmal
        else:
            # Versuch zuerst zählen, dann vergleichen: gleichzeitige Anfragen bekommen so nicht mehr Versuche
            n = self.db.execute("UPDATE pw_resets SET tries=tries+1 WHERE user_id=? AND tries<? AND expires_at>?",
                                (u["id"], RESET_TRIES, time.time())).rowcount
            r = self.db.one("SELECT code_hash FROM pw_resets WHERE user_id=?", (u["id"],)) if n else None
            if not r or not hmac.compare_digest(_token_hash(f"{u['id']}:{code}"), r["code_hash"]):
                return None
        self.update_user(u["id"], password=password)
        return u["username"]
