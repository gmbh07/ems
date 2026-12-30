"""HTTPS für die Weboberfläche: eigenes Zertifikat und zweiter Webserver neben HTTP.

Im Heimnetz stellt niemand ein öffentliches Zertifikat für eine IP-Adresse aus. Das EMS erzeugt deshalb ein eigenes
Stammzertifikat (einmal am Handy bzw. PC installieren) und damit das Zertifikat des Servers, das es selbst erneuert.
Das Stammzertifikat ist auf Adressen und Namen im Heimnetz beschränkt (Name Constraints): Selbst wer den Schlüssel stiehlt,
kann damit keine fremden Webseiten nachmachen.

HTTP bleibt für Geräte und Programme in Betrieb (Wallboxen, Loxone, Home Assistant, API-Keys). Mit „redirect“ gibt es die
Oberfläche und die Anmeldung nur noch über HTTPS; läuft HTTPS nicht, gilt das nicht, damit sich niemand aussperrt.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import time
from pathlib import Path

import uvicorn

log = logging.getLogger(__name__)

CA_DAYS, DAYS, RENEW_DAYS = 7300, 800, 60          # Apple nimmt Serverzertifikate nur bis 825 Tage
CHECK_S, RETRY_S = 6 * 3600.0, 60.0
SUFFIXES = ("local", "lan", "home", "internal", "localdomain", "home.arpa", "fritz.box")
NETS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10",
        "::1/128", "fc00::/7", "fe80::/10")
LIMITS = {"log_level": "warning", "lifespan": "off", "timeout_graceful_shutdown": 5, "ws_max_size": 1024 * 1024,
          "limit_concurrency": 300, "server_header": False}
_NAME = re.compile(r"(?=.{1,250}$)[a-z0-9]([a-z0-9-]{0,62})(\.[a-z0-9]([a-z0-9-]{0,62}))*")


def own_addresses() -> list[str]:
    """Eigene Adressen im Heimnetz. IPv6 nur aus privaten Netzen, die öffentlichen wechseln ständig."""
    out = []
    try:
        txt = subprocess.run(["ip", "-o", "addr", "show"], capture_output=True, text=True, timeout=3).stdout
        found = re.findall(r"\binet6? ([0-9a-fA-F.:]+)/", txt)
    except (OSError, subprocess.SubprocessError):
        found = []
    if not found:
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            found = [s.getsockname()[0]]
    for a in found:
        with contextlib.suppress(ValueError):
            ip = ipaddress.ip_address(a)
            if not (ip.is_loopback or ip.is_link_local or ip.version == 6 and ip not in ipaddress.ip_network("fc00::/7")):
                out.append(str(ip))
    return sorted(set(out))


def own_names(extra=()) -> list[str]:
    """Namen und Adressen, unter denen das EMS erreichbar sein soll."""
    host = re.sub(r"[^a-z0-9-]", "", socket.gethostname().split(".")[0].lower()).strip("-")[:63]
    names = [*([host, *(f"{host}.{s}" for s in SUFFIXES)] if host and host != "localhost" else []), "localhost"]
    names += [n for n in (str(x).strip().lower() for x in extra) if _NAME.fullmatch(n)]
    return list(dict.fromkeys([*names, *own_addresses(), "127.0.0.1", "::1"]))


def _ip(name: str):
    try:
        return ipaddress.ip_address(name)
    except ValueError:
        return None


class Certificates:
    """Stamm- und Serverzertifikat in <Datenordner>/tls (nur für den Dienst lesbar, nicht in der Datensicherung)."""

    def __init__(self, folder: str | Path):
        self.dir = Path(folder)
        self.ca, self.crt, self.key = self.dir / "ca.crt", self.dir / "server.crt", self.dir / "server.key"
        self.missing: list[str] = []                # Namen, für die das Stammzertifikat nicht gilt

    def _info(self) -> dict:
        try:
            info = json.loads((self.dir / "info.json").read_text())
            return info if isinstance(info, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _run(*args) -> None:
        try:
            r = subprocess.run(["openssl", *map(str, args)], capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            raise RuntimeError("Das Programm openssl fehlt: sudo apt install openssl") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError("Das Zertifikat konnte nicht erstellt werden (Zeitüberschreitung)") from None
        if r.returncode:
            raise RuntimeError(f"Das Zertifikat konnte nicht erstellt werden: {r.stderr.strip().splitlines()[-1:]}")

    @staticmethod
    def _section(names) -> str:
        lines = [f"IP.{i} = {n}" if _ip(n) else f"DNS.{i} = {n}" for i, n in enumerate(names)]
        return "\n".join(lines)

    def _new_ca(self, tmp: Path, names: list[str]) -> dict:
        nets = [ipaddress.ip_network(n) for n in NETS]
        for ip in filter(None, map(_ip, names)):
            if not any(ip in n for n in nets if n.version == ip.version):
                nets.append(ipaddress.ip_network(ip))
        dns = [n for n in dict.fromkeys([*SUFFIXES, "localhost", *names]) if not _ip(n)]
        dns = [n for n in dns if not any(n.endswith("." + s) for s in dns)]
        rules = [f"permitted;DNS.{i} = {n}" for i, n in enumerate(dns)] \
            + [f"permitted;IP.{i} = {n.network_address.exploded}/{n.netmask.exploded}" for i, n in enumerate(nets)]
        host = next((n for n in names if not _ip(n)), "localhost")
        (tmp / "ca.cnf").write_text("\n".join([
            "[req]", "distinguished_name = dn", "x509_extensions = ca", "prompt = no", "string_mask = utf8only", "utf8 = yes",
            "[dn]", "O = EMS", f"CN = EMS Heimnetz ({host})",
            "[ca]", "basicConstraints = critical,CA:TRUE,pathlen:0", "keyUsage = critical,keyCertSign,cRLSign",
            "subjectKeyIdentifier = hash", "nameConstraints = critical,@nc", "[nc]", *rules, ""]), encoding="utf-8")
        self._run("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-sha256", "-days", CA_DAYS,
                  "-config", tmp / "ca.cnf", "-keyout", tmp / "ca.key", "-out", tmp / "ca.crt")
        return {"dns": dns, "nets": [str(n) for n in nets]}

    def ensure(self, names: list[str], new_ca: bool = False) -> bool:
        """Zertifikate anlegen bzw. erneuern → True, wenn es ein neues Serverzertifikat gibt."""
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        info = self._info()
        with tempfile.TemporaryDirectory(dir=self.dir) as t:          # mkdtemp: nur für den eigenen Benutzer
            tmp, files = Path(t), []
            src = self.dir
            if new_ca or not (self.ca.exists() and (self.dir / "ca.key").exists()):
                info = {"permit": self._new_ca(tmp, names)}
                src, files = tmp, ["ca.key", "ca.crt"]
            permit = info.get("permit") or {"dns": list(SUFFIXES), "nets": list(NETS)}
            nets = [ipaddress.ip_network(n) for n in permit["nets"]]

            def allowed(n: str) -> bool:
                ip = _ip(n)
                return any(ip in x for x in nets if x.version == ip.version) if ip else \
                    any(n == d or n.endswith("." + d) for d in permit["dns"])
            self.missing = [n for n in names if not allowed(n)]
            want = [n for n in names if allowed(n)]
            if not files and set(want) <= set(info.get("names") or []) and self._usable() \
                    and time.time() < float(info.get("not_after") or 0) - RENEW_DAYS * 86400:
                return False
            (tmp / "srv.cnf").write_text("\n".join([
                "[req]", "distinguished_name = dn", "prompt = no", "[dn]", "O = EMS", f"CN = {want[0]}",
                "[srv]", "basicConstraints = critical,CA:FALSE", "keyUsage = critical,digitalSignature",
                "extendedKeyUsage = serverAuth", "subjectKeyIdentifier = hash", "authorityKeyIdentifier = keyid",
                "subjectAltName = @san", "[san]", self._section(want), ""]))
            self._run("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-config", tmp / "srv.cnf",
                      "-keyout", tmp / "server.key", "-out", tmp / "srv.csr")
            self._run("x509", "-req", "-sha256", "-in", tmp / "srv.csr", "-CA", src / "ca.crt", "-CAkey", src / "ca.key",
                      "-set_serial", "0x" + secrets.token_hex(16), "-days", DAYS, "-extfile", tmp / "srv.cnf",
                      "-extensions", "srv", "-out", tmp / "server.crt")
            (tmp / "info.json").write_text(json.dumps({**info, "permit": permit, "names": want,
                                                       "not_after": time.time() + DAYS * 86400}))
            for f in [*files, "server.key", "server.crt", "info.json"]:
                os.chmod(tmp / f, 0o600)
                os.replace(tmp / f, self.dir / f)
        log.info("HTTPS: neues Zertifikat für %s", ", ".join(want))
        return True

    def _usable(self) -> bool:
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(self.crt, self.key)
            return True
        except (OSError, ssl.SSLError):
            return False

    def status(self) -> dict:
        info = self._info()
        try:
            der = ssl.PEM_cert_to_DER_cert(self.ca.read_text())
            fp = hashlib.sha256(der).hexdigest().upper()
        except (OSError, ValueError):
            return {"names": [], "not_after": None, "fingerprint": None, "missing": []}
        return {"names": info.get("names") or [], "not_after": info.get("not_after"), "missing": self.missing,
                "fingerprint": ":".join(fp[i:i + 2] for i in range(0, 64, 2))}


class HttpsServer:
    """Zweiter Webserver mit derselben Oberfläche. Start, Stopp und Portwechsel ohne Neustart des EMS."""

    def __init__(self, folder, get_cfg, api, event=None):
        self.certs = Certificates(folder)
        self._cfg, self._api = get_cfg, api
        self._event = event or (lambda *a: None)
        self.changed = asyncio.Event()
        self.port: int | None = None                 # läuft auf diesem Port
        self.error: str | None = None

    @property
    def only(self) -> bool:
        """Oberfläche nur über HTTPS? Nicht, solange HTTPS nicht läuft."""
        return self.port is not None and self._cfg().redirect

    def status(self) -> dict:
        c = self._cfg()
        return {"enabled": c.https, "running": self.port is not None, "port": self.port or c.https_port, "only": self.only,
                "http_port": self._api.port, "error": self.error, **self.certs.status()}

    def names(self) -> list[str]:
        return own_names(self._api.trusted_hosts)

    async def new_ca(self) -> None:
        await asyncio.to_thread(self.certs.ensure, self.names(), True)
        self.changed.set()

    def _fail(self, text: str) -> None:
        if text != self.error:
            log.error("HTTPS: %s", text)
            self._event("error", "HTTPS nicht verfügbar", f"{text}. Die Oberfläche ist über HTTP erreichbar.")
        self.error = text

    def _bind(self, port: int) -> socket.socket:
        host = self._api.host
        try:
            return socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET, backlog=512)
        except OSError as exc:
            why = {errno.EADDRINUSE: "ist schon belegt", errno.EACCES: "darf der Dienst nicht öffnen"}.get(exc.errno, str(exc))
            raise RuntimeError(f"Port {port} {why}") from None

    async def _wait(self, stop: asyncio.Event, seconds: float | None, *more) -> None:
        tasks = [asyncio.ensure_future(self.changed.wait()), asyncio.ensure_future(stop.wait())]
        try:
            await asyncio.wait([*tasks, *more], timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()

    async def run(self, app, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.changed.clear()
            if not self._cfg().https:
                self.error = None
                await self._wait(stop, None)
                continue
            try:
                await self._serve(app, stop)
            except RuntimeError as exc:
                self._fail(str(exc))
            except Exception as exc:                          # noqa: BLE001 – HTTP und Regelung laufen weiter
                log.exception("HTTPS")
                self._fail(str(exc) or type(exc).__name__)
            finally:
                self.port = None
            if self.error and not stop.is_set() and not self.changed.is_set():
                await self._wait(stop, RETRY_S)

    async def _serve(self, app, stop: asyncio.Event) -> None:
        port = self._cfg().https_port
        await asyncio.to_thread(self.certs.ensure, self.names())
        sock = self._bind(port)
        conf = uvicorn.Config(app, ssl_certfile=str(self.certs.crt), ssl_keyfile=str(self.certs.key), **LIMITS)
        conf.load()
        conf.ssl.minimum_version = ssl.TLSVersion.TLSv1_2
        server = uvicorn.Server(conf)
        server.install_signal_handlers = lambda: None          # Signale behandelt der Hauptteil
        server.capture_signals = contextlib.nullcontext
        task = asyncio.create_task(server.serve(sockets=[sock]), name="https")
        try:
            while not server.started and not task.done():
                await asyncio.sleep(0.02)
            if task.done():
                raise RuntimeError(f"Der Webserver ist nicht gestartet: {task.exception() or ''}")
            self.port, self.error = port, None
            log.info("Oberfläche verschlüsselt: https://%s:%s/", self._api.host, port)
            while not stop.is_set() and not task.done():
                await self._wait(stop, CHECK_S, task)
                c = self._cfg()
                if stop.is_set() or not c.https or c.https_port != port:
                    return
                self.changed.clear()
                # neue IP-Adresse oder bald abgelaufen: neues Zertifikat ohne Unterbrechung laden
                try:
                    await asyncio.to_thread(self.certs.ensure, self.names())
                    conf.ssl.load_cert_chain(self.certs.crt, self.certs.key)
                except (RuntimeError, OSError) as exc:
                    log.warning("HTTPS: Zertifikat nicht erneuert: %s", exc)
        finally:
            self.port = None
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), 10)
            sock.close()
