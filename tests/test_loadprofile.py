"""Lastprofil für den Tarifkalkulator der E-Control (Format, Zeitumstellung, Lücken)."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from ems import loadprofile as lp
from ems.db import Database
from ems.gridfees import Q15_IMPORT
from tests.test_oemag import H, client  # noqa: F401  (Fixture)

TZ = ZoneInfo("Europe/Vienna")


def _db(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    return db


def test_build_format_dst_and_gaps(tmp_path):
    db = _db(tmp_path)
    a = int(datetime(2025, 1, 1, tzinfo=TZ).timestamp())
    # erste Viertelstunde 2 kW = 0,5 kWh; Stunde 01:00 nur als Stundenwert 1000 Wh; Rest fehlt
    db.execute("INSERT INTO series(key, ts, avg, min, max) VALUES(?,?,?,?,?)", (Q15_IMPORT, a, 2.0, 2.0, 2.0))
    rows, st = lp.build(db, "Europe/Vienna", date(2025, 1, 1), date(2025, 12, 31), "import",
                        lambda s, e: [(a + 3600, 1000.0)])
    assert len(rows) == 365 * 96 and st["quarters"] == len(rows)
    assert rows[0] == ("2025-01-01T00:15+01:00", 0.5)
    assert rows[4:8] == [(f"2025-01-01T01:{m}+01:00", 0.25) for m in ("15", "30", "45")] + \
        [("2025-01-01T02:00+01:00", 0.25)]
    assert rows[-1][0] == "2026-01-01T00:00+01:00"
    assert (st["measured"], st["from_hours"], st["kwh"]) == (1, 4, 1.5)
    t = [r[0] for r in rows]
    i = t.index("2025-03-30T01:45+01:00")
    assert t[i + 1] == "2025-03-30T03:00+02:00"                # März: Sprung 01:45 → 03:00
    j = t.index("2025-10-26T02:45+02:00")
    assert t[j + 1:j + 5] == [f"2025-10-26T{h}+01:00" for h in ("02:00", "02:15", "02:30", "02:45")]
    data = lp.csv_bytes(rows)
    lines = data.split(b"\r\n")
    assert lines[0] == "Ende Ablesezeitraum;Messintervall;Abrechnungsmaßeinheit;Verbrauch".encode("iso-8859-1")
    assert lines[1] == b"2025-01-01T00:15+01:00;QH;KWH;0,5" and lines[2].endswith(b";0")


def test_build_rejects_wrong_length_and_empty(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="355 bis 375"):
        lp.build(db, "Europe/Vienna", date(2025, 1, 1), date(2025, 6, 30), "import", lambda s, e: [])
    with pytest.raises(ValueError, match="keine Verbrauchswerte"):
        lp.build(db, "Europe/Vienna", date(2025, 1, 1), date(2025, 12, 31), "import", lambda s, e: [])


async def test_api_loadprofile(client):  # noqa: F811
    r = await client.get("/api/economy/loadprofile?start=2025-01-01&end=2025-12-31&kind=import&info=1")
    assert r.status_code == 422 and "keine Verbrauchswerte" in r.json()["detail"]
    r = await client.get("/api/economy/loadprofile?start=2025-01-01&end=2025-02-01")
    assert r.status_code == 422
