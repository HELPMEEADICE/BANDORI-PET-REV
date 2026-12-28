from __future__ import annotations

import zipfile

from bandori_core import _pet_plugin as native

from .models import SignatureInfo

FILES_MANIFEST_PATH = "META-INF/files.json"
PUBLIC_KEY_PATH = "META-INF/public_key.ed25519"
SIGNATURE_PATH = "META-INF/signature.ed25519"
SIGNATURE_META_PATHS = frozenset({FILES_MANIFEST_PATH, PUBLIC_KEY_PATH, SIGNATURE_PATH})


def publisher_fingerprint(raw_public_key: bytes) -> str:
    return native.fingerprint(raw_public_key)


def verify_archive_signature(
    archive: zipfile.ZipFile,
    *,
    trusted_fingerprints: set[str] | None = None,
) -> SignatureInfo:
    stream = archive.fp
    if stream is None:
        return SignatureInfo(status="invalid", message="Plugin archive is closed")
    try:
        offset = stream.tell()
        try:
            stream.seek(0)
            data = stream.read((256 << 20) + 1)
        finally:
            stream.seek(offset)
        return SignatureInfo.from_dict(native.verify_archive(data, list(trusted_fingerprints or ())))
    except (OSError, ValueError):
        return SignatureInfo(status="invalid", message="Could not read plugin signature")


def build_signed_files_document(
    files: dict[str, bytes],
    *,
    publisher: str = "",
) -> bytes:
    """Build the canonical bytes that publisher tooling must sign."""
    return native.signed_document(files, str(publisher or ""))
