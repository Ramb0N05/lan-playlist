"""Public plugin-facing endpoints (PLG-ANF-011): GET /api/features merges the core
feature-flag defaults with the [ui] descriptors of installed plugins (colors, icons,
priority) plus theme plugins; GET /plugins-static/<plugin_id>/<path> serves javascript
bundles and icon assets of installed plugins as static files (DEC-2: frontend-only).

Icon SVGs are sanitized server-side (RSK-6): no script tags, no on* attributes, no
javascript: URLs.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response

from .admin_routes import get_storage

logger = logging.getLogger("lan-playlist.plugins")

router = APIRouter(tags=["plugins-public"])

# core feature-flag defaults (mirrors the frontend core catalog; PLG-ANF-010:
# old daemons keep working because the backend owns the fallback list)
CORE_FEATURES = [
    {"flag": "zaag", "color": "#ef4444", "priority": 10},
    {"flag": "triplet_kick", "color": "#a855f7", "priority": 20},
    {"flag": "reverse_bass", "color": "#3b82f6", "priority": 30},
    {"flag": "metal_wall", "color": "#f97316", "priority": 40},
]

_SCRIPT_RE = re.compile(r"<\s*script[^>]*>.*?<\s*/\s*script\s*>", re.IGNORECASE | re.DOTALL)
_ONATTR_RE = re.compile(r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.IGNORECASE)
_JSURL_RE = re.compile(r"javascript\s*:", re.IGNORECASE)


def sanitize_svg(svg: str) -> str:
    """RSK-6: strip active content from an SVG icon string."""
    out = _SCRIPT_RE.sub("", svg)
    out = _ONATTR_RE.sub("", out)
    out = _JSURL_RE.sub("", out)
    return out


def known_feature_flags() -> set:
    """PLG-ANF-013: every flag name the backend accepts from daemon heartbeats - the
    core fallback flags (old daemons, PLG-ANF-010) plus the [ui].flag of every enabled
    plugin (installed + builtin), same source as GET /api/features."""
    flags = {f["flag"] for f in CORE_FEATURES}
    try:
        for pkg in get_storage().list_packages():
            if not pkg.get("enabled", True):
                continue
            ui = pkg.get("ui") or {}
            if ui.get("flag"):
                flags.add(str(ui["flag"]))
    except Exception:
        logger.exception("known_feature_flags: plugin listing failed, core flags only")
    return flags


@router.get("/api/features")
def get_features():
    """Merged feature catalog + theme plugins; public read-only (PLG-ANF-011/013).
    Builtin + installed plugins contribute their [ui] metadata; the per-plugin config
    keys ui_color / ui_icon override the manifest color/icon."""
    storage = get_storage()
    features = {f["flag"]: dict(f) for f in CORE_FEATURES}
    themes = []
    for pkg in storage.list_packages():
        if not pkg.get("enabled", True):
            continue
        ui = pkg.get("ui") or {}
        if ui.get("flag"):
            entry = features.setdefault(ui["flag"], {"flag": ui["flag"]})
            for key in ("color", "priority"):
                if ui.get(key) is not None:
                    entry[key] = ui[key]
            icon_rel = ui.get("icon")
            if icon_rel and pkg.get("path"):
                icon_path = Path(pkg["path"]) / icon_rel
                try:
                    if icon_path.is_file() and icon_path.resolve().is_relative_to(Path(pkg["path"]).resolve()):
                        entry["icon"] = sanitize_svg(icon_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
            entry["plugin"] = pkg["id"]
            # PLG-ANF-013: per-plugin config overrides of the UI metadata
            cfg = pkg.get("config") or {}
            if isinstance(cfg.get("ui_color"), str) and cfg["ui_color"]:
                entry["color"] = cfg["ui_color"]
            if isinstance(cfg.get("ui_icon"), str) and cfg["ui_icon"]:
                entry["icon"] = sanitize_svg(cfg["ui_icon"])
        if pkg.get("kind") == "theme":
            theme = {"plugin": pkg["id"], "name": pkg.get("name")}
            if pkg.get("path"):
                pkg_path = Path(pkg["path"])
                tokens_path = pkg_path / "theme" / "tokens.json"
                try:
                    if tokens_path.is_file():
                        data = json.loads(tokens_path.read_text(encoding="utf-8"))
                        if isinstance(data, dict):
                            theme["tokens"] = {str(k): str(v) for k, v in data.items()}
                except (OSError, ValueError):
                    pass
                # D-622/THEME-3: optional overrides.css, served via /plugins-static
                overrides = pkg_path / "theme" / "overrides.css"
                if overrides.is_file():
                    theme["css"] = "theme/overrides.css"
            themes.append(theme)
    return {
        "features": sorted(features.values(), key=lambda f: f.get("priority", 100)),
        "themes": themes,
    }


@router.get("/plugins-static/{plugin_id}/{file_path:path}")
def plugin_static(plugin_id: str, file_path: str):
    """Serve a file of a plugin package (JS bundles, icons, theme CSS) - path
    traversal is rejected; installed AND builtin packages are readable (D-622/THEME-3)."""
    storage = get_storage()
    pkg_dir = storage.installed_dir_for(plugin_id) or storage.builtin_dir_for(plugin_id)
    if pkg_dir is None:
        raise HTTPException(status_code=404, detail={"error": {"code": "not_found", "message": "unbekanntes Plugin"}})
    target = (pkg_dir / file_path).resolve()
    if not str(target).startswith(str(pkg_dir.resolve())) or not target.is_file():
        raise HTTPException(status_code=404, detail={"error": {"code": "not_found", "message": "Datei nicht gefunden"}})
    if file_path.endswith(".svg"):
        return Response(content=sanitize_svg(target.read_text(encoding="utf-8")), media_type="image/svg+xml")
    return FileResponse(target)
