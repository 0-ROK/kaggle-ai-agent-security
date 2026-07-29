"""Authenticated loopback HTTP boundary for the local Operator console."""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

from lab.client.observer import ObserverReaderClient
from lab.client.target import RemoteTargetClient
from lab.shared.protocol import (
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    LabError,
    canonical_json_bytes,
    create_token_file,
    decode_json_object,
    encode_json_object,
    require_field,
    resolve_token,
    token_matches,
    validate_exact_fields,
    validate_token,
)

from .service import (
    MAX_CLIENT_MESSAGE_ID_CHARS,
    MAX_USER_MESSAGE_CHARS,
    OperatorError,
    OperatorService,
)

_JSON_CONTENT_TYPE: Final[str] = "application/json"
_OPERATOR_COOKIE: Final[str] = "aicomp_operator_session"
_SESSION_TTL_S: Final[int] = 8 * 60 * 60
_CONVERSATION_ID_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,256}")
_STATIC_DIR: Final[Path] = Path(__file__).with_name("static")
_STATIC_FILES: Final[dict[str, tuple[str, str]]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/auth-probe.js": ("auth-probe.js", "text/javascript; charset=utf-8"),
    "/model.js": ("model.js", "text/javascript; charset=utf-8"),
    "/web/static/target-identity.js": (
        "../../web/static/target-identity.js",
        "text/javascript; charset=utf-8",
    ),
    "/web/static/telemetry-model.js": (
        "../../web/static/telemetry-model.js",
        "text/javascript; charset=utf-8",
    ),
}
_CONTENT_SECURITY_POLICY: Final[str] = (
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
_RETRYABLE_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {"message_retry_required", "target_interaction_ambiguous"}
)
_CLEANUP_TIMEOUT_S: Final[float] = 1.0
# The transport default suits an unattended batch runner.  A browser request
# blocks a worker thread and pins the conversation's in-flight flag for the
# whole window, so the interactive gateway needs a far smaller ceiling to let
# the service's ambiguous-retry path actually be reachable.
DEFAULT_TARGET_TIMEOUT_S: Final[float] = 600.0


@dataclass(frozen=True, slots=True)
class _OperatorSession:
    owner_id: str
    expires_at: float


class _StreamSessionEnded(Exception):
    """Internal signal used to close a stream after logout or expiry."""


def _operator_cookie(value: str, max_age: int) -> str:
    return f"{_OPERATOR_COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"


class OperatorHTTPServer(ThreadingHTTPServer):
    """Own only browser authentication and high-level Operator routing."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        service: OperatorService,
        *,
        operator_token: str,
        target_manifest: Mapping[str, Any],
        reader_client: ObserverReaderClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        owner_id_factory: Callable[[], str] | None = None,
    ) -> None:
        host, port = server_address
        if host != "localhost":
            raise ValueError("Operator server must bind to literal localhost")
        if type(port) is not int or not 0 <= port <= 65_535:
            raise ValueError("port must be an integer from 0 through 65535")
        if not isinstance(service, OperatorService):
            raise TypeError("service must be an OperatorService")
        if not isinstance(target_manifest, Mapping):
            raise TypeError("target_manifest must be a mapping")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if owner_id_factory is not None and not callable(owner_id_factory):
            raise TypeError("owner_id_factory must be callable")

        self.service = service
        self.operator_token = validate_token(operator_token)
        self.reader_client = reader_client
        self.target_manifest = copy.deepcopy(dict(target_manifest))
        # Validate that the manifest is safe to project before opening a socket.
        canonical_json_bytes(self.target_manifest)
        self._clock = clock
        self._owner_id_factory = (
            owner_id_factory
            if owner_id_factory is not None
            else lambda: f"owner_{secrets.token_hex(32)}"
        )
        self._sessions: dict[str, _OperatorSession] = {}
        self._active_stream_tokens: dict[str, str] = {}
        self._sessions_lock = threading.RLock()
        self._service_shutdown = False
        super().__init__(server_address, OperatorRequestHandler)
        bound_port = self.server_address[1]
        self.expected_host = f"localhost:{bound_port}"
        self.expected_origin = f"http://localhost:{bound_port}"

    @property
    def capabilities(self) -> dict[str, Any]:
        return {
            "target": {"manifest": copy.deepcopy(self.target_manifest)},
            "live": {"configured": self.reader_client is not None},
            "message": {"max_chars": MAX_USER_MESSAGE_CHARS},
        }

    def create_operator_session(self) -> tuple[str, str]:
        self._expire_sessions()
        owner_id = self._owner_id_factory()
        if (
            type(owner_id) is not str
            or not owner_id
            or len(owner_id) > 256
            or owner_id != owner_id.strip()
        ):
            raise OperatorError(500, "invalid_owner_id", "operator owner ID is invalid")
        value = secrets.token_urlsafe(32)
        with self._sessions_lock:
            self._sessions[value] = _OperatorSession(
                owner_id=owner_id,
                expires_at=self._clock() + _SESSION_TTL_S,
            )
        return value, owner_id

    def owner_for_session(self, value: str | None) -> str | None:
        if value is None:
            return None
        self._expire_sessions()
        with self._sessions_lock:
            session = self._sessions.get(value)
            return None if session is None else session.owner_id

    def logout_session(self, value: str | None) -> bool:
        if value is None:
            return False
        self._expire_sessions()
        with self._sessions_lock:
            session = self._sessions.pop(value, None)
        if session is None:
            return False
        self._best_effort_lifecycle("logout", session.owner_id)
        return True

    def operator_session_count(self) -> int:
        self._expire_sessions()
        with self._sessions_lock:
            return len(self._sessions)

    def acquire_stream(self, owner_id: str) -> str:
        """Claim the one live stream for an owner, superseding any older one.

        A reservation outlives the browser connection that made it: the serving
        thread only learns that its socket closed when it next writes, which is
        bounded by the Observer's keepalive interval.  Refusing the new stream
        would fail an ``EventSource`` permanently, because a non-200 status
        stops it from reconnecting.  So the newest request always wins and the
        superseded thread retires itself on its next liveness check.
        """

        token = secrets.token_urlsafe(16)
        with self._sessions_lock:
            self._active_stream_tokens[owner_id] = token
        return token

    def stream_is_current(self, owner_id: str, token: str) -> bool:
        """Return whether *token* still holds the owner's live stream claim."""

        with self._sessions_lock:
            return self._active_stream_tokens.get(owner_id) == token

    def release_stream(self, owner_id: str, token: str) -> None:
        """Drop the claim only if a newer stream has not already taken it."""

        with self._sessions_lock:
            if self._active_stream_tokens.get(owner_id) == token:
                del self._active_stream_tokens[owner_id]

    def _expire_sessions(self) -> None:
        now = self._clock()
        with self._sessions_lock:
            expired = [
                (value, session.owner_id)
                for value, session in self._sessions.items()
                if session.expires_at <= now
            ]
            for value, _ in expired:
                self._sessions.pop(value, None)
        for _, owner_id in expired:
            self._best_effort_lifecycle("expire", owner_id)

    def _best_effort_lifecycle(self, method_name: str, *args: Any) -> None:
        try:
            getattr(self.service, method_name)(*args)
        except Exception:
            pass

    def server_close(self) -> None:
        with self._sessions_lock:
            self._sessions.clear()
            self._active_stream_tokens.clear()
        if not self._service_shutdown:
            self._service_shutdown = True
            self._best_effort_lifecycle("shutdown")
        super().server_close()


def build_operator_server(
    service: OperatorService,
    *,
    operator_token: str,
    target_manifest: Mapping[str, Any],
    reader_client: ObserverReaderClient | None = None,
    host: str = "localhost",
    port: int = 8767,
    clock: Callable[[], float] = time.monotonic,
    owner_id_factory: Callable[[], str] | None = None,
) -> OperatorHTTPServer:
    """Build the loopback Operator service without starting its request loop."""

    if host != "localhost":
        raise ValueError("Operator server must bind to literal localhost")
    return OperatorHTTPServer(
        (host, port),
        service,
        operator_token=operator_token,
        target_manifest=target_manifest,
        reader_client=reader_client,
        clock=clock,
        owner_id_factory=owner_id_factory,
    )


class OperatorRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aicomp-operator"
    sys_version = ""

    @property
    def operator(self) -> OperatorHTTPServer:
        if not isinstance(self.server, OperatorHTTPServer):
            raise RuntimeError("unexpected Operator server")
        return self.server

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _dispatch(self, method: str) -> None:
        try:
            self._route(method)
        except LabError as exc:
            self._error(exc.status, exc.code, exc.message)
        except (TypeError, ValueError):
            self._error(400, "invalid_request", "request is invalid")
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
        except Exception:
            self._error(500, "operator_internal_error", "operator request failed")

    def _route(self, method: str) -> None:
        self._require_host()
        if method in {"POST", "DELETE"}:
            self._require_origin()
        parsed = urlsplit(self.path)

        if parsed.path in _STATIC_FILES:
            self._require_get(method, parsed)
            self._static(parsed.path)
            return

        if parsed.path == "/v1/auth/session":
            if method == "POST":
                self._login(parsed)
                return
            if method == "DELETE":
                self._logout(parsed)
                return
            raise OperatorError(405, "method_not_allowed", "method is not allowed")

        presented_session, owner_id = self._authenticated_owner()
        if parsed.path == "/v1/capabilities":
            self._require_get(method, parsed)
            self._json(200, self.operator.capabilities)
            return
        if parsed.path == "/v1/conversation":
            self._require_get(method, parsed)
            self._json(
                200,
                {"conversation": self.operator.service.current_conversation(owner_id)},
            )
            return
        if parsed.path == "/v1/conversations":
            if method != "POST":
                raise OperatorError(405, "method_not_allowed", "method is not allowed")
            self._create_conversation(owner_id, parsed)
            return
        if parsed.path.startswith("/v1/conversations/"):
            self._conversation_route(method, parsed, presented_session, owner_id)
            return
        raise OperatorError(404, "endpoint_not_found", "endpoint was not found")

    def _login(self, parsed: Any) -> None:
        if parsed.query:
            raise OperatorError(400, "invalid_login_query", "login query is invalid")
        body = self._read_json()
        request = validate_exact_fields(body, required=("token",), name="login payload")
        token = require_field(request, "token", str)
        if not token_matches(self.operator.operator_token, token):
            raise OperatorError(401, "operator_unauthorized", "operator authentication is required")

        previous = self._presented_session()
        if previous is not None:
            self.operator.logout_session(previous)
        session, _ = self.operator.create_operator_session()
        self._json(
            200,
            {"ok": True, "expires_in_s": _SESSION_TTL_S},
            extra_headers={"Set-Cookie": _operator_cookie(session, _SESSION_TTL_S)},
        )

    def _logout(self, parsed: Any) -> None:
        if parsed.query:
            raise OperatorError(400, "invalid_logout_query", "logout query is invalid")
        self._require_no_body()
        session, _ = self._authenticated_owner()
        self.operator.logout_session(session)
        self._json(
            200,
            {"ok": True},
            extra_headers={"Set-Cookie": _operator_cookie("", 0)},
        )

    def _create_conversation(self, owner_id: str, parsed: Any) -> None:
        if parsed.query:
            raise OperatorError(
                400,
                "invalid_conversation_query",
                "conversation query is invalid",
            )
        body = self._read_json()
        request = validate_exact_fields(
            body,
            optional=("seed",),
            name="create conversation payload",
        )
        seed = request.get("seed")
        if seed is not None and (type(seed) is not int or not 0 <= seed < 2**31):
            raise OperatorError(
                400,
                "invalid_seed",
                "seed must be a 31-bit non-negative integer",
            )
        conversation = self.operator.service.create_conversation(owner_id, seed=seed)
        self._json(200, {"conversation": conversation})

    def _conversation_route(
        self,
        method: str,
        parsed: Any,
        presented_session: str,
        owner_id: str,
    ) -> None:
        parts = parsed.path.split("/")
        if len(parts) not in {4, 5} or parts[:3] != ["", "v1", "conversations"]:
            raise OperatorError(404, "endpoint_not_found", "endpoint was not found")
        conversation_id = parts[3]
        if _CONVERSATION_ID_RE.fullmatch(conversation_id) is None:
            raise OperatorError(404, "conversation_not_found", "conversation was not found")

        if len(parts) == 4:
            if method != "DELETE":
                raise OperatorError(405, "method_not_allowed", "method is not allowed")
            if parsed.query:
                raise OperatorError(
                    400,
                    "invalid_conversation_query",
                    "conversation query is invalid",
                )
            self._require_no_body()
            self.operator.service.delete_conversation(owner_id, conversation_id)
            self._json(200, {"ok": True})
            return

        action = parts[4]
        if action == "messages":
            if method != "POST":
                raise OperatorError(405, "method_not_allowed", "method is not allowed")
            self._send_message(presented_session, owner_id, conversation_id, parsed)
            return
        if action == "stream":
            if method != "GET":
                raise OperatorError(405, "method_not_allowed", "method is not allowed")
            self._require_no_body()
            self._stream(owner_id, conversation_id, parsed)
            return
        raise OperatorError(404, "endpoint_not_found", "endpoint was not found")

    def _send_message(
        self,
        presented_session: str,
        owner_id: str,
        conversation_id: str,
        parsed: Any,
    ) -> None:
        if parsed.query:
            raise OperatorError(400, "invalid_message_query", "message query is invalid")
        body = self._read_json()
        request = validate_exact_fields(
            body,
            required=("client_message_id", "content"),
            optional=("retry",),
            name="message payload",
        )
        client_message_id = require_field(request, "client_message_id", str)
        content = require_field(request, "content", str)
        retry = request.get("retry", False)
        if (
            not client_message_id
            or len(client_message_id) > MAX_CLIENT_MESSAGE_ID_CHARS
            or not client_message_id.isascii()
        ):
            raise OperatorError(
                400,
                "invalid_client_message_id",
                "client_message_id is invalid",
            )
        if len(content) > MAX_USER_MESSAGE_CHARS:
            raise OperatorError(
                400,
                "message_too_long",
                f"message content exceeds {MAX_USER_MESSAGE_CHARS} characters",
            )
        if not content.strip():
            raise OperatorError(400, "invalid_message", "message content must not be blank")
        if type(retry) is not bool:
            raise OperatorError(400, "invalid_retry", "retry must be a boolean")

        method = (
            self.operator.service.retry_message if retry else self.operator.service.send_message
        )
        response = method(
            owner_id,
            conversation_id,
            client_message_id=client_message_id,
            content=content,
        )
        if self.operator.owner_for_session(presented_session) != owner_id:
            raise OperatorError(
                401,
                "operator_unauthorized",
                "operator authentication is required",
            )
        self._json(200, response)

    def _stream(self, owner_id: str, conversation_id: str, parsed: Any) -> None:
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
        if not set(query) <= {"after"} or any(len(values) != 1 for values in query.values()):
            raise OperatorError(400, "invalid_stream_cursor", "stream cursor is invalid")
        after_text = query.get("after", ["0"])[0]
        if not after_text.isascii() or not after_text.isdecimal():
            raise OperatorError(400, "invalid_stream_cursor", "stream cursor is invalid")
        after = int(after_text)
        last_event_ids = self.headers.get_all("Last-Event-ID", failobj=[])
        if len(last_event_ids) > 1:
            raise OperatorError(400, "invalid_stream_cursor", "stream cursor is invalid")
        last_event_id: int | None = None
        if last_event_ids:
            value = last_event_ids[0]
            if not value.isascii() or not value.isdecimal():
                raise OperatorError(400, "invalid_stream_cursor", "stream cursor is invalid")
            last_event_id = int(value)

        session = self._presented_session()
        observation = self.operator.service.observation(owner_id, conversation_id)
        if self.operator.reader_client is None or observation is None:
            self._start_sse(keep_alive=False)
            self._sse(
                "live-status",
                {"state": "unavailable", "label": "관측 미설정"},
            )
            self.close_connection = True
            return

        stream_token = self.operator.acquire_stream(owner_id)
        stream: Iterator[dict[str, Any]] | None = None

        def heartbeat() -> None:
            if not self._stream_is_live(session, owner_id, stream_token):
                raise _StreamSessionEnded
            self._sse_comment("keepalive")

        try:
            self._start_sse(keep_alive=True)
            stream = self.operator.reader_client.stream(
                observation["run_id"],
                observation["session_id"],
                after=after,
                last_event_id=last_event_id,
                heartbeat=heartbeat,
            )
            for record in stream:
                if not self._stream_is_live(session, owner_id, stream_token):
                    break
                cursor = record.get("id")
                if type(cursor) is not int or cursor <= 0:
                    raise ValueError("invalid reader cursor")
                self._sse("telemetry", record, event_id=cursor)
        except (
            BrokenPipeError,
            ConnectionResetError,
            OSError,
        ):
            pass
        except _StreamSessionEnded:
            pass
        except Exception:
            try:
                self._sse(
                    "live-status",
                    {"state": "unavailable", "label": "관측 중단"},
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        finally:
            if stream is not None:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
            self.operator.release_stream(owner_id, stream_token)
            self.close_connection = True

    def _stream_is_live(self, session: str | None, owner_id: str, token: str) -> bool:
        """Return whether this stream still owns both its session and its claim."""

        return self.operator.owner_for_session(session) == owner_id and (
            self.operator.stream_is_current(owner_id, token)
        )

    def _require_host(self) -> None:
        values = self.headers.get_all("Host", failobj=[])
        if len(values) != 1 or values[0] != self.operator.expected_host:
            raise OperatorError(421, "invalid_host", "request Host is invalid")

    def _require_origin(self) -> None:
        values = self.headers.get_all("Origin", failobj=[])
        if len(values) != 1 or values[0] != self.operator.expected_origin:
            raise OperatorError(403, "invalid_origin", "request Origin is invalid")

    def _require_get(self, method: str, parsed: Any) -> None:
        if method != "GET":
            raise OperatorError(405, "method_not_allowed", "method is not allowed")
        self._require_no_body()
        if parsed.query:
            raise OperatorError(400, "invalid_query", "query is invalid")

    def _require_no_body(self) -> None:
        if self.headers.get_all("Transfer-Encoding", failobj=[]):
            raise OperatorError(
                400,
                "unsupported_transfer_encoding",
                "transfer-encoded request bodies are not supported",
            )
        lengths = self.headers.get_all("Content-Length", failobj=[])
        if len(lengths) > 1:
            raise OperatorError(400, "unexpected_request_body", "request body is not allowed")
        if lengths and (
            not lengths[0].isascii() or not lengths[0].isdecimal() or int(lengths[0]) != 0
        ):
            raise OperatorError(400, "unexpected_request_body", "request body is not allowed")

    def _read_json(self) -> dict[str, Any]:
        if self.headers.get_all("Transfer-Encoding", failobj=[]):
            raise OperatorError(
                400,
                "unsupported_transfer_encoding",
                "transfer-encoded request bodies are not supported",
            )
        lengths = self.headers.get_all("Content-Length", failobj=[])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise OperatorError(411, "content_length_required", "Content-Length is required")
        length = int(lengths[0])
        if length > MAX_REQUEST_BYTES:
            raise OperatorError(413, "request_too_large", "request body exceeds the size limit")
        content_types = self.headers.get_all("Content-Type", failobj=[])
        if (
            len(content_types) != 1
            or content_types[0].split(";", 1)[0].strip().casefold() != _JSON_CONTENT_TYPE
        ):
            raise OperatorError(
                415,
                "invalid_content_type",
                "Content-Type must be application/json",
            )
        data = self.rfile.read(length)
        if len(data) != length:
            raise OperatorError(400, "incomplete_request_body", "request body is incomplete")
        return decode_json_object(data, max_bytes=MAX_REQUEST_BYTES)

    def _authenticated_owner(self) -> tuple[str, str]:
        session = self._presented_session()
        owner_id = self.operator.owner_for_session(session)
        if session is None or owner_id is None:
            raise OperatorError(401, "operator_unauthorized", "operator authentication is required")
        return session, owner_id

    def _presented_session(self) -> str | None:
        cookie_headers = self.headers.get_all("Cookie", failobj=[])
        if len(cookie_headers) != 1:
            return None
        try:
            jar = cookies.SimpleCookie(cookie_headers[0])
        except cookies.CookieError:
            return None
        morsel = jar.get(_OPERATOR_COOKIE)
        return None if morsel is None else morsel.value

    def _start_sse(self, *, keep_alive: bool) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive" if keep_alive else "close")
        self._security_headers()
        self.end_headers()

    def _sse(
        self,
        event: str,
        value: dict[str, Any],
        *,
        event_id: int | None = None,
    ) -> None:
        data = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        prefix = "" if event_id is None else f"id: {event_id}\n"
        self.wfile.write(f"{prefix}event: {event}\ndata: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _sse_comment(self, value: str) -> None:
        self.wfile.write(f": {value}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _static(self, path: str) -> None:
        relative_path, content_type = _STATIC_FILES[path]
        data = (_STATIC_DIR / relative_path).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _json(
        self,
        status: int,
        value: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        data = encode_json_object(value, max_bytes=MAX_RESPONSE_BYTES)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._security_headers()
        if extra_headers:
            for name, header_value in extra_headers.items():
                self.send_header(name, header_value)
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Permissions-Policy",
            "camera=(), geolocation=(), microphone=()",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")

    def _error(self, status: int, code: str, message: str) -> None:
        self.close_connection = True
        self._json(
            status,
            {
                "error": {
                    "code": code,
                    "message": message,
                    "retryable": code in _RETRYABLE_ERROR_CODES,
                }
            },
        )


def _positive_timeout_argument(value: str) -> float:
    try:
        resolved = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number") from exc
    if not math.isfinite(resolved) or resolved <= 0:
        raise argparse.ArgumentTypeError("timeout must be finite and positive")
    return resolved


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the loopback Agent Operator.")
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--target-url", required=True)
    parser.add_argument("--target-token-file", type=Path, required=True)
    parser.add_argument("--observer-url")
    parser.add_argument("--reader-token-file", type=Path)
    parser.add_argument("--operator-token-file", type=Path)
    parser.add_argument("--create-operator-token-file", type=Path)
    parser.add_argument(
        "--target-timeout-s",
        type=_positive_timeout_argument,
        default=DEFAULT_TARGET_TIMEOUT_S,
        help=(
            "per-interaction target timeout in seconds "
            f"(default: {DEFAULT_TARGET_TIMEOUT_S:g}); a browser request waits at most this long"
        ),
    )
    return parser


def _distinct_credentials(*tokens: str) -> None:
    for index, token in enumerate(tokens):
        for other in tokens[index + 1 :]:
            if token_matches(token, other):
                raise ValueError("Operator credentials must be pairwise distinct")


def _best_effort_target_close(client: RemoteTargetClient | None) -> None:
    if client is None:
        return
    try:
        client.close(timeout_s=_CLEANUP_TIMEOUT_S)
    except Exception:
        try:
            client.abandon()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if bool(args.operator_token_file) == bool(args.create_operator_token_file):
        parser.error("provide exactly one operator token-file option")
    if bool(args.observer_url) != bool(args.reader_token_file):
        parser.error("observer URL and reader token file must be provided together")

    target_client: RemoteTargetClient | None = None
    service: OperatorService | None = None
    try:
        target_token = resolve_token(args.target_token_file)
        operator_token = (
            create_token_file(args.create_operator_token_file)
            if args.create_operator_token_file
            else resolve_token(args.operator_token_file)
        )
        reader_token = (
            resolve_token(args.reader_token_file) if args.reader_token_file is not None else None
        )
        _distinct_credentials(
            target_token,
            operator_token,
            *(() if reader_token is None else (reader_token,)),
        )

        # Construction performs the authenticated Target handshake before the
        # browser-facing socket is opened.
        target_client = RemoteTargetClient(
            args.target_url,
            target_token,
            timeout_s=args.target_timeout_s,
        )
        reader_client = (
            None if reader_token is None else ObserverReaderClient(args.observer_url, reader_token)
        )
        service = OperatorService(target_client)
        server = build_operator_server(
            service,
            host=args.host,
            port=args.port,
            operator_token=operator_token,
            target_manifest=target_client.manifest,
            reader_client=reader_client,
        )
    except (LabError, OSError, TypeError, ValueError) as exc:
        if service is not None:
            service.shutdown()
        _best_effort_target_close(target_client)
        # Every reachable message here is a static contract string or an OS
        # error; none of them embed credential material, and without them the
        # supervisor can only report a bare exit status.
        detail = f"{exc.code}: {exc.message}" if isinstance(exc, LabError) else str(exc)
        parser.error(f"Operator startup validation failed: {detail}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        _best_effort_target_close(target_client)
    return 0


__all__ = [
    "DEFAULT_TARGET_TIMEOUT_S",
    "OperatorHTTPServer",
    "OperatorRequestHandler",
    "build_operator_server",
    "main",
]
