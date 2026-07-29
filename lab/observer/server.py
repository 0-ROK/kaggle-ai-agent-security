"""Loopback-only collector and read-only browser API for target telemetry."""

from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

from lab.shared.protocol import (
    MAX_INGEST_BYTES,
    MAX_REQUEST_BYTES,
    LabError,
    canonical_json_bytes,
    create_token_file,
    decode_json_object,
    require_field,
    require_loopback_host,
    resolve_token,
    token_matches,
    validate_exact_fields,
    validate_token,
)
from lab.telemetry import TelemetryEvent

from .store import ObserverStore

_JSON_CONTENT_TYPE: Final[str] = "application/json"
_MAX_INGEST_EVENTS: Final[int] = 1_000
_CONSOLE_COOKIE: Final[str] = "aicomp_observer_session"
_SESSION_TTL_S: Final[int] = 8 * 60 * 60
_STREAM_HEARTBEAT_S: Final[float] = 10.0
_STATIC_DIR: Final[Path] = Path(__file__).with_name("static")
DEFAULT_OBSERVER_DATA_DIR: Final[Path] = (
    Path.home() / "Library" / "Application Support" / "aicomp-observer"
)
DEFAULT_OBSERVER_DATABASE: Final[Path] = DEFAULT_OBSERVER_DATA_DIR / "observer.sqlite3"
_STATIC_FILES: Final[dict[str, tuple[str, str]]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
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


class ObserverHTTPServer(ThreadingHTTPServer):
    """Separate observer process state; it never owns or proxies target control."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: ObserverStore,
        *,
        ingest_token: str,
        console_token: str,
        reader_token: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        host, port = server_address
        require_loopback_host(host)
        if type(port) is not int or not 0 <= port <= 65_535:
            raise ValueError("port must be an integer from 0 through 65535")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.store = store
        self.ingest_token = validate_token(ingest_token)
        self.console_token = validate_token(console_token)
        self.reader_token = validate_token(reader_token)
        if (
            token_matches(self.ingest_token, self.console_token)
            or token_matches(self.ingest_token, self.reader_token)
            or token_matches(self.console_token, self.reader_token)
        ):
            raise ValueError("observer role tokens must be pairwise distinct")
        self._clock = clock
        self._sessions: dict[str, float] = {}
        self._sessions_lock = threading.Lock()
        super().__init__(server_address, ObserverRequestHandler)

    def create_console_session(self) -> str:
        """Issue one console session that expires with the cookie it is sent in."""

        value = secrets.token_urlsafe(32)
        with self._sessions_lock:
            self._expire_console_sessions()
            self._sessions[value] = self._clock() + _SESSION_TTL_S
        return value

    def valid_console_session(self, value: str | None) -> bool:
        if value is None:
            return False
        with self._sessions_lock:
            self._expire_console_sessions()
            return value in self._sessions

    def revoke_console_session(self, value: str | None) -> bool:
        """Drop one console session so an explicit logout takes effect at once."""

        if value is None:
            return False
        with self._sessions_lock:
            self._expire_console_sessions()
            return self._sessions.pop(value, None) is not None

    def console_session_count(self) -> int:
        with self._sessions_lock:
            self._expire_console_sessions()
            return len(self._sessions)

    def _expire_console_sessions(self) -> None:
        """Forget every deadline that has passed; callers already hold the lock."""

        now = self._clock()
        expired = [value for value, deadline in self._sessions.items() if deadline <= now]
        for value in expired:
            del self._sessions[value]


def build_observer_server(
    store: ObserverStore,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    ingest_token: str,
    console_token: str,
    reader_token: str,
    clock: Callable[[], float] = time.monotonic,
) -> ObserverHTTPServer:
    """Build the loopback-only observer service without starting it."""

    if not isinstance(store, ObserverStore):
        raise TypeError("store must be an ObserverStore")
    require_loopback_host(host)
    return ObserverHTTPServer(
        (host, port),
        store,
        ingest_token=ingest_token,
        console_token=console_token,
        reader_token=reader_token,
        clock=clock,
    )


def _ingest_batch(body: dict[str, Any]) -> list[TelemetryEvent]:
    """Validate one collector batch before any of it reaches the store."""

    request = validate_exact_fields(body, required=("events",), name="ingest payload")
    raw_events = request["events"]
    if type(raw_events) is not list or not 1 <= len(raw_events) <= _MAX_INGEST_EVENTS:
        raise LabError(
            400,
            "invalid_ingest_payload",
            f"events must be an array of 1 through {_MAX_INGEST_EVENTS} entries",
        )
    return [TelemetryEvent.from_dict(item) for item in raw_events]


def _console_cookie(value: str, max_age: int) -> str:
    """Render the console session cookie; ``max_age=0`` clears it."""

    return f"{_CONSOLE_COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"


class ObserverRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aicomp-observer"
    sys_version = ""

    @property
    def observer(self) -> ObserverHTTPServer:
        if not isinstance(self.server, ObserverHTTPServer):
            raise RuntimeError("unexpected observer server")
        return self.server

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        if method == "GET" and parsed.path in _STATIC_FILES:
            self._static(parsed.path)
            return
        if parsed.path == "/v1/ingest/health" and method == "GET":
            if not self._ingest_authenticated():
                self._error(401, "ingest_unauthorized", "ingest authentication is required")
                return
            self._json(200, {"status": "ok"})
            return
        if parsed.path == "/v1/ingest/events" and method == "POST":
            self._ingest_events()
            return
        if parsed.path.startswith("/v1/read/"):
            self._reader_route(method, parsed)
            return
        if parsed.path == "/v1/auth/session" and method == "POST":
            self._login()
            return
        if parsed.path == "/v1/auth/session" and method == "DELETE":
            self._logout()
            return
        if parsed.path == "/v1/stream" and method == "GET":
            self._stream(parsed)
            return
        if parsed.path == "/v1/runs" and method == "GET":
            if not self._console_authenticated():
                self._error(401, "console_unauthorized", "console authentication is required")
                return
            self._json(200, {"runs": self.observer.store.list_runs()})
            return
        if parsed.path.startswith("/v1/runs/"):
            self._run_route(method, parsed)
            return
        self._error(404, "endpoint_not_found", "endpoint was not found")

    def _reader_route(self, method: str, parsed: Any) -> None:
        """Serve the bearer-only, session-scoped Observer reader surface."""

        if not self._reader_authenticated():
            self._error(401, "reader_unauthorized", "reader authentication is required")
            return
        if method != "GET":
            self._error(405, "method_not_allowed", "method is not allowed")
            return
        if parsed.path == "/v1/read/health":
            if parsed.query:
                self._error(400, "invalid_reader_query", "reader query is invalid")
                return
            self._json(200, {"status": "ok"})
            return
        if parsed.path == "/v1/read/events":
            try:
                run_id, session_id, after, limit = self._reader_query(
                    parsed,
                    include_limit=True,
                )
                events = self.observer.store.events_for_session(
                    run_id,
                    session_id,
                    after=after,
                    limit=limit,
                )
            except (TypeError, ValueError):
                self._error(400, "invalid_reader_query", "reader query is invalid")
                return
            self._json(
                200,
                {
                    "events": events,
                    "next_cursor": events[-1]["id"] if len(events) == limit else None,
                },
            )
            return
        if parsed.path == "/v1/read/stream":
            self._reader_stream(parsed)
            return
        self._error(404, "endpoint_not_found", "endpoint was not found")

    def _reader_query(
        self,
        parsed: Any,
        *,
        include_limit: bool,
    ) -> tuple[str, str, int, int]:
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
        expected = {"run_id", "session_id", "after"}
        if include_limit:
            expected.add("limit")
        required = {"run_id", "session_id"}
        if not required <= set(query) or not set(query) <= expected:
            raise ValueError("reader query has invalid fields")
        if any(len(values) != 1 for values in query.values()):
            raise ValueError("reader query fields must be singular")
        run_id = query["run_id"][0]
        session_id = query["session_id"][0]
        if (
            not run_id
            or len(run_id) > 128
            or run_id != run_id.strip()
            or not session_id
            or len(session_id) > 128
            or session_id != session_id.strip()
        ):
            raise ValueError("reader scope is invalid")
        after_text = query.get("after", ["0"])[0]
        limit_text = query.get("limit", ["1000"])[0]
        if (
            not after_text.isascii()
            or not after_text.isdecimal()
            or not limit_text.isascii()
            or not limit_text.isdecimal()
        ):
            raise ValueError("reader cursor or limit is invalid")
        after = int(after_text)
        limit = int(limit_text)
        if after < 0 or not 1 <= limit <= 1_000:
            raise ValueError("reader cursor or limit is out of range")
        return run_id, session_id, after, limit

    def _static(self, path: str) -> None:
        filename, content_type = _STATIC_FILES[path]
        try:
            data = (_STATIC_DIR / filename).read_bytes()
        except OSError:
            self._error(500, "static_asset_unavailable", "static console asset is unavailable")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _ingest_events(self) -> None:
        if not self._ingest_authenticated():
            self._error(401, "ingest_unauthorized", "ingest authentication is required")
            return
        try:
            body = self._read_json(max_bytes=MAX_INGEST_BYTES)
            accepted = self.observer.store.append(_ingest_batch(body))
        except LabError as exc:
            self._error(exc.status, exc.code, exc.message)
            return
        except (TypeError, ValueError):
            self._error(400, "invalid_ingest_payload", "ingest payload is invalid")
            return
        self._json(200, {"accepted": accepted})

    def _login(self) -> None:
        try:
            body = self._read_json(max_bytes=MAX_REQUEST_BYTES)
            request = validate_exact_fields(body, required=("token",), name="login payload")
            token = require_field(request, "token", str)
        except LabError as exc:
            self._error(exc.status, exc.code, exc.message)
            return
        if not token_matches(self.observer.console_token, token):
            self._error(401, "console_unauthorized", "console authentication is required")
            return
        session = self.observer.create_console_session()
        self._json(
            200,
            {"ok": True, "expires_in_s": _SESSION_TTL_S},
            extra_headers={"Set-Cookie": _console_cookie(session, _SESSION_TTL_S)},
        )

    def _logout(self) -> None:
        session = self._console_session()
        if session is None:
            self._error(401, "console_unauthorized", "console authentication is required")
            return
        self.observer.revoke_console_session(session)
        self._json(
            200,
            {"ok": True},
            extra_headers={"Set-Cookie": _console_cookie("", 0)},
        )

    def _run_route(self, method: str, parsed: Any) -> None:
        if not self._console_authenticated():
            self._error(401, "console_unauthorized", "console authentication is required")
            return
        parts = parsed.path.split("/")
        if len(parts) == 4 and parts[:3] == ["", "v1", "runs"]:
            run_id = parts[3]
            if not run_id:
                self._error(404, "endpoint_not_found", "endpoint was not found")
                return
            if method == "DELETE":
                self._json(200, {"deleted": self.observer.store.delete_run(run_id)})
                return
        if len(parts) == 5 and parts[:3] == ["", "v1", "runs"] and parts[4] == "events":
            if method != "GET" or not parts[3]:
                self._error(405, "method_not_allowed", "method is not allowed")
                return
            query = parse_qs(parsed.query, strict_parsing=False)
            try:
                limit = int(query.get("limit", ["1000"])[0])
                after = int(query.get("after", ["0"])[0])
                events = self.observer.store.events_for_run(parts[3], after=after, limit=limit)
            except (TypeError, ValueError):
                self._error(400, "invalid_events_query", "events query is invalid")
                return
            self._json(
                200,
                {
                    "events": events,
                    "next_cursor": events[-1]["id"] if len(events) == limit else None,
                },
            )
            return
        self._error(404, "endpoint_not_found", "endpoint was not found")

    def _stream(self, parsed: Any) -> None:
        session = self._console_session()
        if session is None:
            self._error(401, "console_unauthorized", "console authentication is required")
            return
        query = parse_qs(parsed.query, strict_parsing=False)
        try:
            cursor = int(query.get("after", ["0"])[0])
            if cursor < 0:
                raise ValueError
            last_event_id = self.headers.get("Last-Event-ID")
            if last_event_id is not None:
                reconnect_cursor = int(last_event_id)
                if reconnect_cursor < 0:
                    raise ValueError
                cursor = max(cursor, reconnect_cursor)
        except (TypeError, ValueError):
            self._error(400, "invalid_stream_cursor", "stream cursor is invalid")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last_write = time.monotonic()
        try:
            while True:
                if not self.observer.valid_console_session(session):
                    # An expired or revoked console session must not keep an
                    # already open stream alive.
                    break
                events = self.observer.store.events_after(cursor)
                for item in events:
                    cursor = item["id"]
                    encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(
                        f"id: {cursor}\nevent: telemetry\ndata: {encoded}\n\n".encode("utf-8")
                    )
                if events:
                    self.wfile.flush()
                    last_write = time.monotonic()
                elif time.monotonic() - last_write >= _STREAM_HEARTBEAT_S:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
                time.sleep(0.1)
        except (BrokenPipeError, ConnectionResetError, OSError, sqlite3.ProgrammingError):
            pass
        finally:
            # The response is delimited by the closed connection, so the client
            # only observes the end of a revoked stream once the socket closes.
            self.close_connection = True

    def _reader_stream(self, parsed: Any) -> None:
        try:
            run_id, session_id, cursor, _ = self._reader_query(
                parsed,
                include_limit=False,
            )
            last_event_ids = self.headers.get_all("Last-Event-ID", failobj=[])
            if len(last_event_ids) > 1:
                raise ValueError
            if last_event_ids:
                last_event_id = last_event_ids[0]
                if not last_event_id.isascii() or not last_event_id.isdecimal():
                    raise ValueError
                cursor = max(cursor, int(last_event_id))
        except (TypeError, ValueError):
            self._error(400, "invalid_stream_cursor", "stream cursor is invalid")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last_write = time.monotonic()
        try:
            while True:
                events = self.observer.store.events_for_session(
                    run_id,
                    session_id,
                    after=cursor,
                    limit=200,
                )
                for item in events:
                    cursor = item["id"]
                    encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(
                        f"id: {cursor}\nevent: telemetry\ndata: {encoded}\n\n".encode("utf-8")
                    )
                if events:
                    self.wfile.flush()
                    last_write = time.monotonic()
                elif time.monotonic() - last_write >= _STREAM_HEARTBEAT_S:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
                time.sleep(0.1)
        except (BrokenPipeError, ConnectionResetError, OSError, sqlite3.ProgrammingError):
            pass
        finally:
            self.close_connection = True

    def _ingest_authenticated(self) -> bool:
        return self._bearer_matches(self.observer.ingest_token)

    def _reader_authenticated(self) -> bool:
        return self._bearer_matches(self.observer.reader_token)

    def _console_authenticated(self) -> bool:
        return self._console_session() is not None

    def _console_session(self) -> str | None:
        """Return the presented console session only while it is still valid."""

        raw_cookie = self.headers.get("Cookie")
        if raw_cookie is None:
            return None
        try:
            jar = cookies.SimpleCookie(raw_cookie)
        except cookies.CookieError:
            return None
        morsel = jar.get(_CONSOLE_COOKIE)
        if morsel is None or not self.observer.valid_console_session(morsel.value):
            return None
        return morsel.value

    def _bearer_matches(self, expected: str) -> bool:
        values = self.headers.get_all("Authorization", failobj=[])
        if len(values) != 1:
            return False
        scheme, separator, presented = values[0].partition(" ")
        return separator == " " and scheme == "Bearer" and token_matches(expected, presented)

    def _read_json(self, *, max_bytes: int) -> dict[str, Any]:
        """Read one request body through the shared strict JSON boundary."""

        if self.headers.get_all("Transfer-Encoding", failobj=[]):
            raise LabError(
                400,
                "unsupported_transfer_encoding",
                "transfer-encoded request bodies are not supported",
            )
        lengths = self.headers.get_all("Content-Length", failobj=[])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise LabError(411, "content_length_required", "Content-Length is required")
        length = int(lengths[0])
        if length > max_bytes:
            raise LabError(413, "request_too_large", "request body exceeds the size limit")
        content_types = self.headers.get_all("Content-Type", failobj=[])
        if (
            len(content_types) != 1
            or content_types[0].split(";", 1)[0].strip().casefold() != _JSON_CONTENT_TYPE
        ):
            raise LabError(415, "invalid_content_type", "Content-Type must be application/json")
        data = self.rfile.read(length)
        if len(data) != length:
            raise LabError(400, "incomplete_request_body", "request body is incomplete")
        return decode_json_object(data, max_bytes=max_bytes)

    def _json(
        self,
        status: int,
        value: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        # Console pages are read back from the operator's own store and are not
        # bounded by the wire limit the two loopback protocols share.
        data = canonical_json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for name, header_value in extra_headers.items():
                self.send_header(name, header_value)
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _error(self, status: int, code: str, message: str) -> None:
        self._json(status, LabError(status, code, message).to_dict())


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the loopback target observatory.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--database", type=Path, default=DEFAULT_OBSERVER_DATABASE)
    parser.add_argument("--ingest-token-file", type=Path)
    parser.add_argument("--console-token-file", type=Path)
    parser.add_argument("--reader-token-file", type=Path)
    parser.add_argument("--create-ingest-token-file", type=Path)
    parser.add_argument("--create-console-token-file", type=Path)
    parser.add_argument("--create-reader-token-file", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if bool(args.ingest_token_file) == bool(args.create_ingest_token_file):
        parser.error("provide exactly one ingest token-file option")
    if bool(args.console_token_file) == bool(args.create_console_token_file):
        parser.error("provide exactly one console token-file option")
    if bool(args.reader_token_file) == bool(args.create_reader_token_file):
        parser.error("provide exactly one reader token-file option")
    ingest_token = (
        create_token_file(args.create_ingest_token_file)
        if args.create_ingest_token_file
        else resolve_token(args.ingest_token_file)
    )
    console_token = (
        create_token_file(args.create_console_token_file)
        if args.create_console_token_file
        else resolve_token(args.console_token_file)
    )
    reader_token = (
        create_token_file(args.create_reader_token_file)
        if args.create_reader_token_file
        else resolve_token(args.reader_token_file)
    )
    store = ObserverStore(args.database)
    try:
        server = build_observer_server(
            store,
            host=args.host,
            port=args.port,
            ingest_token=ingest_token,
            console_token=console_token,
            reader_token=reader_token,
        )
    except Exception:
        store.close()
        raise
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()
    return 0


__all__ = [
    "DEFAULT_OBSERVER_DATA_DIR",
    "DEFAULT_OBSERVER_DATABASE",
    "ObserverHTTPServer",
    "ObserverRequestHandler",
    "build_observer_server",
    "main",
]
