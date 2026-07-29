"""Loopback HTTP boundary rules shared by the Observer and Operator consoles.

Both consoles expose a browser surface over ``http.server`` with the same
obligations: reject ambiguous request framing, answer with one JSON error
envelope, and serve every response under the same hardening headers.  Keeping
those rules here means a fix reaches both servers at once.

These are free functions and one plain class, deliberately not a request
handler mixin.  Every helper takes what it needs as an argument, so nothing
depends on an implicit ``self`` contract, no method resolution order decides
behaviour, and each rule can be tested without constructing a handler.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterable
from email.message import Message
from http import cookies
from typing import Any, BinaryIO, Final, Generic, TypeVar

from .protocol import LabError, decode_json_object, token_matches

_JSON_CONTENT_TYPE: Final[str] = "application/json"
DEFAULT_CLIENT_IO_TIMEOUT_S: Final[float] = 30.0
_HTTP_FIELD_NAME_CHARS: Final[frozenset[str]] = frozenset(
    "!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)

# Neither console loads an off-origin script, style, font, or image, so the
# policy can stay closed.  ``data:`` images cover the inline blank favicon.
CONTENT_SECURITY_POLICY: Final[str] = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

_SECURITY_HEADERS: Final[tuple[tuple[str, str], ...]] = (
    ("Cache-Control", "no-store"),
    ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Permissions-Policy", "camera=(), geolocation=(), microphone=()"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
)

Payload = TypeVar("Payload")


def validate_client_io_timeout(value: int | float) -> float:
    """Return a finite positive accepted-socket inactivity timeout."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("client_io_timeout_s must be a number")
    resolved = float(value)
    if not math.isfinite(resolved) or resolved <= 0:
        raise ValueError("client_io_timeout_s must be finite and positive")
    return resolved


def security_headers() -> tuple[tuple[str, str], ...]:
    """Return the (name, value) pairs every console response must carry."""

    return _SECURITY_HEADERS


def session_cookie(name: str, value: str, max_age: int) -> str:
    """Render one console session cookie; ``max_age=0`` clears it."""

    return f"{name}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"


def presented_cookie(headers: Message, name: str) -> str | None:
    """Return one cookie value, refusing ambiguous or unparsable jars."""

    values = headers.get_all("Cookie", failobj=[])
    if len(values) != 1:
        return None
    try:
        jar = cookies.SimpleCookie(values[0])
    except cookies.CookieError:
        return None
    morsel = jar.get(name)
    return None if morsel is None else morsel.value


def bearer_matches(headers: Message, expected: str) -> bool:
    """Compare a single ``Authorization: Bearer`` header in constant time."""

    values = headers.get_all("Authorization", failobj=[])
    if len(values) != 1:
        return False
    scheme, separator, presented = values[0].partition(" ")
    return separator == " " and scheme == "Bearer" and token_matches(expected, presented)


def validate_request_headers(headers: Message) -> None:
    """Reject malformed parsed headers before routing or body framing.

    ``BaseHTTPRequestHandler`` delegates to the permissive email parser.  That
    parser can discard a line such as ``Content-Length : 10`` and continue as
    though no body were declared, or preserve obsolete line folding inside a
    raw value.  Either result is unsafe on a persistent connection because the
    unread bytes can become a second request.
    """

    if headers.defects:
        raise LabError(400, "invalid_request_headers", "request headers are malformed")
    for name, raw_value in headers.raw_items():
        if not name or any(character not in _HTTP_FIELD_NAME_CHARS for character in name):
            raise LabError(400, "invalid_request_headers", "request headers are malformed")
        if "\r" in raw_value or "\n" in raw_value:
            raise LabError(400, "invalid_request_headers", "request headers are malformed")


def require_no_body(headers: Message) -> None:
    """Reject any request that declares a body where none is allowed."""

    if headers.get_all("Transfer-Encoding", failobj=[]):
        raise LabError(
            400,
            "unsupported_transfer_encoding",
            "transfer-encoded request bodies are not supported",
        )
    lengths = headers.get_all("Content-Length", failobj=[])
    if len(lengths) > 1:
        raise LabError(400, "unexpected_request_body", "request body is not allowed")
    if lengths and (not lengths[0].isascii() or not lengths[0].isdecimal() or int(lengths[0]) != 0):
        raise LabError(400, "unexpected_request_body", "request body is not allowed")


def read_json_body(headers: Message, rfile: BinaryIO, *, max_bytes: int) -> dict[str, Any]:
    """Read one length-delimited JSON object through the strict boundary.

    Transfer-encoded bodies are refused outright rather than decoded, so the
    declared length is always the length actually read.
    """

    if headers.get_all("Transfer-Encoding", failobj=[]):
        raise LabError(
            400,
            "unsupported_transfer_encoding",
            "transfer-encoded request bodies are not supported",
        )
    lengths = headers.get_all("Content-Length", failobj=[])
    if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
        raise LabError(411, "content_length_required", "Content-Length is required")
    length = int(lengths[0])
    if length > max_bytes:
        raise LabError(413, "request_too_large", "request body exceeds the size limit")
    content_types = headers.get_all("Content-Type", failobj=[])
    if (
        len(content_types) != 1
        or content_types[0].split(";", 1)[0].strip().casefold() != _JSON_CONTENT_TYPE
    ):
        raise LabError(415, "invalid_content_type", "Content-Type must be application/json")
    data = rfile.read(length)
    if len(data) != length:
        raise LabError(400, "incomplete_request_body", "request body is incomplete")
    return decode_json_object(data, max_bytes=max_bytes)


def classify_error(
    exc: BaseException,
    *,
    internal_code: str,
    internal_message: str,
) -> tuple[int, str, str] | None:
    """Map one request failure to an envelope, or ``None`` to close quietly.

    A broken connection or an accepted-socket inactivity timeout closes
    without a response.  Everything else -- including an :class:`OSError`
    raised by server-side I/O -- becomes a status the caller can act on,
    because a silently dropped socket is indistinguishable from a crash.
    """

    if isinstance(exc, LabError):
        return exc.status, exc.code, exc.message
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
        return None
    return 500, internal_code, internal_message


class MethodNotAllowed(LabError):
    """A 405 that carries the Allow header the status is required to have.

    RFC 9110 obliges an origin server answering 405 to name the methods the
    target resource does support, so the allowed set is a constructor argument
    rather than something a caller can forget.
    """

    __slots__ = ("allow",)

    def __init__(self, allowed: Iterable[str]) -> None:
        allow = ", ".join(sorted({method for method in allowed}))
        if not allow:
            raise ValueError("a 405 must name at least one allowed method")
        super().__init__(405, "method_not_allowed", "method is not allowed")
        self.allow = allow


def allow_header(exc: BaseException) -> dict[str, str]:
    """Return the Allow header an error requires, or nothing."""

    allow = getattr(exc, "allow", None)
    return {"Allow": allow} if type(allow) is str and allow else {}


def unhandled_status_error(code: int) -> LabError:
    """Map a status the stdlib handler raised on its own into the lab envelope.

    ``BaseHTTPRequestHandler`` answers a request with no matching ``do_<METHOD>``
    -- and a malformed request line, an over-long header block, and an
    unsupported HTTP version -- before any routing runs, using an HTML page
    that carries none of a service's headers or error contract.  Handlers
    override ``send_error`` and render this instead.

    The status is preserved.  501 there means the server implements the method
    for no resource at all, which is what 501 is for; 405 is for a method the
    server does know but does not allow on the target resource, and it obliges
    the response to carry Allow, which this path cannot populate.  Only the
    stdlib's message is dropped, because it echoes the request back.
    """

    # The stdlib passes an http.HTTPStatus, which is an IntEnum, so this
    # accepts any integer and normalises it before LabError's strict check.
    if not isinstance(code, int) or isinstance(code, bool):
        raise TypeError("code must be an integer HTTP status")
    status = int(code)
    if status == 501:
        return LabError(501, "method_not_implemented", "method is not implemented")
    status = status if 400 <= status <= 599 else 500
    if status < 500:
        return LabError(status, "invalid_request", "request could not be processed")
    return LabError(status, "server_error", "server error")


class TtlSessionStore(Generic[Payload]):
    """Opaque browser session values with a deadline and an optional payload.

    ``on_expire`` runs outside the lock so a lifecycle callback can take its
    own locks without ordering against this one.
    """

    def __init__(
        self,
        *,
        ttl_s: float,
        value_factory: Callable[[], str],
        clock: Callable[[], float] = time.monotonic,
        on_expire: Callable[[Payload], None] | None = None,
    ) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        if not callable(value_factory):
            raise TypeError("value_factory must be callable")
        if on_expire is not None and not callable(on_expire):
            raise TypeError("on_expire must be callable")
        self._ttl_s = ttl_s
        self._value_factory = value_factory
        self._clock = clock
        self._on_expire = on_expire
        self._deadlines: dict[str, float] = {}
        self._payloads: dict[str, Payload] = {}
        self._lock = threading.RLock()

    def create(self, payload: Payload) -> str:
        self.expire_due()
        value = self._value_factory()
        with self._lock:
            self._deadlines[value] = self._clock() + self._ttl_s
            self._payloads[value] = payload
        return value

    def payload_for(self, value: str | None) -> Payload | None:
        if value is None:
            return None
        self.expire_due()
        with self._lock:
            return self._payloads.get(value)

    def contains(self, value: str | None) -> bool:
        if value is None:
            return False
        self.expire_due()
        with self._lock:
            return value in self._payloads

    def revoke(self, value: str | None) -> Payload | None:
        """Drop one session and return its payload, or None if it was absent.

        Use :meth:`discard` instead when the payload type includes ``None``,
        because this return value cannot tell the two apart.
        """

        present, payload = self._pop(value)
        return payload if present else None

    def discard(self, value: str | None) -> bool:
        """Drop one session and report whether it had been present."""

        present, _payload = self._pop(value)
        return present

    def _pop(self, value: str | None) -> tuple[bool, Payload | None]:
        if value is None:
            return False, None
        self.expire_due()
        with self._lock:
            self._deadlines.pop(value, None)
            if value not in self._payloads:
                return False, None
            return True, self._payloads.pop(value)

    def count(self) -> int:
        self.expire_due()
        with self._lock:
            return len(self._payloads)

    def clear(self) -> None:
        with self._lock:
            self._deadlines.clear()
            self._payloads.clear()

    def expire_due(self) -> None:
        now = self._clock()
        with self._lock:
            expired = [value for value, deadline in self._deadlines.items() if deadline <= now]
            payloads = [self._payloads.pop(value) for value in expired]
            for value in expired:
                self._deadlines.pop(value, None)
        if self._on_expire is None:
            return
        for payload in payloads:
            self._on_expire(payload)


__all__ = [
    "CONTENT_SECURITY_POLICY",
    "DEFAULT_CLIENT_IO_TIMEOUT_S",
    "MethodNotAllowed",
    "TtlSessionStore",
    "allow_header",
    "bearer_matches",
    "classify_error",
    "presented_cookie",
    "read_json_body",
    "require_no_body",
    "security_headers",
    "session_cookie",
    "unhandled_status_error",
    "validate_client_io_timeout",
    "validate_request_headers",
]
