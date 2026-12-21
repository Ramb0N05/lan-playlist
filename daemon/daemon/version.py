"""Daemon version, read ONLY from daemon/VERSION (V-01)."""

from __future__ import annotations

import sys
from pathlib import Path


def get_version() -> str:
    # D-621/ENV-1: no environment variables - fixed candidates only
    candidates: list[Path] = []
    here = Path(__file__).resolve()
    candidates.append(here.parent.parent / "VERSION")  # repo layout: daemon/VERSION
    meipass = getattr(sys, "_MEIPASS", None)  # PyInstaller onefile bundle
    if meipass:
        candidates.append(Path(meipass) / "VERSION")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    # installed (non-repo) fallback: dist metadata is derived from VERSION at build time
    try:
        from importlib.metadata import version as dist_version

        return dist_version("lan-playlist-daemon")
    except Exception:
        return "0.0.0-unknown"
