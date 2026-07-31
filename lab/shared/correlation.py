"""Safe public correlation derived from private Target request identifiers."""

from __future__ import annotations

import hashlib
import re
from typing import Final

_PRIVATE_REQUEST_ID_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_PUBLIC_CORRELATION_DOMAIN: Final[bytes] = b"aicomp.operator-target.public-correlation.v1\0"


def public_request_correlation(request_id: str) -> str:
    """Derive a non-secret interaction identifier from one private request ID."""

    if type(request_id) is not str or _PRIVATE_REQUEST_ID_RE.fullmatch(request_id) is None:
        raise ValueError("request_id must be exactly 64 lowercase hexadecimal characters")
    digest = hashlib.sha256(_PUBLIC_CORRELATION_DOMAIN + bytes.fromhex(request_id)).hexdigest()
    return f"interaction_{digest}"


__all__ = ["public_request_correlation"]
