"""Die Betriebsanleitung muss jeden Regelbaustein mit allen Einstellungen beschreiben."""
import re
from pathlib import Path

from ems.logic import CATALOG

DOC = Path(__file__).parent.parent / "docs" / "Betriebsanleitung.md"


def _norm(s: str) -> str:
    return re.sub(r"[^a-zäöüß0-9]", "", s.lower())


def test_manual_describes_every_block():
    text = DOC.read_text(encoding="utf-8")
    sections = {_norm(m[1]): _norm(m[2]) for m in re.finditer(r"^#### (.+?)\n(.*?)(?=^#{2,4} |\Z)", text, re.S | re.M)}
    missing = []
    for block in CATALOG.values():
        sec = sections.get(_norm(block["name"]))
        if sec is None:
            missing.append(block["name"])
            continue
        missing += [f"{block['name']}: {p['label']}" for p in block["params"]
                    if p["name"] != "device" and _norm(p["label"]) not in sec]
    assert not missing


def test_manual_links_exist():
    text = DOC.read_text(encoding="utf-8")
    for target in re.findall(r"\]\(([^)#]+)\)", text):
        assert (DOC.parent / target).exists(), target
    anchors = {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", text, re.M)}
    assert set(re.findall(r"\]\(#([^)]+)\)", text)) <= anchors
