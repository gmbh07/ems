"""Meldungen eines Geräts (Treiber.messages) werden als Ereignis gemeldet und als behoben markiert."""
from types import SimpleNamespace

from ems.config import NotifyConfig
from ems.db import Database
from ems.notify import Alerts, Notifier


def test_device_messages_become_events(tmp_path):
    db = Database(tmp_path / "e.db")
    alerts = Alerts(db, Notifier(NotifyConfig(), "Test"), lambda: NotifyConfig())
    drv = SimpleNamespace(messages=[])
    dev = SimpleNamespace(id="s1", name="smart1", driver=drv,
                          state=SimpleNamespace(online=True, offline_since=None, error=None))
    ctrl = SimpleNamespace(devices=[dev], site={})
    alerts.hook(ctrl, 1)
    drv.messages = [{"level": "warn", "text": "Systemstatus „warning“"}, {"level": "info", "text": "nur Info"}]
    alerts.hook(ctrl, 1)
    alerts.hook(ctrl, 1)                      # gleiche Meldung nicht erneut
    drv.messages = []
    alerts.hook(ctrl, 1)
    ev = db.query("SELECT level, title FROM events ORDER BY id")
    assert [(e["level"], e["title"]) for e in ev] == [("alarm", "smart1: Systemstatus „warning“"),
                                                       ("info", "smart1: behoben – Systemstatus „warning“")]
