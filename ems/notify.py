"""Benachrichtigungen (ntfy, Telegram, E-Mail, Webhook) und Grenzwert-Alarme.

Alarm: Messwert eines Geräts (z. B. Temperatur des Wechselrichters) oder der Anlage mit Grenzwert,
Vergleich (> oder <), Hysterese und Verzögerung. Ausgelöst und aufgehoben wird jeweils eine Meldung
verschickt und im Ereignisprotokoll vermerkt.
"""
from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
import time
from email.message import EmailMessage

import httpx

from .config import NotifyConfig
from .db import Database

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, cfg: NotifyConfig, site_name: str = "EMS"):
        self.cfg = cfg
        self.site_name = site_name
        self._tasks: set[asyncio.Task] = set()

    def send(self, title: str, message: str, level: str = "warning") -> None:
        """Nicht blockierend verschicken."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        t = loop.create_task(self.send_now(title, message, level))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def send_now(self, title: str, message: str, level: str = "warning") -> dict[str, str]:
        c = self.cfg
        title = f"{self.site_name}: {title}"
        results: dict[str, str] = {}
        async with httpx.AsyncClient(timeout=10) as http:
            if c.ntfy_enabled and c.ntfy_topic:
                results["ntfy"] = await self._try(self._ntfy(http, title, message, level))
            if c.telegram_enabled and c.telegram_token and c.telegram_chat_id:
                results["telegram"] = await self._try(self._telegram(http, title, message))
            if c.webhook_enabled and c.webhook_url:
                results["webhook"] = await self._try(self._webhook(http, title, message, level))
        if c.email_enabled and c.smtp_host and c.email_to:
            results["email"] = await self._try(asyncio.to_thread(self._email, title, message))
        return results

    @staticmethod
    async def _try(coro) -> str:
        try:
            await coro
            return "ok"
        except Exception as exc:
            log.warning("Benachrichtigung fehlgeschlagen: %s", exc)
            return f"Fehler: {exc}"

    async def _ntfy(self, http, title, message, level):
        c = self.cfg
        headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore"),
                   "Priority": "high" if level in ("error", "alarm") else "default", "Tags": "zap"}
        if c.ntfy_token:
            headers["Authorization"] = f"Bearer {c.ntfy_token}"
        r = await http.post(f"{c.ntfy_url.rstrip('/')}/{c.ntfy_topic}", content=message.encode(), headers=headers)
        r.raise_for_status()

    async def _telegram(self, http, title, message):
        c = self.cfg
        r = await http.post(f"https://api.telegram.org/bot{c.telegram_token}/sendMessage",
                            json={"chat_id": c.telegram_chat_id, "text": f"{title}\n{message}"})
        r.raise_for_status()

    async def _webhook(self, http, title, message, level):
        r = await http.post(self.cfg.webhook_url, json={"title": title, "message": message, "level": level,
                                                        "ts": time.time()})
        r.raise_for_status()

    @property
    def can_mail(self) -> bool:
        """Mailserver eingetragen (auch wenn E-Mail-Benachrichtigungen ausgeschaltet sind)."""
        return bool(self.cfg.smtp_host and (self.cfg.email_from or self.cfg.smtp_user))

    def _email(self, title, message, to: str | None = None):
        c = self.cfg
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = c.email_from or c.smtp_user
        msg["To"] = to or c.email_to
        msg.set_content(message)
        if c.smtp_port == 465:
            with smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, context=ssl.create_default_context(), timeout=15) as s:
                if c.smtp_user:
                    s.login(c.smtp_user, c.smtp_password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=15) as s:
                if c.smtp_starttls:
                    s.starttls(context=ssl.create_default_context())
                if c.smtp_user:
                    s.login(c.smtp_user, c.smtp_password)
                s.send_message(msg)


SITE_METRICS = {"grid_power": "Netzleistung", "pv_power": "PV-Leistung", "battery_soc": "Speicher-SOC",
                "battery_power": "Speicherleistung", "load_power": "Hausverbrauch"}


class Alerts:
    """Prüft Grenzwert-Alarme und Offline-Meldungen nach jedem Regelzyklus."""

    def __init__(self, db: Database, notifier: Notifier, get_notify_cfg):
        self.db = db
        self.notifier = notifier
        self.get_cfg = get_notify_cfg
        self.rules: list[dict] = []
        self._pending: dict[int, float] = {}
        self._offline_sent: set[str] = set()
        self.reload()

    def reload(self) -> None:
        self.rules = self.db.query("SELECT * FROM alerts ORDER BY id")

    def event(self, level: str, title: str, message: str = "", device_id: str | None = None,
              notify: bool = True) -> None:
        log.info("Ereignis [%s] %s %s", level, title, message)
        try:
            self.db.add_event(level, title, message, device_id)
        except Exception:
            log.exception("Ereignis speichern fehlgeschlagen")
        if notify:
            self.notifier.send(title, message or title, level)

    def _device_messages(self, devices) -> None:
        """Neue Warn-/Fehlermeldungen eines Geräts als Ereignis melden, verschwundene als aufgehoben."""
        seen = getattr(self, "_dev_msgs", None)
        if seen is None:
            seen = self._dev_msgs = {}
        for d in devices:
            cur = {(m.get("level"), str(m.get("text"))) for m in (getattr(d.driver, "messages", None) or [])
                   if m.get("level") in ("warn", "error")}
            old = seen.get(d.id)
            seen[d.id] = cur
            if old is None and not cur:
                continue
            for level, text in sorted(cur - (old or set())):
                self.event("error" if level == "error" else "alarm", f"{d.name}: {text}", "Meldung des Geräts", d.id)
            for level, text in sorted((old or set()) - cur):
                self.event("info", f"{d.name}: behoben – {text}", "Meldung des Geräts", d.id, notify=False)

    def hook(self, ctrl, dt: float) -> None:
        now = time.time()
        try:
            self._device_messages(ctrl.devices)
        except Exception:                                   # pragma: no cover
            log.exception("Gerätemeldungen auswerten fehlgeschlagen")
        by_id = {d.id: d for d in ctrl.devices}
        for r in self.rules:
            if not r["enabled"]:
                continue
            dev = by_id.get(r["device_id"]) if r["device_id"] else None
            if r["device_id"] and dev is None:
                continue
            if dev is not None:
                val = dev.v(r["metric"])
                if val is None:
                    val = dev.driver.last.get(r["metric"])
                src = dev.name
            else:
                val = ctrl.site.get(r["metric"])
                src = "Anlage"
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                continue
            th, hy = r["threshold"], r["hysteresis"] or 0
            hit = val > th if r["op"] == ">" else val < th
            clear = val <= th - hy if r["op"] == ">" else val >= th + hy
            label = r["name"] or f"{src}: {r['metric']} {r['op']} {th:g}"
            if not r["active"]:
                if hit:
                    since = self._pending.setdefault(r["id"], now)
                    if now - since >= (r["delay_s"] or 0):
                        self._pending.pop(r["id"], None)
                        r["active"], r["since"] = 1, now
                        self.db.execute("UPDATE alerts SET active=1, since=?, last_value=? WHERE id=?",
                                        (now, val, r["id"]))
                        self.event("alarm", f"Alarm: {label}", f"{src}: {r['metric']} = {val:.1f} "
                                   f"(Grenze {r['op']} {th:g})", r["device_id"])
                else:
                    self._pending.pop(r["id"], None)
            elif clear:
                r["active"] = 0
                self.db.execute("UPDATE alerts SET active=0, since=?, last_value=? WHERE id=?", (now, val, r["id"]))
                self.event("info", f"Aufgehoben: {label}", f"{src}: {r['metric']} = {val:.1f}", r["device_id"])
            r["last_value"] = val

        cfg = self.get_cfg()
        if cfg.notify_offline:
            for d in ctrl.devices:
                off = d.state.offline_since
                if not d.state.online and off and now - off >= cfg.offline_after_s:
                    if d.id not in self._offline_sent:
                        self._offline_sent.add(d.id)
                        self.event("error", f"Gerät offline: {d.name}",
                                   f"{d.name} antwortet seit {int((now - off) / 60)} min nicht. "
                                   f"Letzter Fehler: {d.state.error or '-'}", d.id)
                elif d.state.online and d.id in self._offline_sent:
                    self._offline_sent.discard(d.id)
                    self.event("info", f"Gerät wieder online: {d.name}", "", d.id)
