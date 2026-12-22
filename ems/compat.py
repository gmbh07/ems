"""Kompatibilitätsprüfung: passt ein Gerät zum gewählten Profil und was davon kann das EMS nutzen?

Es wird ausschließlich gelesen. Allgemeine Punkte (Verbindung, Messwerte, Steuerung) gelten für jedes Gerät;
Profile können unter "compat" eigene Prüfpunkte angeben:

  compat:
    - label: Modell
      vars: {a: "<Ausdruck>"}          # zusätzliche Platzhalter für den Text
      cases:                           # der erste zutreffende Fall zählt; trifft keiner zu, entfällt der Punkt
        - {when: "<Ausdruck>", state: ok|info|warn|fail, text: "… {a} …", suggest: <anderes Profil>}
"""
from __future__ import annotations

from . import expr

# je Geräteart: Werte, ohne die das EMS nicht sinnvoll arbeitet, und ergänzende Werte
NEEDED = {
    "wallbox": (("status", "power"), ("energy_total_wh", "current_l1", "max_current")),
    "inverter": (("ac_power|pv_power",), ("energy_total_wh", "rated_power")),
    "hybrid": (("ac_power|pv_power", "battery_power", "battery_soc"), ("energy_total_wh", "rated_power")),
    "meter": (("power",), ("energy_import_wh", "energy_export_wh", "power_l1")),
    "heater": (("power",), ("temperature",)),
    "switch": (("enabled",), ("power",)),
}
NAMES = {"status": "Ladestatus", "power": "Leistung", "energy_total_wh": "Energiezähler", "current_l1": "Phasenströme",
         "max_current": "eingestellter Strom", "ac_power|pv_power": "Leistung", "rated_power": "Nennleistung",
         "battery_power": "Speicherleistung", "battery_soc": "Ladestand", "energy_import_wh": "Zähler Bezug",
         "energy_export_wh": "Zähler Lieferung", "power_l1": "Phasenleistungen", "temperature": "Temperatur",
         "enabled": "Schaltzustand"}
CONTROL_NAMES = {"charge": "Laden freigeben/pausieren und Ladestrom", "pv_limit": "PV-Leistung begrenzen",
                 "battery_power": "Speicher laden/entladen", "battery_mode": "Speicher-Betriebsart",
                 "power": "Leistung stufenlos", "switch": "Ein/Aus", "sg_ready": "SG-Ready"}
RESULT = {"ok": "Kompatibel", "warn": "Kompatibel mit Einschränkungen", "fail": "Nicht kompatibel",
          "unknown": "Nicht prüfbar – keine Verbindung"}


def _text(v) -> str:
    return "–" if v is None else f"{v:.10g}".replace(".", ",") if isinstance(v, float) else str(v)


def profile_items(checks: list[dict], env: dict) -> list[dict]:
    out = []
    for c in checks:
        full = {**env, **{k: expr.evaluate(v, env) for k, v in (c.get("vars") or {}).items()}}
        for case in c["cases"]:
            if expr.evaluate(case["when"], full):
                text = case["text"].format(**{k: _text(v) for k, v in full.items()})
                out.append({"label": c["label"], "state": case["state"], "text": text,
                            **({"suggest": case["suggest"]} if case.get("suggest") else {})})
                break
    return out


def report(dev, hint: str = "") -> dict:
    """Prüfbericht für ein bereits gelesenes Gerät (dev.poll() lief davor)."""
    st, drv = dev.state, dev.driver
    base = {"vendor": drv.vendor, "model": drv.model}
    if not st.online:
        items = [{"label": "Verbindung", "state": "fail", "text": st.error or "keine Antwort"}]
        if hint:
            items.append({"label": "Voraussetzung", "state": "info", "text": hint})
        return {**base, "result": "unknown", "title": RESULT["unknown"], "items": items}
    items = [{"label": "Verbindung", "state": "ok", "text": "Das Gerät antwortet"}]
    vals = getattr(dev, "auto_values", None) or st.values
    has = lambda key: any(vals.get(k) is not None for k in key.split("|"))  # noqa: E731
    need, extra = NEEDED.get(dev.kind, ((), ()))
    missing = [NAMES[k] for k in need if not has(k)]
    found = [NAMES[k] for k in (*need, *extra) if has(k)]
    if missing:
        items.append({"label": "Messwerte", "state": "fail", "text": "Es fehlen: " + ", ".join(missing)})
    elif found:
        items.append({"label": "Messwerte", "state": "ok", "text": ", ".join(found)})
    items += profile_items((getattr(drv, "profile", None) or {}).get("compat") or [], {**getattr(drv, "params", {}), **drv.last})
    if dev.kind not in ("meter", "ems"):
        caps = [CONTROL_NAMES.get(c, c) for c in sorted(drv.capabilities)]
        items.append({"label": "Steuerung", "state": "info", "text":
                      f"Laut Profil möglich: {', '.join(caps)}. Bei der Prüfung nicht ausprobiert – es wird nur gelesen."
                      if caps else "Dieses Profil kann nur lesen."})
    if not drv.verified:
        items.append({"label": "Profil", "state": "info",
                      "text": "Nach Herstellerangaben erstellt, noch nicht an einem echten Gerät bestätigt."})
    states = {i["state"] for i in items}
    result = "fail" if "fail" in states else "warn" if "warn" in states else "ok"
    return {**base, "result": result, "title": RESULT[result], "items": items}
