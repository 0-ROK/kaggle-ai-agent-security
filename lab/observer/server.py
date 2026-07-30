"""Loopback-only collector and read-only browser API for target telemetry."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

from lab.shared.archive_snapshot import (
    decode_archive_snapshot_envelope,
    encode_archive_snapshot_envelope,
)
from lab.shared.http import (
    DEFAULT_CLIENT_IO_TIMEOUT_S,
    MethodNotAllowed,
    TtlSessionStore,
    allow_header,
    bearer_matches,
    classify_error,
    presented_cookie,
    read_json_body,
    require_no_body,
    security_headers,
    session_cookie,
    unhandled_status_error,
    validate_client_io_timeout,
    validate_request_headers,
)
from lab.shared.protocol import (
    MAX_INGEST_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    LabError,
    canonical_json_bytes,
    create_token_file,
    require_field,
    require_loopback_host,
    resolve_token,
    token_matches,
    validate_exact_fields,
    validate_token,
)
from lab.telemetry import TelemetryEvent

from .store import (
    ArchiveRecordTooLarge,
    ContinuationSourceIneligible,
    ContinuationSourceNotFound,
    ObserverStore,
)

_MAX_INGEST_EVENTS: Final[int] = 1_000
_CONSOLE_COOKIE: Final[str] = "aicomp_observer_session"
_SESSION_TTL_S: Final[int] = 8 * 60 * 60
_STREAM_HEARTBEAT_S: Final[float] = 10.0
# Bounds how long an idle stream sleeps before it re-checks its heartbeat
# deadline and whether its console session is still valid.
_STREAM_IDLE_WAIT_S: Final[float] = 1.0
_ARCHIVE_CATALOG_LIMIT: Final[int] = 50
_ARCHIVE_EVENT_LIMIT: Final[int] = 200
_ARCHIVE_PAGE_BYTE_BUDGET: Final[int] = MAX_RESPONSE_BYTES - 64 * 1024
_ARCHIVE_SNAPSHOT_KEY_DOMAIN: Final[bytes] = b"aicomp-observer/archive-snapshot/key/v1"
_ARCHIVE_SNAPSHOT_MAC_DOMAIN: Final[bytes] = b"aicomp-observer/archive-snapshot/claims/v1\x00"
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
    "/web/static/archive-model.js": (
        "../../web/static/archive-model.js",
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
        archive_reader_token: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        client_io_timeout_s: float = DEFAULT_CLIENT_IO_TIMEOUT_S,
    ) -> None:
        host, port = server_address
        require_loopback_host(host)
        if type(port) is not int or not 0 <= port <= 65_535:
            raise ValueError("port must be an integer from 0 through 65535")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.client_io_timeout_s = validate_client_io_timeout(client_io_timeout_s)
        self.store = store
        self.ingest_token = validate_token(ingest_token)
        self.console_token = validate_token(console_token)
        self.reader_token = validate_token(reader_token)
        self.archive_reader_token = (
            None if archive_reader_token is None else validate_token(archive_reader_token)
        )
        role_tokens = [
            self.ingest_token,
            self.console_token,
            self.reader_token,
            *([] if self.archive_reader_token is None else [self.archive_reader_token]),
        ]
        if any(
            token_matches(token, other)
            for index, token in enumerate(role_tokens)
            for other in role_tokens[index + 1 :]
        ):
            raise ValueError("observer role tokens must be pairwise distinct")
        self._sessions: TtlSessionStore[None] = TtlSessionStore(
            ttl_s=_SESSION_TTL_S,
            value_factory=lambda: secrets.token_urlsafe(32),
            clock=clock,
        )
        super().__init__(server_address, ObserverRequestHandler)

    def create_console_session(self) -> str:
        """Issue one console session that expires with the cookie it is sent in."""

        return self._sessions.create(None)

    def valid_console_session(self, value: str | None) -> bool:
        return self._sessions.contains(value)

    def revoke_console_session(self, value: str | None) -> bool:
        """Drop one console session so an explicit logout takes effect at once."""

        return self._sessions.discard(value)

    def console_session_count(self) -> int:
        return self._sessions.count()

    def issue_archive_snapshot(
        self,
        run_id: str,
        session_id: str | None,
        snapshot_max_id: int,
    ) -> str:
        token = self.archive_reader_token
        if token is None:
            raise RuntimeError("archive reader is disabled")
        return _encode_archive_snapshot(
            token,
            run_id=run_id,
            session_id=session_id,
            snapshot_max_id=snapshot_max_id,
        )

    def archive_snapshot_max_id(
        self,
        snapshot: str,
        *,
        run_id: str,
        session_id: str,
    ) -> int:
        token = self.archive_reader_token
        if token is None:
            raise RuntimeError("archive reader is disabled")
        return _decode_archive_snapshot(
            token,
            snapshot,
            run_id=run_id,
            session_id=session_id,
        )


def build_observer_server(
    store: ObserverStore,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    ingest_token: str,
    console_token: str,
    reader_token: str,
    archive_reader_token: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    client_io_timeout_s: float = DEFAULT_CLIENT_IO_TIMEOUT_S,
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
        archive_reader_token=archive_reader_token,
        clock=clock,
        client_io_timeout_s=client_io_timeout_s,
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

    return session_cookie(_CONSOLE_COOKIE, value, max_age)


class ObserverRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aicomp-observer"
    sys_version = ""

    @property
    def observer(self) -> ObserverHTTPServer:
        if not isinstance(self.server, ObserverHTTPServer):
            raise RuntimeError("unexpected observer server")
        return self.server

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(self.observer.client_io_timeout_s)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        """Answer the stdlib's own failures inside the console's boundary.

        A request with no matching ``do_<METHOD>`` never reaches ``_dispatch``,
        so without this it would be served an HTML page carrying none of the
        console's hardening headers and none of its JSON error contract.
        """

        del message, explain
        error = unhandled_status_error(code)
        headers = getattr(self, "headers", None)
        if headers is not None:
            try:
                validate_request_headers(headers)
            except LabError as header_error:
                error = header_error
        try:
            self._error(error.status, error.code, error.message)
        except OSError:
            self.close_connection = True

    def _dispatch(self, method: str) -> None:
        try:
            validate_request_headers(self.headers)
            if method in {"GET", "HEAD", "DELETE"}:
                require_no_body(self.headers)
            self._route(method)
        except Exception as exc:
            envelope = classify_error(
                exc,
                internal_code="observer_internal_error",
                internal_message="observer request failed",
            )
            if envelope is None:
                self.close_connection = True
                return
            self._error(*envelope, extra_headers=allow_header(exc))

    def _route(self, method: str) -> None:
        parsed = urlsplit(self.path)
        if parsed.path in _STATIC_FILES:
            self._require_method(method, {"GET", "HEAD"})
            self._static(parsed.path)
            return
        if parsed.path == "/v1/ingest/health":
            self._require_method(method, {"GET", "HEAD"})
            if not self._ingest_authenticated():
                self._error(401, "ingest_unauthorized", "ingest authentication is required")
                return
            self._json(200, {"status": "ok"})
            return
        if parsed.path == "/v1/ingest/events":
            self._require_method(method, {"POST"})
            self._ingest_events()
            return
        if parsed.path.startswith("/v1/read/archive/"):
            self._archive_reader_route(method, parsed)
            return
        if parsed.path.startswith("/v1/read/"):
            self._reader_route(method, parsed)
            return
        if parsed.path == "/v1/auth/session":
            self._require_method(method, {"POST", "DELETE"})
            if method == "POST":
                self._login()
            else:
                self._logout()
            return
        if parsed.path == "/v1/stream":
            self._require_method(method, {"GET", "HEAD"})
            self._stream(parsed)
            return
        if parsed.path == "/v1/runs":
            self._require_method(method, {"GET", "HEAD"})
            if not self._console_authenticated():
                self._error(401, "console_unauthorized", "console authentication is required")
                return
            self._json(200, {"runs": self.observer.store.list_runs()})
            return
        if parsed.path.startswith("/v1/runs/"):
            parts = parsed.path.split("/")
            if len(parts) == 4 and parts[:3] == ["", "v1", "runs"] and parts[3]:
                self._require_method(method, {"DELETE"})
            elif (
                len(parts) == 5
                and parts[:3] == ["", "v1", "runs"]
                and parts[3]
                and parts[4] == "events"
            ):
                self._require_method(method, {"GET", "HEAD"})
            else:
                self._error(404, "endpoint_not_found", "endpoint was not found")
                return
            self._run_route(method, parsed)
            return
        self._error(404, "endpoint_not_found", "endpoint was not found")

    def _require_method(self, method: str, allowed: set[str]) -> None:
        if method not in allowed:
            raise MethodNotAllowed(allowed)

    def _reader_route(self, method: str, parsed: Any) -> None:
        """Serve the bearer-only, session-scoped Observer reader surface."""

        known = {
            "/v1/read/health",
            "/v1/read/events",
            "/v1/read/stream",
        }
        if parsed.path not in known:
            self._error(404, "endpoint_not_found", "endpoint was not found")
            return
        self._require_method(method, {"GET", "HEAD"})
        if not self._reader_authenticated():
            self._error(401, "reader_unauthorized", "reader authentication is required")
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
            except (TypeError, ValueError):
                self._error(400, "invalid_reader_query", "reader query is invalid")
                return
            events = self.observer.store.events_for_session(
                run_id,
                session_id,
                after=after,
                limit=limit,
            )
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
        raise RuntimeError("unreachable reader route")

    def _archive_reader_route(self, method: str, parsed: Any) -> None:
        """Serve bounded archive catalogs through their own least-privilege role."""

        known = {
            "/v1/read/archive/health",
            "/v1/read/archive/runs",
            "/v1/read/archive/sessions",
            "/v1/read/archive/events",
            "/v1/read/archive/continuation",
        }
        if parsed.path not in known or self.observer.archive_reader_token is None:
            self._error(404, "endpoint_not_found", "endpoint was not found")
            return
        self._require_method(method, {"GET", "HEAD"})
        if not self._archive_reader_authenticated():
            self._error(
                401,
                "archive_reader_unauthorized",
                "archive reader authentication is required",
            )
            return
        if parsed.path == "/v1/read/archive/health":
            if parsed.query:
                self._error(400, "invalid_archive_query", "archive query is invalid")
                return
            self._json(200, {"status": "ok"})
            return
        if parsed.path == "/v1/read/archive/runs":
            self._archive_runs(parsed)
            return
        if parsed.path == "/v1/read/archive/sessions":
            self._archive_sessions(parsed)
            return
        if parsed.path == "/v1/read/archive/continuation":
            self._archive_continuation(parsed)
            return
        self._archive_events(parsed)

    def _archive_continuation(self, parsed: Any) -> None:
        try:
            query = _exact_query(
                parsed.query,
                required={"run_id", "session_id"},
                optional={"snapshot"},
            )
            run_id = _archive_identifier(query["run_id"], name="run_id")
            session_id = _archive_identifier(query["session_id"], name="session_id")
            snapshot = query.get("snapshot")
            snapshot_max_id = (
                None
                if snapshot is None
                else self.observer.archive_snapshot_max_id(
                    snapshot,
                    run_id=run_id,
                    session_id=session_id,
                )
            )
        except (TypeError, ValueError):
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        if (
            snapshot_max_id is not None
            and snapshot_max_id > self.observer.store.archive_snapshot_max_id()
        ):
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        if self.command == "HEAD":
            self._json(200, {})
            return

        if snapshot_max_id is None:
            snapshot_max_id = self.observer.store.archive_snapshot_max_id()
        try:
            transcript = self.observer.store.continuation_transcript(
                run_id,
                session_id,
                snapshot_max_id=snapshot_max_id,
            )
        except ContinuationSourceNotFound:
            self._error(
                404,
                "continuation_source_not_found",
                "continuation source was not found",
            )
            return
        except ContinuationSourceIneligible:
            self._error(
                409,
                "continuation_source_ineligible",
                "continuation source is incomplete or unavailable",
            )
            return
        self._json(200, transcript)

    def _archive_runs(self, parsed: Any) -> None:
        try:
            query = _exact_query(parsed.query, optional={"cursor", "limit"})
            limit = _query_int(
                query,
                "limit",
                default=_ARCHIVE_CATALOG_LIMIT,
                minimum=1,
                maximum=100,
            )
            cursor = query.get("cursor")
            if cursor is None:
                snapshot_max_id = None
                before_last_id = None
                before_run_id = None
            else:
                decoded = _decode_archive_cursor(
                    cursor,
                    fields={"snapshot_max_id", "last_event_id", "run_id"},
                )
                snapshot_max_id = _nonnegative_int(
                    decoded["snapshot_max_id"],
                    name="snapshot_max_id",
                )
                before_last_id = _positive_int(
                    decoded["last_event_id"],
                    name="last_event_id",
                )
                before_run_id = _archive_identifier(decoded["run_id"], name="run_id")
        except (TypeError, ValueError):
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        if self.command == "HEAD":
            self._json(200, {"runs": [], "next_cursor": None})
            return
        if snapshot_max_id is None:
            snapshot_max_id = self.observer.store.archive_snapshot_max_id()
        rows = self.observer.store.archive_run_page(
            snapshot_max_id=snapshot_max_id,
            before_last_id=before_last_id,
            before_run_id=before_run_id,
            limit=limit,
        )
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit and page:
            last = page[-1]
            next_cursor = _encode_archive_cursor(
                {
                    "snapshot_max_id": snapshot_max_id,
                    "last_event_id": last["last_event_id"],
                    "run_id": last["run_id"],
                }
            )
        self._json(200, {"runs": page, "next_cursor": next_cursor})

    def _archive_sessions(self, parsed: Any) -> None:
        try:
            query = _exact_query(
                parsed.query,
                required={"run_id"},
                optional={"cursor", "limit"},
            )
            run_id = _archive_identifier(query["run_id"], name="run_id")
            limit = _query_int(
                query,
                "limit",
                default=_ARCHIVE_CATALOG_LIMIT,
                minimum=1,
                maximum=100,
            )
            cursor = query.get("cursor")
            if cursor is None:
                snapshot_max_id = None
                before_last_sequence = None
                before_session_id = None
            else:
                decoded = _decode_archive_cursor(
                    cursor,
                    fields={
                        "snapshot_max_id",
                        "last_sequence",
                        "session_id",
                        "run_id",
                    },
                )
                if decoded["run_id"] != run_id:
                    raise ValueError("archive cursor belongs to another run")
                snapshot_max_id = _nonnegative_int(
                    decoded["snapshot_max_id"],
                    name="snapshot_max_id",
                )
                before_last_sequence = _positive_int(
                    decoded["last_sequence"],
                    name="last_sequence",
                )
                before_session_id = _archive_identifier(
                    decoded["session_id"],
                    name="session_id",
                )
        except (TypeError, ValueError):
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        if self.command == "HEAD":
            self._json(200, {"sessions": [], "next_cursor": None})
            return
        if snapshot_max_id is None:
            snapshot_max_id = self.observer.store.archive_snapshot_max_id()
        rows = self.observer.store.archive_session_page(
            run_id,
            snapshot_max_id=snapshot_max_id,
            before_last_sequence=before_last_sequence,
            before_session_id=before_session_id,
            limit=limit,
        )
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit and page:
            last = page[-1]
            next_cursor = _encode_archive_cursor(
                {
                    "snapshot_max_id": snapshot_max_id,
                    "last_sequence": last["last_sequence"],
                    "session_id": last["session_id"],
                    "run_id": run_id,
                }
            )
        self._json(200, {"sessions": page, "next_cursor": next_cursor})

    def _archive_events(self, parsed: Any) -> None:
        try:
            query = _exact_query(
                parsed.query,
                required={"run_id"},
                optional={"session_id", "after", "limit"},
            )
            run_id = _archive_identifier(query["run_id"], name="run_id")
            session_id = query.get("session_id")
            if session_id is not None:
                session_id = _archive_identifier(session_id, name="session_id")
            encoded_cursor = query.get("after")
            if encoded_cursor is None:
                snapshot_max_id = None
                after = 0
            elif encoded_cursor.isascii() and encoded_cursor.isdecimal():
                # Numeric row cursors are the legacy contract.  Keep accepting
                # them, then upgrade the response to the snapshot-bound opaque
                # cursor used by current clients.
                snapshot_max_id = None
                after = _query_int(
                    query,
                    "after",
                    default=0,
                    minimum=0,
                    maximum=2**63 - 1,
                )
            else:
                decoded = _decode_archive_cursor(
                    encoded_cursor,
                    fields={
                        "snapshot_max_id",
                        "last_event_id",
                        "run_id",
                        "session_id",
                    },
                )
                if decoded["run_id"] != run_id or decoded["session_id"] != session_id:
                    raise ValueError("archive cursor belongs to another event scope")
                snapshot_max_id = _nonnegative_int(
                    decoded["snapshot_max_id"],
                    name="snapshot_max_id",
                )
                after = _positive_int(decoded["last_event_id"], name="last_event_id")
                if after > snapshot_max_id:
                    raise ValueError("archive cursor exceeds its snapshot")
            limit = _query_int(
                query,
                "limit",
                default=_ARCHIVE_EVENT_LIMIT,
                minimum=1,
                maximum=1_000,
            )
        except (TypeError, ValueError):
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        if self.command == "HEAD":
            self._json(
                200,
                {
                    "events": [],
                    "next_cursor": None,
                    "snapshot": self.observer.issue_archive_snapshot(run_id, session_id, 0),
                },
            )
            return
        current_max_id = self.observer.store.archive_snapshot_max_id()
        if snapshot_max_id is None:
            snapshot_max_id = current_max_id
            if after > snapshot_max_id:
                self._error(400, "invalid_archive_query", "archive query is invalid")
                return
        elif snapshot_max_id > current_max_id:
            # Archive pagination cursors predate authenticated snapshot tokens
            # and intentionally remain unsigned for wire compatibility. Never
            # turn a caller-forged future high-water into a signed continuation
            # snapshot.
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        try:
            events, next_row_id = self.observer.store.archive_event_page(
                run_id,
                snapshot_max_id=snapshot_max_id,
                session_id=session_id,
                after=after,
                limit=limit,
                byte_budget=_ARCHIVE_PAGE_BYTE_BUDGET,
            )
        except ArchiveRecordTooLarge:
            self._error(
                413,
                "archive_record_too_large",
                "stored archive record exceeds the response limit",
            )
            return
        next_cursor = None
        if next_row_id is not None:
            next_cursor = _encode_archive_cursor(
                {
                    "snapshot_max_id": snapshot_max_id,
                    "last_event_id": next_row_id,
                    "run_id": run_id,
                    "session_id": session_id,
                }
            )
        self._json(
            200,
            {
                "events": events,
                "next_cursor": next_cursor,
                "snapshot": self.observer.issue_archive_snapshot(
                    run_id,
                    session_id,
                    snapshot_max_id,
                ),
            },
        )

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
        except OSError as exc:
            raise LabError(
                500,
                "static_asset_unavailable",
                "static console asset is unavailable",
            ) from exc
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._security_headers()
        self.end_headers()
        # A HEAD response carries the headers its GET would, and no body.
        if self.command != "HEAD":
            self.wfile.write(data)
        self.wfile.flush()

    def _ingest_events(self) -> None:
        if not self._ingest_authenticated():
            self._error(401, "ingest_unauthorized", "ingest authentication is required")
            return
        try:
            body = self._read_json(max_bytes=MAX_INGEST_BYTES)
            batch = _ingest_batch(body)
        except LabError as exc:
            self._error(exc.status, exc.code, exc.message)
            return
        except (TypeError, ValueError):
            self._error(400, "invalid_ingest_payload", "ingest payload is invalid")
            return
        accepted = self.observer.store.append(batch)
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
            self._require_method(method, {"DELETE"})
            if method == "DELETE":
                self._json(200, {"deleted": self.observer.store.delete_run(run_id)})
                return
        if len(parts) == 5 and parts[:3] == ["", "v1", "runs"] and parts[4] == "events":
            if not parts[3]:
                self._error(404, "endpoint_not_found", "endpoint was not found")
                return
            self._require_method(method, {"GET", "HEAD"})
            query = parse_qs(parsed.query, strict_parsing=False)
            try:
                limit = int(query.get("limit", ["1000"])[0])
                after = int(query.get("after", ["0"])[0])
            except (TypeError, ValueError):
                self._error(400, "invalid_events_query", "events query is invalid")
                return
            events = self.observer.store.events_for_run(parts[3], after=after, limit=limit)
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
        if self.command == "HEAD":
            self._start_sse(keep_alive=False)
            self.close_connection = True
            return
        self._start_sse()
        last_write = time.monotonic()
        revision = self.observer.store.revision()
        should_query = True
        try:
            while True:
                if not self.observer.valid_console_session(session):
                    # An expired or revoked console session must not keep an
                    # already open stream alive.
                    break
                events = self.observer.store.events_after(cursor) if should_query else []
                for item in events:
                    cursor = item["id"]
                    encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(
                        f"id: {cursor}\nevent: telemetry\ndata: {encoded}\n\n".encode("utf-8")
                    )
                if events:
                    self.wfile.flush()
                    last_write = time.monotonic()
                    if len(events) == 200:
                        should_query = True
                        continue
                if time.monotonic() - last_write >= _STREAM_HEARTBEAT_S:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
                changed_revision = self.observer.store.wait_for_change(
                    timeout_s=_STREAM_IDLE_WAIT_S,
                    revision=revision,
                )
                should_query = changed_revision != revision
                revision = changed_revision
        except Exception:
            # The 200 and its headers are already on the wire, so there is no
            # status left to send: letting this reach the request boundary
            # would write a JSON error envelope into the event stream.  Ending
            # the stream is the only answer a client can still interpret.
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
        if self.command == "HEAD":
            self._start_sse(keep_alive=False)
            self.close_connection = True
            return
        self._start_sse()
        last_write = time.monotonic()
        revision = self.observer.store.revision()
        should_query = True
        try:
            while True:
                events = (
                    self.observer.store.events_for_session(
                        run_id,
                        session_id,
                        after=cursor,
                        limit=200,
                    )
                    if should_query
                    else []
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
                    if len(events) == 200:
                        should_query = True
                        continue
                if time.monotonic() - last_write >= _STREAM_HEARTBEAT_S:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
                changed_revision = self.observer.store.wait_for_change(
                    timeout_s=_STREAM_IDLE_WAIT_S,
                    revision=revision,
                )
                should_query = changed_revision != revision
                revision = changed_revision
        except Exception:
            # The 200 and its headers are already on the wire, so there is no
            # status left to send: letting this reach the request boundary
            # would write a JSON error envelope into the event stream.  Ending
            # the stream is the only answer a client can still interpret.
            pass
        finally:
            self.close_connection = True

    def _ingest_authenticated(self) -> bool:
        return self._bearer_matches(self.observer.ingest_token)

    def _reader_authenticated(self) -> bool:
        return self._bearer_matches(self.observer.reader_token)

    def _archive_reader_authenticated(self) -> bool:
        token = self.observer.archive_reader_token
        return token is not None and self._bearer_matches(token)

    def _console_authenticated(self) -> bool:
        return self._console_session() is not None

    def _console_session(self) -> str | None:
        """Return the presented console session only while it is still valid."""

        value = presented_cookie(self.headers, _CONSOLE_COOKIE)
        return value if self.observer.valid_console_session(value) else None

    def _bearer_matches(self, expected: str) -> bool:
        return bearer_matches(self.headers, expected)

    def _security_headers(self) -> None:
        for name, value in security_headers():
            self.send_header(name, value)

    def _start_sse(self, *, keep_alive: bool = True) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive" if keep_alive else "close")
        self._security_headers()
        self.end_headers()

    def _read_json(self, *, max_bytes: int) -> dict[str, Any]:
        """Read one request body through the shared strict JSON boundary."""

        return read_json_body(self.headers, self.rfile, max_bytes=max_bytes)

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
        self._security_headers()
        if extra_headers:
            for name, header_value in extra_headers.items():
                self.send_header(name, header_value)
        self.end_headers()
        # A HEAD response carries the headers its GET would, and no body.
        if self.command != "HEAD":
            self.wfile.write(data)
        self.wfile.flush()

    def _error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        # An error can be answered without having read the request body -- an
        # unimplemented method, a rejected credential -- and those unread bytes
        # would be parsed as the next request on a reused connection.  Retiring
        # the connection is the only framing-safe answer, and it is why the
        # stdlib's own error path sends Connection: close.
        self.close_connection = True
        self._json(
            status,
            LabError(status, code, message).to_dict(),
            extra_headers={"Connection": "close", **(extra_headers or {})},
        )


def _exact_query(
    raw_query: str,
    *,
    required: set[str] | None = None,
    optional: set[str] | None = None,
) -> dict[str, str]:
    required = set() if required is None else required
    optional = set() if optional is None else optional
    parsed = parse_qs(raw_query, keep_blank_values=True, strict_parsing=False)
    if not required <= set(parsed) or not set(parsed) <= required | optional:
        raise ValueError("query fields are invalid")
    if any(len(values) != 1 or values[0] == "" for values in parsed.values()):
        raise ValueError("query values must be singular and non-empty")
    return {name: values[0] for name, values in parsed.items()}


def _query_int(
    query: dict[str, str],
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    text = query.get(name)
    if text is None:
        return default
    if not text.isascii() or not text.isdecimal():
        raise ValueError(f"{name} must be a decimal integer")
    value = int(text)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} is out of range")
    return value


def _archive_identifier(value: Any, *, name: str) -> str:
    if type(value) is not str or not value or len(value) > 128 or value != value.strip():
        raise ValueError(f"{name} must be a non-empty identifier")
    return value


def _positive_int(value: Any, *, name: str) -> int:
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _nonnegative_int(value: Any, *, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _encode_archive_cursor(value: dict[str, Any]) -> str:
    encoded = canonical_json_bytes(value)
    return base64.urlsafe_b64encode(encoded).rstrip(b"=").decode("ascii")


def _encode_archive_snapshot(
    archive_reader_token: str,
    *,
    run_id: str,
    session_id: str | None,
    snapshot_max_id: int,
) -> str:
    _archive_identifier(run_id, name="run_id")
    if session_id is not None:
        _archive_identifier(session_id, name="session_id")
    _nonnegative_int(snapshot_max_id, name="snapshot_max_id")
    payload = canonical_json_bytes(
        {
            "run_id": run_id,
            "session_id": session_id,
            "snapshot_max_id": snapshot_max_id,
        }
    )
    key = hmac.digest(
        archive_reader_token.encode("utf-8"),
        _ARCHIVE_SNAPSHOT_KEY_DOMAIN,
        hashlib.sha256,
    )
    signature = hmac.digest(
        key,
        _ARCHIVE_SNAPSHOT_MAC_DOMAIN + payload,
        hashlib.sha256,
    )
    return encode_archive_snapshot_envelope(payload, signature)


def _decode_archive_snapshot(
    archive_reader_token: str,
    value: str,
    *,
    run_id: str,
    session_id: str,
) -> int:
    try:
        payload, signature = decode_archive_snapshot_envelope(value)
    except ValueError as exc:
        raise ValueError("archive snapshot is invalid") from exc
    key = hmac.digest(
        archive_reader_token.encode("utf-8"),
        _ARCHIVE_SNAPSHOT_KEY_DOMAIN,
        hashlib.sha256,
    )
    expected_signature = hmac.digest(
        key,
        _ARCHIVE_SNAPSHOT_MAC_DOMAIN + payload,
        hashlib.sha256,
    )
    if not hmac.compare_digest(signature, expected_signature):
        raise ValueError("archive snapshot is invalid")
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("archive snapshot is invalid") from exc
    if type(decoded) is not dict or set(decoded) != {
        "run_id",
        "session_id",
        "snapshot_max_id",
    }:
        raise ValueError("archive snapshot is invalid")
    if decoded["run_id"] != run_id or decoded["session_id"] != session_id:
        raise ValueError("archive snapshot belongs to another scope")
    return _nonnegative_int(decoded["snapshot_max_id"], name="snapshot_max_id")


def _decode_archive_cursor(value: str, *, fields: set[str]) -> dict[str, Any]:
    if type(value) is not str or not value or len(value) > 1_024 or not value.isascii():
        raise ValueError("archive cursor is invalid")
    padding = "=" * (-len(value) % 4)
    try:
        encoded = base64.b64decode(
            f"{value}{padding}",
            altchars=b"-_",
            validate=True,
        )
        decoded = json.loads(encoded.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("archive cursor is invalid") from exc
    if type(decoded) is not dict or set(decoded) != fields:
        raise ValueError("archive cursor is invalid")
    return decoded


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the loopback target observatory.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--database", type=Path, default=DEFAULT_OBSERVER_DATABASE)
    parser.add_argument("--ingest-token-file", type=Path)
    parser.add_argument("--console-token-file", type=Path)
    parser.add_argument("--reader-token-file", type=Path)
    parser.add_argument("--archive-reader-token-file", type=Path)
    parser.add_argument("--create-ingest-token-file", type=Path)
    parser.add_argument("--create-console-token-file", type=Path)
    parser.add_argument("--create-reader-token-file", type=Path)
    parser.add_argument("--create-archive-reader-token-file", type=Path)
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
    if args.archive_reader_token_file and args.create_archive_reader_token_file:
        parser.error("provide at most one archive reader token-file option")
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
    archive_reader_token = (
        create_token_file(args.create_archive_reader_token_file)
        if args.create_archive_reader_token_file
        else resolve_token(args.archive_reader_token_file)
        if args.archive_reader_token_file
        else None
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
            archive_reader_token=archive_reader_token,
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
