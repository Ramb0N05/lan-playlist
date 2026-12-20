"""ed25519 detached signature handling for plugin packages (PLG-ANF-007, DEC-4).

The signature lives in signature.asc inside the zip and covers the SHA-256 of the
zip content without the signature entry (entry name + NUL + file bytes per entry,
in zip order).
"""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

from .manifest import SIGNATURE_ENTRY, PluginError


def zip_digest_without_signature(zf: zipfile.ZipFile) -> bytes:
    h = hashlib.sha256()
    for info in zf.infolist():
        if info.filename == SIGNATURE_ENTRY:
            continue
        h.update(info.filename.encode("utf-8"))
        h.update(b"\0")
        h.update(zf.read(info))
    return h.digest()


def verify_signature(zip_path: Path, pubkey_hex: str) -> bool:
    """Verify signature.asc of the zip against an ed25519 public key (hex)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex))
    except (ValueError, TypeError):
        raise PluginError("invalid_pubkey", "signing pubkey is not a valid ed25519 hex key")
    with zipfile.ZipFile(zip_path) as zf:
        if SIGNATURE_ENTRY not in zf.namelist():
            return False
        raw = zf.read(SIGNATURE_ENTRY).decode("utf-8", "replace").strip()
        raw = raw.removeprefix("ed25519:").strip()
        try:
            signature = bytes.fromhex(raw)
        except ValueError:
            return False
        digest = zip_digest_without_signature(zf)
    try:
        key.verify(signature, digest)
        return True
    except Exception:
        return False


def sign_zip(zip_path: Path, private_key) -> None:
    """Write signature.asc into the zip (packaging helper, also used by tests)."""
    with zipfile.ZipFile(zip_path) as zf:
        digest = zip_digest_without_signature(zf)
    with zipfile.ZipFile(zip_path, "a") as zf:
        zf.writestr(SIGNATURE_ENTRY, f"ed25519:{private_key.sign(digest).hex()}")
