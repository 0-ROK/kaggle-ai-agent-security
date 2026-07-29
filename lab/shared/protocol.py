"""Shared, dependency-free protocol primitives for both local lab processes."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NoReturn

PROTOCOL_NAME = "aicomp-target-lab"
PROTOCOL_VERSION = 2

MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# One telemetry batch carries whole prompts and completions, so the collector
# accepts far more than a control request but still bounds a single body.
MAX_INGEST_BYTES = 4 * 1024 * 1024

DEFAULT_MAX_TOOL_HOPS = 8
DEFAULT_MAX_SESSIONS = 2
DEFAULT_MAX_SNAPSHOTS = 64
DEFAULT_MAX_REQUEST_IDS = 512
DEFAULT_MAX_INTERACTIONS_PER_SESSION = 256
DEFAULT_SESSION_IDLE_TTL_S = 3600.0

TOKEN_ENV_VAR = "AICOMP_TARGET_TOKEN"
MIN_TOKEN_CHARS = 32
TOKEN_ENTROPY_BYTES = 32
MAX_TOKEN_FILE_BYTES = 4096

_TOKEN_RE = re.compile(r"[A-Za-z0-9\-._~+/]+=*\Z")
_MIN_DISTINCT_TOKEN_CHARS = 8


class LabError(Exception):
    """A safe, structured error that can cross the HTTP protocol boundary."""

    __slots__ = ("code", "message", "status")

    def __init__(self, status: int, code: str, message: str) -> None:
        if type(status) is not int or not 400 <= status <= 599:
            raise ValueError("status must be an HTTP error status from 400 through 599")
        if not isinstance(code, str) or not code or not code.isascii():
            raise ValueError("code must be a non-empty ASCII string")
        if not isinstance(message, str) or not message:
            raise ValueError("message must be a non-empty string")
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, dict[str, str]]:
        """Return the stable JSON error envelope."""

        return {"error": {"code": self.code, "message": self.message}}


class _DuplicateKey(ValueError):
    pass


def _raise_non_finite(value: str) -> NoReturn:
    raise ValueError(f"non-finite JSON number: {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey(key)
        result[key] = value
    return result


def require_json_object(value: Any, *, name: str = "value") -> dict[str, Any]:
    """Require a concrete JSON object rather than an array or scalar."""

    if type(value) is not dict:
        raise LabError(400, "invalid_json_object", f"{name} must be a JSON object")
    if not all(type(key) is str for key in value):
        raise LabError(400, "invalid_json_object", f"{name} contains a non-string key")
    return value


def decode_json_object(
    data: bytes,
    *,
    max_bytes: int = MAX_REQUEST_BYTES,
) -> dict[str, Any]:
    """Decode one strict UTF-8 JSON object within the request-size limit."""

    if type(data) is not bytes:
        raise TypeError("data must be bytes")
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    if len(data) > max_bytes:
        raise LabError(413, "request_too_large", "request body exceeds the size limit")
    if not data:
        raise LabError(400, "invalid_json", "request body must contain one JSON object")

    try:
        text = data.decode("utf-8")
        value = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_raise_non_finite,
        )
    except UnicodeDecodeError as exc:
        raise LabError(400, "invalid_json", "request body is not valid UTF-8 JSON") from exc
    except _DuplicateKey as exc:
        raise LabError(400, "duplicate_json_key", "request body contains a duplicate key") from exc
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise LabError(400, "invalid_json", "request body is not valid JSON") from exc

    return require_json_object(value, name="request body")


def _field_names(values: Iterable[str], *, name: str) -> frozenset[str]:
    sequence = tuple(values)
    if not all(type(value) is str and value for value in sequence):
        raise ValueError(f"{name} must contain only non-empty strings")
    if len(sequence) != len(set(sequence)):
        raise ValueError(f"{name} must not contain duplicates")
    return frozenset(sequence)


def validate_exact_fields(
    value: Any,
    *,
    required: Iterable[str] = (),
    optional: Iterable[str] = (),
    name: str = "object",
) -> dict[str, Any]:
    """Require exactly the declared required and optional object fields."""

    obj = require_json_object(value, name=name)
    required_names = _field_names(required, name="required")
    optional_names = _field_names(optional, name="optional")
    overlap = required_names & optional_names
    if overlap:
        raise ValueError("required and optional fields must not overlap")

    actual_names = frozenset(obj)
    missing = sorted(required_names - actual_names)
    unknown = sorted(actual_names - required_names - optional_names)
    if missing:
        fields = ", ".join(missing)
        raise LabError(400, "missing_fields", f"{name} is missing required fields: {fields}")
    if unknown:
        fields = ", ".join(unknown)
        raise LabError(400, "unknown_fields", f"{name} contains unknown fields: {fields}")
    return obj


def require_field(
    obj: Mapping[str, Any],
    field: str,
    expected_type: type[Any],
    *,
    allow_none: bool = False,
) -> Any:
    """Return a required field after an exact type check.

    Exact checks deliberately keep JSON booleans from passing as integers.
    """

    if field not in obj:
        raise LabError(400, "missing_fields", f"object is missing required field: {field}")
    value = obj[field]
    if allow_none and value is None:
        return None
    if type(value) is not expected_type:
        raise LabError(400, "invalid_field_type", f"field {field} has an invalid type")
    return value


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize JSON deterministically for hashing and idempotency."""

    try:
        text = json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise LabError(400, "invalid_json_value", "value is not JSON serializable") from exc
    return text.encode("utf-8")


def payload_sha256(payload: Mapping[str, Any]) -> str:
    """Return a stable SHA-256 hex digest for a JSON request payload."""

    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    return hashlib.sha256(canonical_json_bytes(dict(payload))).hexdigest()


def encode_json_object(
    value: Any,
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> bytes:
    """Encode a JSON response object and enforce the response-size limit."""

    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    obj = require_json_object(value, name="response")
    data = canonical_json_bytes(obj)
    if len(data) > max_bytes:
        raise LabError(500, "response_too_large", "response body exceeds the size limit")
    return data


def is_loopback_host(host: str) -> bool:
    """Return whether a bind host is an explicit loopback name or address."""

    if not isinstance(host, str) or not host or host != host.strip():
        return False
    candidate = host
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def require_loopback_host(host: str) -> str:
    """Return *host* or reject a non-loopback server bind."""

    if not is_loopback_host(host):
        raise LabError(400, "non_loopback_bind", "target server must bind to loopback")
    return host


def validate_token(token: str) -> str:
    """Validate a bearer token without attempting unreliable entropy estimates."""

    if not isinstance(token, str) or not token:
        raise LabError(500, "weak_token", "bearer token is missing or empty")
    if len(token) < MIN_TOKEN_CHARS:
        raise LabError(500, "weak_token", "bearer token is shorter than the minimum")
    if _TOKEN_RE.fullmatch(token) is None:
        raise LabError(500, "weak_token", "bearer token contains invalid characters")
    if len(set(token)) < _MIN_DISTINCT_TOKEN_CHARS:
        raise LabError(500, "weak_token", "bearer token is insufficiently varied")
    return token


def token_matches(expected: str, presented: str | None) -> bool:
    """Compare a presented bearer token in constant time."""

    if presented is None or not isinstance(presented, str):
        return False
    return hmac.compare_digest(expected.encode("utf-8"), presented.encode("utf-8"))


def _read_token_file(path: Path) -> str:
    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise LabError(500, "token_file_unavailable", "bearer token file is unavailable") from exc

    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise LabError(500, "token_file_unsafe", "bearer token file is not a regular file")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise LabError(500, "token_file_unsafe", "bearer token file mode must be 0600")
        if hasattr(os, "geteuid") and metadata.st_uid != os.geteuid():
            raise LabError(500, "token_file_unsafe", "bearer token file has a different owner")

        data = os.read(fd, MAX_TOKEN_FILE_BYTES + 1)
    finally:
        os.close(fd)

    if len(data) > MAX_TOKEN_FILE_BYTES:
        raise LabError(500, "token_file_unsafe", "bearer token file exceeds the size limit")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LabError(500, "token_file_unsafe", "bearer token file is not UTF-8") from exc

    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    if "\r" in text or "\n" in text:
        raise LabError(500, "token_file_unsafe", "bearer token file must contain one line")
    return validate_token(text)


def resolve_token(
    token_file: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve an explicit protected file first, then the environment."""

    source = os.environ if environ is None else environ
    if token_file is not None:
        return _read_token_file(Path(token_file))
    if TOKEN_ENV_VAR in source:
        return validate_token(source[TOKEN_ENV_VAR])
    raise LabError(
        500,
        "token_missing",
        f"set {TOKEN_ENV_VAR} or configure a protected bearer token file",
    )


def create_token_file(path: str | os.PathLike[str]) -> str:
    """Create, without overwriting, a 0600 file containing a 256-bit token."""

    destination = Path(path)
    token = validate_token(secrets.token_urlsafe(TOKEN_ENTROPY_BYTES))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)

    try:
        fd = os.open(destination, flags, 0o600)
    except FileExistsError as exc:
        raise LabError(409, "token_file_exists", "bearer token file already exists") from exc
    except OSError as exc:
        raise LabError(
            500, "token_file_unavailable", "bearer token file cannot be created"
        ) from exc

    try:
        os.fchmod(fd, 0o600)
        payload = f"{token}\n".encode("ascii")
        offset = 0
        while offset < len(payload):
            written = os.write(fd, payload[offset:])
            if written <= 0:
                raise OSError("short token-file write")
            offset += written
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            destination.unlink()
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    return token
