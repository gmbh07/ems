"""Herstellerunabhängige Aufteilung einer Gesamtvorgabe auf mehrere Geräte."""
from __future__ import annotations

from dataclasses import dataclass, replace


PV_MARGIN = 0.04      # Reserve je Wechselrichter, Anteil der Nennleistung


def waterfill(total: float, weights: dict[str, float], caps: dict[str, float]) -> dict[str, float]:
    """Verteilt `total` (>= 0) proportional zu `weights`, jedes Gerät höchstens bis `caps`.
    Was ein Gerät wegen seines Caps nicht aufnehmen kann, geht an die anderen."""
    alloc = {k: 0.0 for k in weights}
    remaining = max(0.0, total)
    active = {k for k, w in weights.items() if w > 0 and caps.get(k, 0) > 0}
    while remaining > 1e-6 and active:
        wsum = sum(weights[k] for k in active)
        saturated = set()
        for k in active:
            share = remaining * weights[k] / wsum
            if alloc[k] + share >= caps[k]:
                saturated.add(k)
        if not saturated:
            for k in active:
                alloc[k] += remaining * weights[k] / wsum
            remaining = 0
            break
        for k in saturated:
            remaining -= caps[k] - alloc[k]
            alloc[k] = caps[k]
        active -= saturated
    return alloc


@dataclass
class PvUnit:
    id: str
    rated: float          # Nennleistung W
    actual: float         # aktuelle Leistung W
    limit: float | None   # aktuell geschriebene Grenze (None = unbegrenzt)


def pv_margin(rated: float) -> float:
    """Luft nach oben für einen Wechselrichter, der seine Grenze nicht ausschöpft (W)."""
    return max(rated * PV_MARGIN, 100.0)


def pv_at_limit(actual: float, limit: float | None, rated: float) -> bool:
    """Bremst die Grenze diesen Wechselrichter? Die Toleranz deckt seine Regelgenauigkeit ab und bleibt kleiner als die Luft,
    die ein nicht gebremster bekommt – sonst gälte er in jedem zweiten Zyklus als gebremst."""
    return limit is None or actual >= limit - 0.75 * pv_margin(rated)


def allocate_pv(total: float, units: list[PvUnit], strict: bool = True) -> dict[str, float]:
    """Teilt eine Gesamt-Wirkleistungsgrenze auf mehrere Wechselrichter auf.

    1. Proportional zur Nennleistung, in kleinen Schritten vom Istwert aus.
    2. Ein Gerät, das seinen Anteil nicht ausschöpft (Verschattung, andere Ausrichtung),
       bekommt nur aktuelle Leistung + Reserve. Der Rest geht an Geräte, die an ihrer Grenze stehen.

    strict: Die Summe der Grenzen bleibt == total, die Gesamterzeugung kann total also nie überschreiten. Für feste Grenzen und
    alles, was ohne Netzzähler gilt.
    strict=False: Die gebremsten Geräte bekommen zusätzlich, was die anderen von ihrer Reserve nicht nutzen, sonst ginge es als
    Ertrag verloren. Nur wenn der Netzzähler den Regelkreis schließt: Nutzt ein Gerät seine Reserve doch, korrigiert das der
    nächste Zyklus.
    """
    if not units:
        return {}
    total = max(0.0, total)
    weights = {u.id: max(u.rated, 1.0) for u in units}
    braked = {u.id for u in units if pv_at_limit(u.actual, u.limit, u.rated)}
    caps = {u.id: min(u.rated, u.actual + pv_margin(u.rated)) for u in units}
    alloc = waterfill(total, weights, caps)
    for group in (braked, weights.keys() - braked):        # was übrig ist: zuerst an die gebremsten
        _add(alloc, total - sum(alloc.values()), units, weights, group)
    if not strict:
        # Liegt die alte Grenze noch weit über dem Istwert, fährt das Gerät vielleicht erst hoch: dann bleibt die Reserve seine
        _add(alloc, sum(max(0.0, alloc[u.id] - u.actual) for u in units
                        if u.id not in braked and u.limit - u.actual <= 1.5 * pv_margin(u.rated)), units, weights, braked)
    return alloc


def _add(alloc: dict[str, float], extra: float, units: list[PvUnit], weights: dict[str, float], group) -> None:
    """Verteilt `extra` zusätzlich an die Geräte der Gruppe, höchstens bis zu ihrer Nennleistung."""
    if extra > 1 and group:
        for k, v in waterfill(extra, weights, {u.id: u.rated - alloc[u.id] if u.id in group else 0.0 for u in units}).items():
            alloc[k] += v


@dataclass
class BatteryUnit:
    id: str
    soc: float | None
    min_soc: float
    max_soc: float
    max_charge: float
    max_discharge: float
    backup: bool = False          # Notstromspeicher: min_soc enthält die Notstromreserve
    rated_charge: float | None = None     # Nennwert, falls max_charge gerade kleiner ist (Speicher nimmt weniger)
    low: bool = False             # knapp über min_soc: zuerst laden, sonst lädt ihn sein Tiefentladeschutz aus dem Netz


def allocate_battery(total: float, units: list[BatteryUnit], balance_soc: bool = True, backup_share: float = 0.2,
                     charge_share: float = 0.7, charge_soc: float = 90.0) -> dict[str, float]:
    """Teilt eine Gesamt-Batterieleistung auf (+ laden / - entladen); Notstromspeicher werden geschont.

    Entladen: Notstromspeicher liefern nur backup_share, die übrigen den Rest. Was eine Gruppe nicht schafft (leer oder
    Leistungsgrenze), übernimmt die andere. Laden: Notstromspeicher unter ihrer Reserve zuerst mit voller Leistung, darüber
    bis charge_soc zuerst mit charge_share ihrer Ladeleistung; der Rest geht in die anderen. Ab charge_soc laden alle gemeinsam.
    Fast leere Speicher (low) kommen gleich nach der Notstromreserve dran, vor allen anderen.
    """
    if total >= 0:
        caps = {}
        for u in units:
            if u.backup and u.soc is not None and u.soc < max(u.min_soc, min(charge_soc, u.max_soc)):
                caps[u.id] = u.max_charge if u.soc < u.min_soc else min(u.max_charge, charge_share * (u.rated_charge or u.max_charge))
        full = {u.id: u.max_charge for u in units}
        low = {u.id: u.max_charge for u in units if u.low and not u.backup}
        reserve = {u.id: caps[u.id] for u in units if u.id in caps and u.soc < u.min_soc}
        out = dict.fromkeys(full, 0.0)
        for limit in (*((reserve, low) if low else ()), caps, {k: v for k, v in full.items() if k not in caps}, full):   # zuletzt über den Anteil hinaus
            rest = _allocate(total - sum(out.values()), [replace(u, max_charge=limit[u.id] - out[u.id]) for u in units if u.id in limit], balance_soc)
            out = {k: v + rest.get(k, 0.0) for k, v in out.items()}
        return out
    first, second = [u for u in units if not u.backup], [u for u in units if u.backup]
    if not first or not second:
        return _allocate(total, units, balance_soc)
    a = _allocate(total * (1.0 - backup_share), first, balance_soc)
    b = _allocate(total - sum(a.values()), second, balance_soc)
    a = _allocate(total - sum(b.values()), first, balance_soc)      # Rest, den die zweite Gruppe nicht schafft
    return {u.id: {**a, **b}[u.id] for u in units}


def _allocate(total: float, units: list[BatteryUnit], balance_soc: bool) -> dict[str, float]:
    """Aufteilung innerhalb einer Gruppe.

    Gewichtung nach maximaler Lade-/Entladeleistung. Mit balance_soc laden leere Speicher
    bevorzugt bzw. entladen volle Speicher bevorzugt, sodass sich die SOCs angleichen.
    Speicher an ihrer SOC-Grenze bekommen 0.
    """
    out = {u.id: 0.0 for u in units}
    if not units or abs(total) < 1e-6:
        return out
    charging = total > 0
    weights, caps = {}, {}
    for u in units:
        soc = 50.0 if u.soc is None else u.soc
        if charging:
            if soc >= u.max_soc:
                continue
            cap = u.max_charge
            factor = (u.max_soc - soc) / max(u.max_soc - u.min_soc, 1) if balance_soc else 1.0
        else:
            if soc <= u.min_soc:
                continue
            cap = u.max_discharge
            factor = (soc - u.min_soc) / max(u.max_soc - u.min_soc, 1) if balance_soc else 1.0
        if cap <= 0:
            continue
        weights[u.id] = cap * max(factor, 0.05)
        caps[u.id] = cap
    alloc = waterfill(abs(total), weights, caps)
    for k, v in alloc.items():
        out[k] = v if charging else -v
    return out
