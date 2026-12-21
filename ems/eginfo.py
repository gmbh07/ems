"""Anbindung an die Plattform eg.info (app.energiegemeinschaft.info) für Energiegemeinschaften.

Eigene Umsetzung anhand der Anfragen, die die Web-App der Plattform selbst stellt (nicht offiziell dokumentiert,
kann sich ändern). Ablauf:
- Anmeldung mit E-Mail und Passwort (POST /api/identity/login?useCookies=true) → Sitzungs-Cookie;
- Zählpunkt-Verträge je Gemeinschaft (GET /api/meteringpointcontract/user);
- Tageswerte je Zählpunkt-Vertrag (POST /api/energydata/metering-point-contracts, Formular ids/from/to):
  an die Gemeinschaft geliefert (productionEgConsumedQuantity) und aus ihr bezogen (consumptionEgEffectiveQuantity);
- Rechnungen je Mitgliedsvertrag (GET /api/membercontract/user, GET /api/invoice/user) und deren PDF
  (GET /api/invoice/{id}/user/download), ausgewertet mit dem PDF-Import (Monatszeilen „an EG“/„von EG“).

Datenschutz: E-Mail und Passwort liegen nur in der lokalen Datenbank (Tabelle meta), werden nie über die API
ausgegeben und nie geloggt. Übernommen werden nur kWh, Beträge, Gemeinschaftsname und Zeiträume.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from .egaustria import norm
from .eginvoice import parse_invoices, pdf_text

MAX_DOCS_PER_SYNC = 60            # Rechnungen je Abgleich nachträglich ins Archiv (der Rest folgt beim nächsten Mal)

log = logging.getLogger(__name__)

BASE_URL = "https://app.energiegemeinschaft.info"
USER_AGENT = "ems-energiegemeinschaft/1.0"
V = {"api-version": "1.0"}
META = "eginfo."


class PlatformError(Exception):
    """Fehler mit verständlicher Meldung (ohne Zugangsdaten)."""


def _ts(v) -> datetime | None:
    if not v:
        return None
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _local_day(v, tz: ZoneInfo) -> date | None:
    d = _ts(v)
    return (d.astimezone(tz) + timedelta(hours=12)).date() if d else None   # Tagesbeginn als UTC → lokaler Tag


def _num(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


class PlatformClient:
    def __init__(self, http: httpx.AsyncClient, pause: float = 0.5):
        self.http, self.pause = http, pause
        self._last = 0.0

    async def _call(self, method: str, path: str, *, params=None, json_body=None, files=None, raw=False):
        wait = self._last + self.pause - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.monotonic()
        try:
            r = await self.http.request(method, BASE_URL + path, params=params, json=json_body, files=files,
                                        headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"},
                                        follow_redirects=False, timeout=60)
        except httpx.HTTPError as e:
            raise PlatformError(f"eg.info nicht erreichbar ({type(e).__name__})") from None
        if r.status_code in (401, 403):
            raise PlatformError("Anmeldung bei eg.info abgelehnt – E-Mail/Passwort prüfen (Zwei-Faktor-Anmeldung wird "
                                "nicht unterstützt).")
        if r.status_code == 429:
            raise PlatformError("eg.info bittet um eine Pause (zu viele Anfragen) – später erneut versuchen.")
        if r.status_code >= 500:
            raise PlatformError(f"eg.info vorübergehend gestört (HTTP {r.status_code})")
        if r.status_code >= 300:
            raise PlatformError(f"Schnittstelle von eg.info hat sich geändert (HTTP {r.status_code})")
        if raw:
            return r.content
        if not r.content.strip():
            return None
        try:
            return r.json()
        except ValueError:
            raise PlatformError("Antwort von eg.info ist kein JSON – hat sich die Schnittstelle geändert?") from None

    async def login(self, email: str, password: str) -> None:
        await self._call("POST", "/api/identity/login", params={"useCookies": "true", "useSessionCookies": "false"},
                         json_body={"email": email, "password": password})
        if not any(c.startswith(".AspNetCore") for c in self.http.cookies):
            raise PlatformError("eg.info hat keine Sitzung geliefert – Anmeldung fehlgeschlagen.")

    async def contracts(self) -> list[dict]:
        r = await self._call("GET", "/api/meteringpointcontract/user",
                             params={"includeDeactivatedContracts": "true", **V})
        if not isinstance(r, list):
            raise PlatformError("Unerwartete Antwort bei den Zählpunkt-Verträgen")
        return r

    async def energy(self, ids: list[int], start: date, end: date) -> list[dict]:
        files = [("ids", (None, str(int(i)))) for i in ids] + [("from", (None, start.isoformat())),
                                                                 ("to", (None, end.isoformat()))]
        r = await self._call("POST", "/api/energydata/metering-point-contracts", params=V, files=files)
        if not isinstance(r, list):
            raise PlatformError("Unerwartete Antwort bei den Energiedaten")
        return r

    async def member_contracts(self) -> list[dict]:
        r = await self._call("GET", "/api/membercontract/user", params=V)
        return r if isinstance(r, list) else []

    async def invoices(self, member_contract_id: int) -> list[dict]:
        r = await self._call("GET", "/api/invoice/user", params={"memberContractId": str(int(member_contract_id)), **V})
        return r if isinstance(r, list) else []

    async def invoice_pdf(self, invoice_id: int) -> bytes:
        return await self._call("GET", f"/api/invoice/{int(invoice_id)}/user/download", params=V, raw=True)


# ---------------------------------------------------------------------------------------------- Auswertung
def communities_of(contracts: list[dict]) -> dict[int, dict]:
    """Gemeinschaften aus den Zählpunkt-Verträgen: id → Name, Art, Zeitraum, Vertrags-IDs."""
    out: dict[int, dict] = {}
    for c in contracts:
        cid, mid = c.get("energyCommunityId"), c.get("id")
        if not isinstance(cid, int) or not isinstance(mid, int):
            continue
        code = str(c.get("energyCommunityCode") or "")
        typ = re.match(r"AT\d{11}(RC|CC)", code)                # Gemeinschafts-ID: …RC = EEG, …CC = BEG
        kind = {"CC": "beg", "RC": "eeg_regional"}.get(typ.group(1) if typ else "", "other")
        e = out.setdefault(cid, {"id": cid, "name": str(c.get("energyCommunityName") or f"Gemeinschaft {cid}"),
                                 "kind": kind, "from": None, "to": None, "open": False, "contracts": []})
        a, d = _ts(c.get("activationDate")), _ts(c.get("deactivationDate"))
        if a and (e["from"] is None or a < e["from"]):
            e["from"] = a
        if d is None:
            e["open"] = True
        elif e["to"] is None or d > e["to"]:
            e["to"] = d
        e["contracts"].append(mid)
    return out


def monthly_from_days(rows: list[dict], contract_to_comm: dict[int, int], tz: ZoneInfo) -> dict[int, dict[str, dict]]:
    """Tageswerte → Monatssummen je Gemeinschaft: export_kwh (an die Gemeinschaft), import_kwh (von ihr)."""
    out: dict[int, dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {"export_kwh": 0.0, "import_kwh": 0.0}))
    for r in rows:
        cid = contract_to_comm.get(r.get("meteringPointContractId"))
        day = _local_day(r.get("from"), tz)
        if cid is None or day is None:
            continue
        m = out[cid][day.strftime("%Y-%m")]
        m["export_kwh"] += _num(r.get("productionEgConsumedQuantity"))
        m["import_kwh"] += _num(r.get("consumptionEgEffectiveQuantity"))
    return {k: dict(v) for k, v in out.items()}


def merge(communities: list[dict], portal: dict[int, dict], kwh: dict[int, dict], invoiced: dict, tz: ZoneInfo,
          today: date) -> tuple[list[dict], int]:
    """Werte in die Gemeinschaften der Einstellungen übernehmen. Monate von Hand oder aus einer selbst hochgeladenen
    PDF bleiben unverändert. invoiced: (Gemeinschaftsname, Monat) → Werte aus den Rechnungs-PDFs."""
    out = [dict(c, months=[dict(m) for m in c.get("months", [])]) for c in communities]
    changed = 0
    for cid, pc in portal.items():
        idx = next((i for i, c in enumerate(out) if c.get("eginfo_id") == cid), None)
        if idx is None:
            idx = next((i for i, c in enumerate(out) if not c.get("eginfo_id") and norm(c.get("name")) and
                        (norm(c["name"]) == norm(pc["name"]) or norm(c["name"]) in norm(pc["name"])
                         or norm(pc["name"]) in norm(c["name"]))), None)
        start = pc["from"].astimezone(tz) + timedelta(hours=12) if pc["from"] else None
        if idx is None:
            out.append({"name": pc["name"], "kind": pc["kind"],
                        "from_date": (start.date() if start else today.replace(day=1)).isoformat(),
                        "to_date": None, "months": []})
            idx = len(out) - 1
        c = out[idx]
        c["eginfo_id"] = cid
        months = {m["month"]: m for m in c["months"]}
        inv = {mo: v for (n, mo), v in invoiced.items() if norm(n) == norm(pc["name"]) or norm(n) in norm(pc["name"])
               or norm(pc["name"]) in norm(n)}
        for mo in sorted(set(kwh.get(cid, {})) | set(inv)):
            if mo > today.strftime("%Y-%m"):
                continue
            cur = months.get(mo)
            if cur is not None and cur.get("source", "manual") in ("manual", "pdf"):
                continue
            k, iv = kwh.get(cid, {}).get(mo, {}), inv.get(mo, {})
            new = {"month": mo,
                   "export_kwh": round(iv.get("export_kwh", k.get("export_kwh", 0.0)), 3),
                   "import_kwh": round(iv.get("import_kwh", k.get("import_kwh", 0.0)), 3),
                   "export_free_kwh": 0.0, "export_eur": iv.get("export_eur"), "import_eur": iv.get("import_eur"),
                   "refs": sorted(iv.get("refs", [])), "source": "portal"}
            if cur is None and not (new["export_kwh"] or new["import_kwh"] or iv):
                continue
            if cur is None or any(cur.get(f) != new[f] for f in ("export_kwh", "import_kwh", "export_eur", "import_eur")):
                months[mo] = new
                changed += 1
        c["months"] = sorted(months.values(), key=lambda m: m["month"])
        # Preise der Gemeinschaft aus der neuesten Rechnung
        latest = max(inv, default=None)
        if latest:
            p = inv[latest]
            for src, dst in (("export_ct", "export_ct"), ("import_ct", "import_ct"), ("export_vat_pct", "export_vat_pct"),
                             ("vat_pct", "vat_pct")):
                if p.get(src) is not None:
                    c[dst] = p[src]
    return out, changed


# ---------------------------------------------------------------------------------------------- Dienst
class EgInfoService:
    def __init__(self, db, cfg_getter, tz_getter, save):
        self.db = db
        self._cfg = cfg_getter
        self._tz = tz_getter
        self._save = save
        self.status = {"ok": None, "checked": None, "error": None, "changed": 0, "communities": [], "invoices": 0}
        self.http_factory = lambda: httpx.AsyncClient()
        self.pause = 0.5
        self._lock = asyncio.Lock()
        self.archive = None               # (pdf, Zeilen, Dateiname, Gemeinschaft, Nummer, Quelle) -> Belegarchiv

    def _get(self, k, default=None):
        return self.db.get_meta(META + k, default)

    def _set(self, k, v):
        self.db.set_meta(META + k, "" if v is None else v)

    def info(self) -> dict:
        return {**self.status, "connected": bool(self._get("email") and self._get("password")),
                "enabled": self._cfg().eg_info_sync}

    def disconnect(self) -> None:
        for k in ("email", "password", "invoices", "archived"):
            self._set(k, None)
        self.status.update(ok=None, error=None, communities=[])

    async def connect(self, email: str, password: str) -> dict:
        email, password = (email or "").strip(), password or ""
        if "@" not in email or not password:
            raise PlatformError("Bitte E-Mail und Passwort für eg.info eingeben.")
        async with self.http_factory() as http:
            await PlatformClient(http, self.pause).login(email, password)
        self._set("email", email)
        self._set("password", password)
        self._set("invoices", None)
        return await self.sync()

    async def sync(self) -> dict:
        async with self._lock:
            st = self.status
            st["checked"] = time.time()
            email, password = self._get("email"), self._get("password")
            if not email or not password:
                st.update(ok=False, error="Nicht mit eg.info verbunden")
                return self.info()
            tz = ZoneInfo(self._tz())
            today = datetime.now(tz).date()
            done = set(json.loads(self._get("invoices") or "[]"))
            archived = set(json.loads(self._get("archived") or "[]"))
            loaded = n_arch = 0
            try:
                async with self.http_factory() as http:
                    cl = PlatformClient(http, self.pause)
                    await cl.login(email, password)
                    contracts = await cl.contracts()
                    portal = communities_of(contracts)
                    c2c = {m: cid for cid, p in portal.items() for m in p["contracts"]}
                    # Tageswerte je Monat: beim ersten Mal ab Beitritt (höchstens 3 Jahre), danach die letzten 4 Monate
                    # (Werte kommen verzögert bzw. werden vom Netzbetreiber nachträglich korrigiert)
                    first = min((p["from"].astimezone(tz).date() for p in portal.values() if p["from"]), default=today)
                    have = self._get("synced_once")
                    s = max(first, today.replace(day=1) - timedelta(days=3 * 365)) if not have else \
                        (today.replace(day=1) - timedelta(days=100)).replace(day=1)
                    s = s.replace(day=1)
                    rows: list[dict] = []
                    while s <= today and c2c:
                        e = (s + timedelta(days=32)).replace(day=1)
                        rows += await cl.energy(sorted(c2c), s, e)
                        s = e
                    kwh = monthly_from_days(rows, c2c, tz)
                    # Rechnungen: neue PDFs laden und auswerten
                    invoiced: dict[tuple[str, str], dict] = {}
                    cache = json.loads(self._get("invoice_data") or "{}")
                    for mc in await cl.member_contracts():
                        mid = mc.get("id") if isinstance(mc, dict) else None
                        if not isinstance(mid, int):
                            continue
                        for inv in await cl.invoices(mid):
                            iid = inv.get("id")
                            if not isinstance(iid, int):
                                continue
                            todo = self.archive is not None and iid not in archived
                            if str(iid) not in cache or (todo and loaded < MAX_DOCS_PER_SYNC):
                                loaded += 1
                                data = None
                                try:
                                    data = await cl.invoice_pdf(iid)
                                    if str(iid) not in cache:
                                        cache[str(iid)] = parse_invoices(pdf_text(data))
                                except (ValueError, RuntimeError) as err:
                                    log.warning("eg.info: Rechnung nicht lesbar: %s", err)
                                    cache.setdefault(str(iid), [])
                                if data is not None and self.archive is not None:
                                    try:                               # im Belegarchiv ablegen
                                        self.archive(data, cache[str(iid)], f"eginfo-{iid}.pdf",
                                                     "", str(inv.get("invoiceNumber") or ""),
                                                     "eg.info")
                                        archived.add(iid)
                                        n_arch += 1
                                    except Exception:                  # noqa: BLE001 – Abgleich nicht abbrechen
                                        log.exception("eg.info: Rechnung %s nicht archiviert", iid)
                            done.add(iid)
                    for entries in cache.values():
                        for e in entries:
                            v = invoiced.setdefault((e["community"], e["month"]), {"refs": set()})
                            v[f"{e['direction']}_kwh"] = e["kwh"]
                            v[f"{e['direction']}_eur"] = e["total_eur"]
                            if e.get("number"):
                                v["refs"].add(e["number"])
                            v["export_ct" if e["direction"] == "export" else "import_ct"] = e.get("price_ct")
                            if e.get("export_vat_pct") is not None:
                                v["export_vat_pct"] = e["export_vat_pct"]
                            if e.get("vat_pct") is not None:
                                v["vat_pct"] = e["vat_pct"]
            except PlatformError as e:
                st.update(ok=False, error=str(e))
                log.warning("eg.info: %s", e)
                return self.info()
            self._set("invoices", json.dumps(sorted(done)))
            self._set("archived", json.dumps(sorted(archived)))
            st["archived"] = n_arch
            self._set("invoice_data", json.dumps(cache))
            self._set("synced_once", "1")
            cfg = self._cfg()
            comms, changed = merge([c.model_dump() for c in cfg.communities], portal, kwh, invoiced, tz, today)
            if changed or comms != [c.model_dump() for c in cfg.communities]:
                await self._save(comms)
            st.update(ok=True, error=None, changed=changed, invoices=len(cache),
                      communities=[{"name": p["name"], "kind": p["kind"], "months": len(kwh.get(cid, {}))}
                                   for cid, p in portal.items()])
            log.info("eg.info: %d Gemeinschaften, %d Rechnungen, %d Monate aktualisiert", len(portal), len(cache), changed)
            return self.info()

    async def run(self):
        await asyncio.sleep(90)
        while True:
            cfg = self._cfg()
            if cfg.eg_info_sync and self._get("email"):
                try:
                    await self.sync()
                except Exception:                       # pragma: no cover
                    log.exception("eg.info: Abgleich fehlgeschlagen")
            await asyncio.sleep(max(1.0, cfg.eg_info_hours) * 3600)
