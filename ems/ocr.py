"""Texterkennung (OCR) für eingescannte PDF-Unterlagen.

Nutzt die Systemprogramme „pdftoppm“ (poppler-utils) und „tesseract“ (mit deutschem Sprachpaket), die der Installer
mitbringt. Alles läuft lokal, es wird nichts ins Internet geschickt. Fehlen die Programme, bleibt es beim Ablegen.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

MAX_PAGES = 15
PAGE_TIMEOUT_S = 90


def available() -> bool:
    return bool(shutil.which("tesseract") and shutil.which("pdftoppm"))


def is_scan(text: str) -> bool:
    """Praktisch kein Text im PDF (Scan vom Kopierer oder Foto)?"""
    return len("".join(text.split())) < 40


def _lang() -> str:
    r = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=20)
    return "deu" if "deu" in (r.stdout + r.stderr).split() else "eng"


def pdf_text(data: bytes) -> str:
    """Text eines eingescannten PDFs; leer, wenn die Texterkennung fehlt oder scheitert."""
    if not available():
        return ""
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}      # ein Kern reicht – die Regelung läuft nebenher weiter
    nice = ["nice", "-n", "10"] if shutil.which("nice") else []
    out = []
    try:
        lang = _lang()
        with tempfile.TemporaryDirectory(prefix="ems-ocr-") as tmp:
            src = Path(tmp) / "in.pdf"
            src.write_bytes(data)
            subprocess.run([*nice, "pdftoppm", "-r", "300", "-gray", "-png", "-l", str(MAX_PAGES), str(src),
                            str(Path(tmp) / "p")], check=True, capture_output=True, timeout=PAGE_TIMEOUT_S * 2, env=env)
            for img in sorted(Path(tmp).glob("p-*.png")):
                r = subprocess.run([*nice, "tesseract", str(img), "stdout", "-l", lang, "--psm", "4"],
                                   capture_output=True, timeout=PAGE_TIMEOUT_S, env=env)
                out.append(r.stdout.decode("utf-8", "replace") if r.returncode == 0 else "")
    except (OSError, subprocess.SubprocessError):
        return "\n".join(out)
    return "\n".join(out)
