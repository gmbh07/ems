"""Anbindung an das Mitgliederportal von EG-Austria (Energiegemeinschaften).

Eigene Umsetzung. Die Beschreibung der (nicht offiziell dokumentierten) Portal-Schnittstelle stammt aus dem Projekt
ha-eg-austria (MIT-Lizenz); von dort wurden nur Fakten übernommen (Adressen, Feldnamen, Ablauf), kein Code.

Ablauf:
- Anmeldung mit dem Sitzungs-Cookie `portal.jwtToken` (gilt etwa einen Monat) oder einem Zugangstoken `ecapi_…`
  (nur lesen, ein Jahr). Aus einem Cookie kann das EMS einmalig einen Zugangstoken erstellen.
- Gelesen werden: Mitglieder, Zählpunkte mit ihren Gemeinschaften, monatliche kWh je Gemeinschaft
  (an die Gemeinschaft eingespeist / aus ihr bezogen) und die abgerechneten Beträge (Gutschriften, Rechnungen).
- Ergebnis: Monatswerte in Wirtschaftlichkeit → Energiegemeinschaften.

Datenschutz: Token, Mitgliedsnummer und Zählpunkt-IDs liegen nur in der lokalen Datenbank (Tabelle meta), werden
nie über die API ausgegeben und nie geloggt. Übernommen werden nur kWh, Beträge, Gemeinschaftsname und -zeitraum.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .eginvoice import parse_invoices, pdf_text

log = logging.getLogger(__name__)

BASE_URL = "https://portal.eg-austria.at/api"
MAX_DOCS_PER_SYNC = 60            # Belege je Abgleich (schont das Portal; der Rest folgt beim nächsten Mal)
USER_AGENT = "ems-energiegemeinschaft/1.0"
COOKIE = "portal.jwtToken"
P_SESSION = "/v1/portal/portal-session"
P_TOKEN = "/v1/portal/portal-session/token"
P_METERING = "/v1/portal/member/{member}/metering-point"
P_ANALYSIS = "/v1/portal/member/{member}/analysis-data"
P_TRANSACTIONS = "/v1/portal/member/{member}/billing/transactions"
P_DOCUMENT = "/v1/portal/member/{member}/billing/documents/{doc}/download/{name}"

META = "egaustria."           # Schlüssel in der Tabelle meta
KIND_NAMES = {"CC": "beg", "RC_R": "eeg_regional", "RC_L": "eeg_local"}
MONTHS = {"jänner": 1, "jaenner": 1, "januar": 1, "feber": 2, "februar": 2, "märz": 3, "maerz": 3, "april": 4,
          "mai": 5, "juni": 6, "juli": 7, "august": 8, "september": 9, "oktober": 10, "november": 11, "dezember": 12}
ROW = re.compile(r"^\s*(Einspeisevergütung|Strombezug|Energierechnungskorrektur)\s+(\S+)\s+(\d{4})\b", re.IGNORECASE)


class PortalError(Exception):
    """Fehler mit einer verständlichen deutschen Meldung (ohne Token oder IDs)."""


# ---------------------------------------------------------------------------------------------- Token
def parse_token(raw: str) -> tuple[str, str, float | None]:
    """Eingefügten Wert bereinigen. Ergebnis: (token, Art „personal“ oder „session“, Ablauf als Unix-Zeit)."""
    v = (raw or "").strip().strip("\"'` ").strip()
    if COOKIE + "=" in v:
        v = v.split(COOKIE + "=", 1)[1]
    v = v.split(";", 1)[0].strip().strip("\"'` ")
    if re.fullmatch(r"ecapi_[A-Za-z0-9_]+", v):
        return v, "personal", None
    parts = v.split(".")
    if len(parts) == 3 and all(re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in parts):
        try:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            exp = claims.get("exp") if isinstance(claims, dict) else None
        except (ValueError, TypeError):
            exp = None
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            return v, "session", float(exp)
    raise PortalError("Das ist weder ein Sitzungs-Cookie (portal.jwtToken) noch ein Zugangstoken (ecapi_…).")


# ---------------------------------------------------------------------------------------------- Client
class PortalClient:
    """Schlanker Client: nur die hier aufgeführten Abfragen, ein Aufruf nach dem anderen mit Pause dazwischen."""

    def __init__(self, http: httpx.AsyncClient, token: str, kind: str, pause: float = 1.0):
        self.http, self._token, self.kind, self.pause = http, token, kind, pause
        self._last = 0.0

    def __repr__(self):
        return f"PortalClient(kind={self.kind})"

    def _headers(self) -> dict:
        h = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if self.kind == "personal":
            h["Authorization"] = f"Bearer {self._token}"
        else:
            h["Cookie"] = f"{COOKIE}={self._token}"
        return h

    async def _call(self, method: str, path: str, params=None, body=None):
        wait = self._last + self.pause - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.monotonic()
        try:
            r = await self.http.request(method, BASE_URL + path, params=params, json=body, headers=self._headers(),
                                        follow_redirects=False, timeout=60)
        except httpx.HTTPError as e:
            raise PortalError(f"Portal nicht erreichbar ({type(e).__name__})") from None
        if r.status_code in (401, 403):
            raise PortalError("Anmeldung abgelehnt – Cookie bzw. Token abgelaufen oder widerrufen. Bitte neu verbinden.")
        if r.status_code == 429:
            raise PortalError("Das Portal bittet um eine Pause (zu viele Anfragen) – später erneut versuchen.")
        if r.status_code >= 500:
            raise PortalError(f"Portal vorübergehend gestört (HTTP {r.status_code})")
        if r.status_code >= 300:
            raise PortalError(f"Portal-Schnittstelle hat sich geändert (HTTP {r.status_code})")
        if not r.content.strip():
            return None
        try:
            return r.json()
        except ValueError:
            raise PortalError("Antwort des Portals ist kein JSON – hat sich die Schnittstelle geändert?") from None

    @staticmethod
    def _member(member) -> str:
        if not re.fullmatch(r"\d{1,20}", str(member)):
            raise PortalError("Ungültige Mitgliedsnummer")
        return str(member)

    async def session(self) -> list[str]:
        raw = await self._call("GET", P_SESSION)
        members = (raw or {}).get("members") if isinstance(raw, dict) else None
        if not isinstance(members, list):
            raise PortalError("Unerwartete Antwort beim Abfragen der Sitzung")
        return [str(m.get("memberId")) for m in members if isinstance(m, dict) and m.get("memberId") is not None]

    async def metering_points(self, member) -> list[dict]:
        raw = await self._call("GET", P_METERING.format(member=self._member(member)))
        if not isinstance(raw, list):
            raise PortalError("Unerwartete Antwort bei den Zählpunkten")
        return raw

    async def analysis(self, member, start: date, end: date, community_ids, mp_ids, aggregation="Month") -> dict:
        params = [("aggregation", aggregation), ("startDate", start.isoformat()), ("endDate", end.isoformat())]
        params += [("energyCommunityIds", str(int(c))) for c in community_ids]
        params += [("mpIds", str(int(m))) for m in mp_ids]
        raw = await self._call("GET", P_ANALYSIS.format(member=self._member(member)), params=params)
        if not isinstance(raw, dict):
            raise PortalError("Unerwartete Antwort bei den Energiedaten")
        return raw

    async def transactions(self, member) -> list[dict]:
        raw = await self._call("GET", P_TRANSACTIONS.format(member=self._member(member)))
        if not isinstance(raw, list):
            raise PortalError("Unerwartete Antwort bei den Abrechnungen")
        return raw

    async def document(self, member, doc_id, file_name: str) -> bytes:
        """Beleg (Rechnungs-PDF) einer Buchung herunterladen."""
        if not re.fullmatch(r"\d{1,20}", str(doc_id)):
            raise PortalError("Ungültige Beleg-Nummer")
        path = P_DOCUMENT.format(member=self._member(member), doc=doc_id, name=quote(str(file_name or "beleg.pdf"), safe=""))
        wait = self._last + self.pause - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.monotonic()
        try:
            r = await self.http.get(BASE_URL + path, headers={**self._headers(), "Accept": "application/pdf,*/*"},
                                    follow_redirects=False, timeout=60)
        except httpx.HTTPError as e:
            raise PortalError(f"Portal nicht erreichbar ({type(e).__name__})") from None
        if r.status_code in (401, 403):
            raise PortalError("Anmeldung abgelehnt – Cookie bzw. Token abgelaufen oder widerrufen. Bitte neu verbinden.")
        if r.status_code >= 300:
            raise PortalError(f"Beleg nicht abrufbar (HTTP {r.status_code})")
        if len(r.content) > 10_000_000 or not r.content.startswith(b"%PDF"):
            raise PortalError("Beleg ist keine PDF-Datei")
        return r.content

    async def create_token(self, name: str, days: int = 365) -> tuple[str, float]:
        """Aus einem Sitzungs-Cookie einen Zugangstoken (nur lesen) erstellen. Ergebnis: (Token, Ablauf)."""
        if self.kind != "session":
            raise PortalError("Ein Zugangstoken lässt sich nur mit einem Sitzungs-Cookie erstellen")
        exp = datetime.now(timezone.utc) + timedelta(days=days)
        raw = await self._call("POST", P_TOKEN, body={
            "name": name, "expiresAt": exp.isoformat(timespec="milliseconds").replace("+00:00", "Z")})
        tok = raw.get("token") if isinstance(raw, dict) else None
        if not isinstance(tok, str) or not tok.startswith("ecapi_"):
            raise PortalError("Das Portal hat keinen Zugangstoken geliefert")
        try:
            exp_ts = datetime.fromisoformat(str(raw.get("expiresAt")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            exp_ts = exp.timestamp()
        return tok, exp_ts


# ---------------------------------------------------------------------------------------------- Auswertung
def _d(v) -> date | None:
    return date.fromisoformat(str(v)[:10]) if v else None


def communities_of(raw: list[dict]) -> tuple[dict[int, dict], dict[str, list[int]]]:
    """Aus der Zählpunktliste: Gemeinschaften (id → Name, Art, Zeitraum, Zählpunkte) und Zählpunkte je Richtung."""
    comms: dict[int, dict] = {}
    mps: dict[str, list[int]] = {"Consumption": [], "Generation": []}
    for loc in raw:
        for mp in (loc or {}).get("memberMeteringpoints") or []:
            mid, direction = mp.get("id"), mp.get("consumptionOrGeneration")
            if not isinstance(mid, int) or direction not in mps:
                continue
            mps[direction].append(mid)
            for a in mp.get("activations") or []:
                cid = a.get("energyCommunityId")
                if not isinstance(cid, int):
                    continue
                c = comms.setdefault(cid, {"id": cid, "name": str(a.get("energyCommunityName") or f"Gemeinschaft {cid}"),
                                           "type": str(a.get("energyCommunityType") or ""), "from": None, "to": None,
                                           "mps": [], "open": False})
                b, e = _d(a.get("begin")), _d(a.get("end"))
                if b and (c["from"] is None or b < c["from"]):
                    c["from"] = b
                if e is None:
                    c["open"] = True
                elif c["to"] is None or e > c["to"]:
                    c["to"] = e
                if mid not in c["mps"]:
                    c["mps"].append(mid)
    for c in comms.values():
        if c["open"]:
            c["to"] = None
    return comms, mps


def monthly_kwh(raw: dict, tz: ZoneInfo) -> dict[str, dict[str, float]]:
    """Monatswerte aus analysis-data (Aggregation Month): an die Gemeinschaft eingespeist bzw. aus ihr bezogen."""
    out: dict[str, dict[str, float]] = defaultdict(lambda: {"export_kwh": 0.0, "import_kwh": 0.0})
    for key, field, name in (("generationDataPoints", "generationToCommunity", "export_kwh"),
                             ("consumptionDataPoints", "consumptionFromCommunity", "import_kwh")):
        for p in raw.get(key) or []:
            v, t = p.get(field), p.get("dateTimeFrom")
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not t:
                continue
            local = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
            if local.tzinfo is None:
                local = local.replace(tzinfo=timezone.utc)
            local = local.astimezone(tz) + timedelta(hours=12)     # Monatsbeginn um Mitternacht, robust gegen Sommerzeit
            out[local.strftime("%Y-%m")][name] += float(v)
    return dict(out)


def settled_amounts(rows: list[dict]) -> dict[tuple[str, str], dict[str, float]]:
    """Abgerechnete Beträge je (Gemeinschaft, Monat): export_eur (Gutschrift) und import_eur (Kosten, positiv).
    Korrekturen heben eine gleich hohe Buchung derselben Gemeinschaft und desselben Monats auf; ist eine Richtung
    vollständig storniert, gilt sie als noch nicht abgerechnet."""
    book: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: {"export": [], "import": []})
    corrections = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        m = ROW.match(str(r.get("description") or ""))
        name, amount = r.get("energyCommunityShortName"), r.get("amount")
        if not m or not name or not isinstance(amount, (int, float)) or isinstance(amount, bool):
            continue                                            # Mitgliedsbeitrag, Einzahlung, Unbekanntes
        mon = MONTHS.get(m.group(2).lower())
        if not mon:
            continue
        key = (str(name), f"{m.group(3)}-{mon:02d}")
        kind = m.group(1).lower()
        if kind.startswith("einspeise"):
            book[key]["export"].append(float(amount))
        elif kind.startswith("strombezug"):
            book[key]["import"].append(float(amount))
        elif abs(amount) > 0.004:
            corrections.append((key, float(amount)))
    for key, amount in corrections:
        for d in ("export", "import"):
            lst = book[key][d]
            hit = next((i for i, a in enumerate(lst) if abs(a + amount) < 0.005), None)
            if hit is not None:
                lst.pop(hit)
                break
    out = {}
    for key, v in book.items():
        res = {}
        if v["export"]:
            res["export_eur"] = round(sum(v["export"]), 2)
        if v["import"]:
            res["import_eur"] = round(-sum(v["import"]), 2)
        if res:
            out[key] = res
    return out


def invoice_documents(rows: list[dict]) -> dict[str, dict]:
    """PDF-Belege aus den Buchungen: Beleg-ID → Dateiname, Gemeinschaft (Kurzname wie bei den Beträgen),
    Rechnungsnummer. Vorschauen (noch nicht endgültig) werden übersprungen."""
    out: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict) or r.get("preview"):
            continue
        doc = r.get("document")
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), int):
            continue
        name = str(doc.get("fileName") or "")
        if "pdf" not in str(doc.get("mimeType") or "").lower() and not name.lower().endswith(".pdf"):
            continue
        out.setdefault(str(doc["id"]), {"file": name, "community": str(r.get("energyCommunityShortName") or ""),
                                        "number": str(r.get("invoiceNumber") or "")})
    return out


def invoiced_from(cache: dict[str, dict]) -> dict[tuple[str, str], dict]:
    """Ausgelesene Belege je (Gemeinschaft, Monat) zusammenfassen: kWh, Zero-kWh, Beträge, Preise, Belegnummern."""
    out: dict[tuple[str, str], dict] = {}
    for doc in cache.values():
        for e in doc.get("entries") or []:
            key = (doc.get("community") or e.get("community") or "", e["month"])
            v = out.setdefault(key, {"refs": set()})
            d = e["direction"]
            v[f"{d}_kwh"] = round(v.get(f"{d}_kwh", 0.0) + (e.get("kwh") or 0.0), 3)
            if e.get("total_eur") is not None:
                v[f"{d}_eur"] = round(v.get(f"{d}_eur", 0.0) + e["total_eur"], 2)
            if d == "export":
                v["export_free_kwh"] = round(v.get("export_free_kwh", 0.0) + (e.get("free_kwh") or 0.0), 3)
            if e.get("price_ct") is not None:
                v[f"{d}_ct"] = e["price_ct"]
            if e.get("fee_ct") is not None:
                v[f"{d}_fee_ct"] = e["fee_ct"]
            if e.get("vat_pct"):
                v["vat_pct"] = e["vat_pct"]
            if e.get("export_vat_pct") is not None:
                v["export_vat_pct"] = e["export_vat_pct"]
            if e.get("number") or doc.get("number"):
                v["refs"].add(e.get("number") or doc["number"])
    return out


def zero_kwh(c: dict, export_kwh: float, export_eur: float | None) -> float:
    """Verschenkte kWh (Zero) eines abgerechneten Monats. Das Portal liefert sie nicht direkt: Es zählt Zero-kWh
    in „an die Gemeinschaft eingespeist“ mit, vergütet sie aber nicht. Aus der Gutschrift lässt sich die bezahlte
    Menge zurückrechnen: bezahlt = Gutschrift ÷ (Preis − Gebühr × (1 + USt.)); Zero = gesamt − bezahlt.
    Kleine Abweichungen (Rundung, MAT der EEG) werden ignoriert. Ohne Abrechnung oder Preis: 0."""
    net = (c.get("export_ct") or 0) * (1 + (c.get("export_vat_pct") or 0) / 100) - \
        (c.get("export_fee_ct") or 0) * (1 + (c.get("vat_pct") or 0) / 100)
    if export_eur is None or net <= 0 or export_kwh <= 0:
        return 0.0
    free = export_kwh - export_eur * 100 / net
    return round(free, 3) if free > max(1.0, 0.03 * export_kwh) else 0.0


def zero_plans(raw: list[dict], today: date) -> list[dict]:
    """Zero-Pläne der eigenen Einspeisezählpunkte (nur die letzten Stellen der Zählpunkte, für die Anzeige)."""
    out = []
    for loc in raw:
        for mp in (loc or {}).get("memberMeteringpoints") or []:
            for kind in ("sendingZeroPlans", "receivingZeroPlans"):
                for z in mp.get(kind) or []:
                    if not isinstance(z, dict):
                        continue
                    b, e = _d(z.get("begin")), _d(z.get("end"))
                    out.append({"direction": "gibt" if kind.startswith("sending") else "erhält",
                                "from": str(z.get("fromMeteringpointNumber") or "")[-5:],
                                "to": str(z.get("toMeteringpointNumber") or "")[-5:],
                                "begin": b.isoformat() if b else None, "end": e.isoformat() if e else None,
                                "status": str(z.get("status") or ""),
                                "active": bool(b and b <= today and (e is None or e >= today))})
    return out


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9äöüß]+", " ", (s or "").lower()).strip()


def merge_into(communities: list[dict], portal: dict[int, dict], kwh: dict[int, dict], money: dict,
               today: date, invoiced: dict | None = None) -> tuple[list[dict], int]:
    """Portalwerte in die Gemeinschaften der Einstellungen übernehmen. Monate, die von Hand oder aus einer
    PDF-Abrechnung stammen, bleiben unverändert. Ergebnis: (neue Liste, Anzahl geänderter Monate)."""
    out = [dict(c, months=[dict(m) for m in c.get("months", [])]) for c in communities]
    changed = 0
    for cid, pc in portal.items():
        idx = next((i for i, c in enumerate(out) if c.get("portal_id") == cid), None)
        if idx is None:
            idx = next((i for i, c in enumerate(out) if not c.get("portal_id") and norm(c.get("name")) and
                        (norm(c["name"]) == norm(pc["name"]) or norm(c["name"]) in norm(pc["name"])
                         or norm(pc["name"]) in norm(c["name"]))), None)
        if idx is None:
            out.append({"name": pc["name"], "kind": KIND_NAMES.get(pc["type"], "other"),
                        "from_date": (pc["from"] or today.replace(day=1)).isoformat(),
                        "to_date": pc["to"].isoformat() if pc["to"] else None, "months": []})
            idx = len(out) - 1
        c = out[idx]
        c["portal_id"] = cid
        if pc["from"] and (not c.get("from_date") or pc["from"].isoformat() < c["from_date"]):
            c["from_date"] = pc["from"].isoformat()
        months = {m["month"]: m for m in c["months"]}
        inv = {mo: v for (n, mo), v in (invoiced or {}).items() if norm(n) == norm(pc["name"])}
        # Preise der Gemeinschaft aus dem neuesten Beleg (vor der Zero-Berechnung der übrigen Monate)
        for field in ("export_ct", "export_fee_ct", "import_ct", "import_fee_ct", "vat_pct", "export_vat_pct"):
            latest = max((mo for mo, v in inv.items() if v.get(field) is not None), default=None)
            if latest:
                c[field] = inv[latest][field]
        keys = set(kwh.get(cid, {})) | {mo for (n, mo) in money if norm(n) == norm(pc["name"])} | set(inv)
        for mo in sorted(keys):
            if mo > today.strftime("%Y-%m") or (pc["from"] and mo < pc["from"].strftime("%Y-%m")):
                continue
            cur = months.get(mo)
            if cur is not None and cur.get("source", "manual") in ("manual", "pdf"):
                continue
            k = kwh.get(cid, {}).get(mo, {})
            amt = next((v for (n, mm), v in money.items() if mm == mo and norm(n) == norm(pc["name"])), {})
            iv = inv.get(mo, {})
            exp_kwh = iv.get("export_kwh", k.get("export_kwh", 0.0))
            exp_eur = amt.get("export_eur", iv.get("export_eur"))
            new = {"month": mo, "export_kwh": round(exp_kwh, 3),
                   "import_kwh": round(iv.get("import_kwh", k.get("import_kwh", 0.0)), 3),
                   "export_free_kwh": iv["export_free_kwh"] if "export_free_kwh" in iv and "export_kwh" in iv
                   else zero_kwh(c, exp_kwh, exp_eur),
                   "export_eur": exp_eur, "import_eur": amt.get("import_eur", iv.get("import_eur")),
                   "refs": sorted(iv.get("refs", [])), "source": "portal"}
            if cur is None and not (new["export_kwh"] or new["import_kwh"] or amt or iv):
                continue
            if cur is None or any(cur.get(f) != new[f] for f in ("export_kwh", "import_kwh", "export_eur", "import_eur",
                                                                  "export_free_kwh", "refs")):
                months[mo] = new
                changed += 1
        c["months"] = sorted(months.values(), key=lambda m: m["month"])
    return out, changed


# ---------------------------------------------------------------------------------------------- Dienst
class EgAustriaService:
    def __init__(self, db, cfg_getter, tz_getter, save):
        self.db = db
        self._cfg = cfg_getter            # -> EconomyConfig
        self._tz = tz_getter
        self._save = save                 # async (communities: list[dict]) -> None
        self.status = {"ok": None, "checked": None, "error": None, "changed": 0, "communities": [], "zero_plans": []}
        self.http_factory = lambda: httpx.AsyncClient()
        self.pause = 1.0
        self._lock = asyncio.Lock()
        self.archive = None               # (pdf, Zeilen, Dateiname, Gemeinschaft, Nummer, Quelle) -> Belegarchiv

    # Zugang (nur in der lokalen Datenbank)
    def _get(self, k, default=None):
        return self.db.get_meta(META + k, default)

    def _set(self, k, v):
        self.db.set_meta(META + k, "" if v is None else v)

    def info(self) -> dict:
        exp = self._get("exp")
        return {**self.status, "connected": bool(self._get("token")), "kind": self._get("kind") or None,
                "expires": float(exp) if exp else None, "members": int(self._get("members") or 0),
                "enabled": self._cfg().eg_austria_sync}

    def disconnect(self) -> None:
        for k in ("token", "kind", "exp", "member", "members", "invoice_data"):
            self._set(k, None)
        self.status.update(ok=None, error=None, communities=[])

    async def connect(self, raw_token: str, create_token: bool = True, member_index: int = 0) -> dict:
        token, kind, exp = parse_token(raw_token)
        if exp is not None and exp < time.time():
            raise PortalError("Dieses Sitzungs-Cookie ist bereits abgelaufen – im Portal neu anmelden und erneut kopieren.")
        async with self.http_factory() as http:
            cl = PortalClient(http, token, kind, self.pause)
            members = await cl.session()
            if not members:
                raise PortalError("Zu diesem Zugang gibt es kein Mitglied im Portal")
            if create_token and kind == "session":
                token, exp = await cl.create_token("EMS")
                kind = "personal"
        self._set("token", token)
        self._set("kind", kind)
        self._set("exp", exp)
        self._set("member", members[min(member_index, len(members) - 1)])
        self._set("members", len(members))
        return await self.sync()

    async def sync(self) -> dict:
        async with self._lock:
            st = self.status
            st["checked"] = time.time()
            token, kind, member = self._get("token"), self._get("kind"), self._get("member")
            if not token or not member:
                st.update(ok=False, error="Nicht mit dem Portal verbunden")
                return self.info()
            exp = self._get("exp")
            if exp and float(exp) < time.time():
                st.update(ok=False, error="Der Zugang ist abgelaufen – bitte neu verbinden.")
                return self.info()
            tz = ZoneInfo(self._tz())
            today = datetime.now(tz).date()
            try:
                async with self.http_factory() as http:
                    cl = PortalClient(http, token, kind, self.pause)
                    mp_raw = await cl.metering_points(member)
                    portal, _ = communities_of(mp_raw)
                    zplans = zero_plans(mp_raw, today)
                    kwh: dict[int, dict] = {}
                    for cid, pc in portal.items():
                        start = max(pc["from"] or today, today.replace(day=1) - timedelta(days=3 * 365))
                        end = min(pc["to"] or today, today)
                        acc: dict[str, dict] = {}
                        s = start.replace(day=1)
                        while s <= end:                                     # in Jahresstücken abfragen
                            e = min(date(s.year + 1, s.month, 1) - timedelta(days=1), end)
                            acc.update(monthly_kwh(await cl.analysis(member, s, e, [cid], pc["mps"]), tz))
                            s = e + timedelta(days=1)
                        kwh[cid] = acc
                    rows = await cl.transactions(member)
                    money = settled_amounts(rows)
                    # Belege: neue (und früher nur ausgewertete) PDFs laden, auswerten und im Belegarchiv ablegen
                    cache = json.loads(self._get("invoice_data") or "{}")
                    loaded = archived = 0
                    for doc_id, d in invoice_documents(rows).items():
                        old = cache.get(doc_id)
                        if (old is not None and (old.get("archived") or not self.archive)) or loaded >= MAX_DOCS_PER_SYNC:
                            continue
                        loaded += 1
                        data = None
                        try:
                            data = await cl.document(member, doc_id, d["file"])
                            entries = old["entries"] if old is not None else parse_invoices(pdf_text(data))
                        except (ValueError, RuntimeError, PortalError) as err:
                            if isinstance(err, PortalError) and not str(err).startswith("Beleg"):
                                raise
                            log.warning("EG-Austria: Beleg %s nicht auswertbar: %s", doc_id, err)
                            entries = old["entries"] if old is not None else []
                        entry = {"community": d["community"], "number": d["number"], "entries": entries}
                        if data is not None and self.archive:
                            try:
                                self.archive(data, entries, d["file"], d["community"], d["number"], "EG-Austria")
                                entry["archived"] = True
                                archived += 1
                            except Exception:                   # noqa: BLE001 – Abgleich nicht abbrechen
                                log.exception("EG-Austria: Beleg %s nicht archiviert", doc_id)
                        cache[doc_id] = entry
                        self._set("invoice_data", json.dumps(cache))
                    st["archived"] = archived
            except PortalError as e:
                st.update(ok=False, error=str(e))
                log.warning("EG-Austria: %s", e)
                return self.info()
            cfg = self._cfg()
            invoiced = invoiced_from(cache) if cfg.eg_austria_pdfs else {}
            before = [c.model_dump() for c in cfg.communities]
            comms, changed = merge_into(before, portal, kwh, money, today, invoiced)
            if changed or comms != before:
                await self._save(comms)
            st.update(ok=True, error=None, changed=changed, zero_plans=zplans,
                      invoices=sum(1 for v in cache.values() if v.get("entries")),
                      communities=[{"name": p["name"], "kind": KIND_NAMES.get(p["type"], "other"),
                                    "months": len(kwh.get(cid, {}))} for cid, p in portal.items()])
            log.info("EG-Austria: %d Gemeinschaften, %d Monate aktualisiert", len(portal), changed)
            return self.info()

    async def run(self):
        await asyncio.sleep(60)
        while True:
            cfg = self._cfg()
            if cfg.eg_austria_sync and self._get("token"):
                try:
                    await self.sync()
                except Exception:                       # pragma: no cover – Dienst darf nie sterben
                    log.exception("EG-Austria: Abgleich fehlgeschlagen")
            await asyncio.sleep(max(1.0, cfg.eg_austria_hours) * 3600)
