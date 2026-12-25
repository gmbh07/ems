"""Herstellerunabhängige Aufteilung einer Gesamtvorgabe auf mehrere Geräte."""
from __future__ import annotations

from dataclasses import dataclass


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


def allocate_pv(total: float, units: list[PvUnit], margin_pct: float = 10.0) -> dict[str, float]:
    """Teilt eine Gesamt-Wirkleistungsgrenze auf mehrere Wechselrichter auf.

    1. Proportional zur Nennleistung.
    2. Ein Gerät, das seinen Anteil nicht ausschöpft (Verschattung, andere Ausrichtung),
       bekommt nur aktuelle Leistung + Reserve. Der Rest geht an Geräte, die an ihrer Grenze stehen.
       Die Summe der Grenzen bleibt == total, die Gesamterzeugung kann total also nie überschreiten.
    """
    if not units:
        return {}
    total = max(0.0, total)
    weights = {u.id: max(u.rated, 1.0) for u in units}
    caps = {}
    for u in units:
        margin = max(u.rated * margin_pct / 100.0, 100.0)
        at_limit = u.limit is None or u.actual >= u.limit - margin
        caps[u.id] = u.rated if at_limit else min(u.rated, u.actual + margin)
    alloc = waterfill(total, weights, caps)
    leftover = total - sum(alloc.values())
    if leftover > 1:
        extra = waterfill(leftover, weights, {u.id: u.rated - alloc[u.id] for u in units})
        for k, v in extra.items():
            alloc[k] += v
    return alloc


@dataclass
class BatteryUnit:
    id: str
    soc: float | None
    min_soc: float
    max_soc: float
    max_charge: float
    max_discharge: float
    backup: bool = False          # Notstromspeicher: min_soc enthält die Notstromreserve


def allocate_battery(total: float, units: list[BatteryUnit], balance_soc: bool = True,
                     backup_share: float = 0.2) -> dict[str, float]:
    """Teilt eine Gesamt-Batterieleistung auf (+ laden / - entladen); Notstromspeicher werden geschont.

    Entladen: Notstromspeicher liefern nur backup_share, die übrigen den Rest. Was eine Gruppe nicht schafft (leer oder
    Leistungsgrenze), übernimmt die andere. Laden: Notstromspeicher unter ihrer Reserve zuerst.
    """
    if total < 0:
        first = [u for u in units if not u.backup]
        second = [u for u in units if u.backup]
    else:
        first = [u for u in units if u.backup and u.soc is not None and u.soc < u.min_soc]
        second = [u for u in units if u not in first]
    if not first or not second:
        return _allocate(total, units, balance_soc)
    part = total * (1.0 - backup_share) if total < 0 else total
    a = _allocate(part, first, balance_soc)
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
