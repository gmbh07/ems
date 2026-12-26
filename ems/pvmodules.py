"""Modulsuche: Datenblattwerte von PV-Modulen aus der Modulliste der kalifornischen Energiebehörde (CEC), wie sie dem
Simulationsprogramm SAM beiliegt (BSD-3-Clause, siehe THIRD_PARTY_NOTICES.md). Liegt dem EMS bei, ohne Internetzugriff.

Neu erzeugen aus „CEC Modules.csv“ von SAM:  python -m ems.pvmodules "CEC Modules.csv"
"""
from __future__ import annotations

import csv
import gzip
import json
import re
import sys
from functools import lru_cache
from pathlib import Path

FILE = Path(__file__).parent / "data" / "pv_modules.json.gz"
LIMIT = 60
_LEGAL = re.compile(r"\b(co|ltd|coltd|inc|llc|gmbh|corp|corporation|pvt|pte|limited)\b\.?", re.I)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def build(source: str | Path, target: str | Path = FILE) -> int:
    """Liste aus der CSV-Datei von SAM verkleinern: Hersteller → [Typ, Wp, Wirkungsgrad %, %/°C, NOCT °C, bifazial]."""
    out: dict[str, dict[str, list]] = {}
    version = ""
    with open(source, encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            try:
                wp, area, noct, tc = (float(r[k]) for k in ("STC", "A_c", "T_NOCT", "gamma_pmp"))
                eff = wp / area / 10
            except (TypeError, ValueError, ZeroDivisionError):
                continue                                         # Einheiten-Zeilen
            if not (5 <= eff <= 25 and 40 <= noct <= 60 and -0.7 <= tc <= -0.15):
                continue                                         # offensichtlich falsche Einträge
            man = r["Manufacturer"].strip()
            name = r["Name"].strip().removeprefix(man).strip()
            out.setdefault(man, {})[name] = [name, round(wp, 1), round(eff, 1), round(tc, 3), round(noct, 1),
                                             int(r["Bifacial"] == "1")]
            version = r["Version"]
    data = {"version": version, "modules": {m: sorted(v.values()) for m, v in sorted(out.items())}}
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    Path(target).write_bytes(gzip.compress(raw, 9, mtime=0))
    return sum(len(v) for v in out.values())


@lru_cache(maxsize=1)
def _load() -> tuple[str, list[tuple[str, str, list]]]:
    data = json.loads(gzip.decompress(FILE.read_bytes()))
    return data["version"], [(_norm(man + m[0]), man, m) for man, mods in data["modules"].items() for m in mods]


def search(query: str, limit: int = LIMIT) -> dict:
    """Alle Wörter der Suche müssen im Hersteller oder Typ vorkommen (Groß-/Kleinschreibung und Trennzeichen egal)."""
    version, mods = _load()
    words = [w for w in (_norm(x) for x in _LEGAL.sub(" ", query).split()) if w]
    if len("".join(words)) < 2:
        return {"version": version, "total": 0, "results": []}
    hits = [(man, m) for key, man, m in mods if all(w in key for w in words)]
    hits.sort(key=lambda x: (x[0], -x[1][1], x[1][0]))           # je Hersteller die stärksten (neuesten) zuerst
    return {"version": version, "total": len(hits), "results": [
        {"manufacturer": _LEGAL.sub("", man).strip(" ,.") or man, "model": m[0], "wp": m[1], "eff_pct": m[2],
         "temp_coeff_pct": m[3], "noct_c": m[4], "bifacial": bool(m[5])} for man, m in hits[:limit]]}


if __name__ == "__main__":
    print(f"{build(sys.argv[1])} Module → {FILE}")
