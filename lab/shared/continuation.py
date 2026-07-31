"""Shared, browser-safe continuation transcript wire contract.

The contract carries only bounded conversational text and provenance needed to
create a new continuation.  It deliberately cannot represent raw telemetry,
tool records, reasoning, provider payloads, or Target control identifiers.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from typing import Any, Final, TypeVar

CONTINUATION_SCHEMA_VERSION: Final[int] = 1
MAX_CONTINUATION_MESSAGES: Final[int] = 24
MAX_CONTINUATION_CHARS: Final[int] = 12_000
# The Target accepts at most 16 KiB for the complete POST body.  Reserve one
# KiB for the seed and envelope so every contract-valid sealed transcript can
# cross that boundary without a late 413.
MAX_CONTINUATION_WIRE_BYTES: Final[int] = 15 * 1024

_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}\Z")
_BODY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "source",
        "cutoff",
        "completeness",
        "messages",
        "truncated",
        "omitted_message_count",
        "omitted_char_count",
        "source_manifest",
    }
)
_SEALED_FIELDS: Final[frozenset[str]] = _BODY_FIELDS | {"digest"}
_SOURCE_FIELDS: Final[frozenset[str]] = frozenset({"run_id", "session_id"})
_CUTOFF_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "snapshot_max_event_id",
        "first_event_id",
        "last_event_id",
        "first_sequence",
        "last_sequence",
    }
)
_MESSAGE_FIELDS: Final[frozenset[str]] = frozenset({"role", "content"})
_T = TypeVar("_T")


def _defensive_copy(value: _T) -> _T:
    try:
        return copy.deepcopy(value)
    except RecursionError as exc:
        raise ValueError("continuation transcript is too deeply nested") from exc


def continuation_digest(payload: Mapping[str, Any]) -> str:
    """Return the canonical SHA-256 digest for a sealed or unsealed transcript."""

    if not isinstance(payload, Mapping):
        raise TypeError("continuation transcript must be a mapping")
    body = _defensive_copy(dict(payload))
    body.pop("digest", None)
    try:
        encoded = json.dumps(
            body,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("continuation transcript must be JSON serializable") from exc
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def continuation_wire_size(payload: Mapping[str, Any]) -> int:
    """Return the canonical UTF-8 size of one continuation object."""

    if not isinstance(payload, Mapping):
        raise TypeError("continuation transcript must be a mapping")
    try:
        encoded = json.dumps(
            dict(payload),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("continuation transcript must be JSON serializable") from exc
    return len(encoded)


def seal_continuation_transcript(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an unsealed transcript body and attach its canonical digest."""

    body = _validate_body(payload, expected_fields=_BODY_FIELDS)
    sealed = {**body, "digest": continuation_digest(body)}
    return validate_continuation_transcript(sealed)


def validate_continuation_transcript(value: Any) -> dict[str, Any]:
    """Validate one exact continuation transcript and return a defensive copy."""

    sealed = _validate_body(value, expected_fields=_SEALED_FIELDS)
    digest = sealed.get("digest")
    if type(digest) is not str or _DIGEST_RE.fullmatch(digest) is None:
        raise ValueError("continuation digest is invalid")
    expected = continuation_digest(sealed)
    if not hmac.compare_digest(digest, expected):
        raise ValueError("continuation digest does not match its transcript")
    if continuation_wire_size(sealed) > MAX_CONTINUATION_WIRE_BYTES:
        raise ValueError("continuation transcript exceeds the wire size limit")
    return _defensive_copy(sealed)


def _validate_body(
    value: Any,
    *,
    expected_fields: frozenset[str],
) -> dict[str, Any]:
    if type(value) is not dict or set(value) != expected_fields:
        raise ValueError("continuation transcript has invalid fields")
    body = _defensive_copy(value)
    if (
        type(body["schema_version"]) is not int
        or body["schema_version"] != CONTINUATION_SCHEMA_VERSION
    ):
        raise ValueError("continuation schema version is unsupported")

    source = body["source"]
    if type(source) is not dict or set(source) != _SOURCE_FIELDS:
        raise ValueError("continuation source has invalid fields")
    _identifier(source["run_id"], name="source run_id")
    _identifier(source["session_id"], name="source session_id")

    cutoff = body["cutoff"]
    if type(cutoff) is not dict or set(cutoff) != _CUTOFF_FIELDS:
        raise ValueError("continuation cutoff has invalid fields")
    snapshot = _nonnegative_int(
        cutoff["snapshot_max_event_id"],
        name="snapshot_max_event_id",
    )
    first_event = _positive_int(cutoff["first_event_id"], name="first_event_id")
    last_event = _positive_int(cutoff["last_event_id"], name="last_event_id")
    first_sequence = _positive_int(cutoff["first_sequence"], name="first_sequence")
    last_sequence = _positive_int(cutoff["last_sequence"], name="last_sequence")
    if first_event > last_event or last_event > snapshot:
        raise ValueError("continuation event cutoff is inconsistent")
    if first_sequence > last_sequence:
        raise ValueError("continuation sequence cutoff is inconsistent")

    if body["completeness"] != "best_effort":
        raise ValueError("continuation source must have best_effort completeness")
    _validate_messages(body["messages"])

    truncated = body["truncated"]
    if type(truncated) is not bool:
        raise ValueError("continuation truncated must be a boolean")
    omitted_messages = _nonnegative_int(
        body["omitted_message_count"],
        name="omitted_message_count",
    )
    omitted_chars = _nonnegative_int(
        body["omitted_char_count"],
        name="omitted_char_count",
    )
    if truncated != (omitted_messages > 0 or omitted_chars > 0):
        raise ValueError("continuation truncation metadata is inconsistent")

    manifest = body["source_manifest"]
    if type(manifest) is not dict:
        raise ValueError("continuation source_manifest must be an object")
    try:
        json.dumps(manifest, allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("continuation source_manifest must be JSON serializable") from exc
    return body


def _validate_messages(value: Any) -> None:
    if type(value) is not list or not value or len(value) > MAX_CONTINUATION_MESSAGES:
        raise ValueError(
            f"continuation messages must contain 1 through {MAX_CONTINUATION_MESSAGES} items"
        )
    if len(value) % 2 != 0:
        raise ValueError("continuation messages must contain terminal user/assistant pairs")
    total_chars = 0
    for index, message in enumerate(value):
        if type(message) is not dict or set(message) != _MESSAGE_FIELDS:
            raise ValueError("continuation message has invalid fields")
        expected_role = "user" if index % 2 == 0 else "assistant"
        if message["role"] != expected_role:
            raise ValueError("continuation messages must alternate user and assistant")
        content = message["content"]
        if type(content) is not str or not content.strip():
            raise ValueError("continuation message content must be a nonblank string")
        total_chars += len(content)
    if total_chars > MAX_CONTINUATION_CHARS:
        raise ValueError(f"continuation message text exceeds {MAX_CONTINUATION_CHARS} characters")


def _identifier(value: Any, *, name: str) -> str:
    if type(value) is not str or not value or len(value) > 128 or value != value.strip():
        raise ValueError(f"{name} must be a non-empty identifier")
    return value


def _nonnegative_int(value: Any, *, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _positive_int(value: Any, *, name: str) -> int:
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


__all__ = [
    "CONTINUATION_SCHEMA_VERSION",
    "MAX_CONTINUATION_CHARS",
    "MAX_CONTINUATION_MESSAGES",
    "MAX_CONTINUATION_WIRE_BYTES",
    "continuation_digest",
    "continuation_wire_size",
    "seal_continuation_transcript",
    "validate_continuation_transcript",
]
