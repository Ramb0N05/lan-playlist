"""App version, read ONLY from backend/VERSION (V-01)."""

from __future__ import annotations

import os
from pathlib import Path


def _candidates() -> list[Path]:
    here = Path(__file__).resolve()
    return [
        Path(os.environ["APP_VERSION_FILE"]) if os.environ.get("APP_VERSION_FILE") else None,
        here.parent.parent / "VERSION",  # repo layout: backend/VERSION
        here.parent / "VERSION",  # container layout: /app/VERSION
    ]


def get_version() -> str:
    for candidate in _candidates():
        if candidate and candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    return "0.0.0-unknown"
