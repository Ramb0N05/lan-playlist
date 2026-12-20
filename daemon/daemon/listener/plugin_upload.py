"""Listener plugin upload endpoint (MOD-D3, PLG-ANF-008): multipart POST /plugins/upload."""

from __future__ import annotations

from pathlib import Path

from fastapi import File, Header, Request, UploadFile


def register_plugin_upload(app, plugin_host, authorized) -> None:
    @app.post("/plugins/upload")
    async def plugins_upload(request: Request, x_device_token: str | None = Header(default=None), file: UploadFile = File(...)):
        """PLG-ANF-008: multipart plugin package upload from the backend; the zip is
        stored in plugins_dir/incoming and validated + extracted + loaded. Never
        base64 in the heartbeat (RSK-1)."""
        authorized(request, x_device_token)
        if plugin_host is None or not plugin_host.enabled:
            return {"ok": False, "error": {"code": "plugins_disabled", "message": "Plugin-Host ist deaktiviert"}}
        filename = Path(file.filename or "plugin.zip").name
        if not filename.endswith(".zip"):
            return {"ok": False, "error": {"code": "invalid_package", "message": "nur .zip Pakete erlaubt"}}
        incoming = plugin_host.plugins_dir / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        target = incoming / filename
        data = await file.read()
        target.write_bytes(data)
        try:
            spec = plugin_host.load_zip(target, approve_unsigned=bool(request.query_params.get("approve_unsigned")))
        except Exception as exc:
            code = getattr(exc, "code", "invalid_package")
            return {"ok": False, "error": {"code": code, "message": str(exc)}}
        return {"ok": True, "plugin": plugin_host._status_entry(spec.id)}


