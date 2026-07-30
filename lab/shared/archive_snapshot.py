"""Opaque authenticated archive snapshot envelope wire format."""

from __future__ import annotations

import base64
import binascii
from typing import Any, Final

ARCHIVE_SNAPSHOT_VERSION: Final[str] = "v1"
ARCHIVE_SNAPSHOT_MAX_CHARS: Final[int] = 2_048
ARCHIVE_SNAPSHOT_SIGNATURE_BYTES: Final[int] = 32


def encode_archive_snapshot_envelope(payload: bytes, signature: bytes) -> str:
    """Encode server-owned claims and their MAC without exposing their schema."""

    if type(payload) is not bytes or not payload:
        raise ValueError("archive snapshot payload must be non-empty bytes")
    if type(signature) is not bytes or len(signature) != ARCHIVE_SNAPSHOT_SIGNATURE_BYTES:
        raise ValueError("archive snapshot signature is invalid")
    encoded_payload = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    encoded_signature = base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
    value = f"{ARCHIVE_SNAPSHOT_VERSION}.{encoded_payload}.{encoded_signature}"
    if len(value) > ARCHIVE_SNAPSHOT_MAX_CHARS:
        raise ValueError("archive snapshot exceeds its wire limit")
    return value


def decode_archive_snapshot_envelope(value: Any) -> tuple[bytes, bytes]:
    """Validate the opaque envelope shape without interpreting server claims."""

    if (
        type(value) is not str
        or not value
        or len(value) > ARCHIVE_SNAPSHOT_MAX_CHARS
        or not value.isascii()
    ):
        raise ValueError("archive snapshot is invalid")
    parts = value.split(".")
    if len(parts) != 3 or parts[0] != ARCHIVE_SNAPSHOT_VERSION:
        raise ValueError("archive snapshot is invalid")
    try:
        payload = _decode_unpadded_base64(parts[1])
        signature = _decode_unpadded_base64(parts[2])
    except (binascii.Error, ValueError) as exc:
        raise ValueError("archive snapshot is invalid") from exc
    if not payload or len(signature) != ARCHIVE_SNAPSHOT_SIGNATURE_BYTES:
        raise ValueError("archive snapshot is invalid")
    return payload, signature


def _decode_unpadded_base64(value: str) -> bytes:
    if not value or "=" in value:
        raise ValueError("base64 value must be non-empty and unpadded")
    padding = "=" * (-len(value) % 4)
    decoded = base64.b64decode(
        f"{value}{padding}",
        altchars=b"-_",
        validate=True,
    )
    if base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii") != value:
        raise ValueError("base64 value is not canonical")
    return decoded
