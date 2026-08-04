"""Loopback-only collector and scoped read API for target telemetry."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import time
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
    allow_header,
    bearer_matches,
    classify_error,
    read_json_body,
    require_no_body,
    security_headers,
    unhandled_status_error,
    validate_client_io_timeout,
    validate_request_headers,
)
from lab.shared.protocol import (
    MAX_INGEST_BYTES,
    MAX_RESPONSE_BYTES,
    LabError,
    canonical_json_bytes,
    create_token_file,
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
_STREAM_HEARTBEAT_S: Final[float] = 10.0
# Bounds how long an idle stream sleeps before it re-checks its heartbeat deadline.
_STREAM_IDLE_WAIT_S: Final[float] = 1.0
_ARCHIVE_CATALOG_LIMIT: Final[int] = 50
_ARCHIVE_EVENT_LIMIT: Final[int] = 200
_ARCHIVE_PAGE_BYTE_BUDGET: Final[int] = MAX_RESPONSE_BYTES - 64 * 1024
_ARCHIVE_SNAPSHOT_KEY_DOMAIN: Final[bytes] = b"aicomp-observer/archive-snapshot/key/v1"
_ARCHIVE_SNAPSHOT_MAC_DOMAIN: Final[bytes] = b"aicomp-observer/archive-snapshot/claims/v1\x00"
DEFAULT_OBSERVER_DATA_DIR: Final[Path] = (
    Path.home() / "Library" / "Application Support" / "aicomp-observer"
)
DEFAULT_OBSERVER_DATABASE: Final[Path] = DEFAULT_OBSERVER_DATA_DIR / "observer.sqlite3"


class ObserverHTTPServer(ThreadingHTTPServer):
    """Separate observer process state; it never owns or proxies target control."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: ObserverStore,
        *,
        ingest_token: str,
        reader_token: str,
        archive_reader_token: str | None = None,
        client_io_timeout_s: float = DEFAULT_CLIENT_IO_TIMEOUT_S,
    ) -> None:
        host, port = server_address
        require_loopback_host(host)
        if type(port) is not int or not 0 <= port <= 65_535:
            raise ValueError("port must be an integer from 0 through 65535")
        self.client_io_timeout_s = validate_client_io_timeout(client_io_timeout_s)
        self.store = store
        self.ingest_token = validate_token(ingest_token)
        self.reader_token = validate_token(reader_token)
        self.archive_reader_token = (
            None if archive_reader_token is None else validate_token(archive_reader_token)
        )
        role_tokens = [
            self.ingest_token,
            self.reader_token,
            *([] if self.archive_reader_token is None else [self.archive_reader_token]),
        ]
        if any(
            token_matches(token, other)
            for index, token in enumerate(role_tokens)
            for other in role_tokens[index + 1 :]
        ):
            raise ValueError("observer role tokens must be pairwise distinct")
        super().__init__(server_address, ObserverRequestHandler)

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
    reader_token: str,
    archive_reader_token: str | None = None,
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
        reader_token=reader_token,
        archive_reader_token=archive_reader_token,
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
        """Answer the stdlib's own failures inside the service boundary.

        A request with no matching ``do_<METHOD>`` never reaches ``_dispatch``,
        so without this it would be served an HTML page carrying none of the
        service's hardening headers and none of its JSON error contract.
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
        self._error(404, "endpoint_not_found", "endpoint was not found")

    def _require_method(self, method: str, allowed: set[str]) -> None:
        if method not in allowed:
            raise MethodNotAllowed(allowed)

    def _reader_route(self, method: str, parsed: Any) -> None:
        """Serve the bearer-only, session-scoped Observer reader surface."""

        known = {
            "/v1/read/health",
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
            "/v1/read/archive/continuation-eligibility",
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
        if parsed.path == "/v1/read/archive/continuation-eligibility":
            self._archive_continuation_eligibility(parsed)
            return
        self._archive_events(parsed)

    def _archive_continuation(self, parsed: Any) -> None:
        try:
            query = _exact_query(
                parsed.query,
                required={"run_id", "session_id", "snapshot"},
            )
            run_id = _archive_identifier(query["run_id"], name="run_id")
            session_id = _archive_identifier(query["session_id"], name="session_id")
            snapshot_max_id = self.observer.archive_snapshot_max_id(
                query["snapshot"],
                run_id=run_id,
                session_id=session_id,
            )
        except (TypeError, ValueError):
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        if self.command == "HEAD":
            self._json(200, {})
            return
        if snapshot_max_id > self.observer.store.archive_snapshot_max_id():
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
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

    def _archive_continuation_eligibility(self, parsed: Any) -> None:
        try:
            query = _exact_query(
                parsed.query,
                required={"run_id", "session_id", "snapshot"},
            )
            run_id = _archive_identifier(query["run_id"], name="run_id")
            session_id = _archive_identifier(query["session_id"], name="session_id")
            snapshot_max_id = self.observer.archive_snapshot_max_id(
                query["snapshot"],
                run_id=run_id,
                session_id=session_id,
            )
        except (TypeError, ValueError):
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        if self.command == "HEAD":
            self._json(200, {})
            return
        if snapshot_max_id > self.observer.store.archive_snapshot_max_id():
            self._error(400, "invalid_archive_query", "archive query is invalid")
            return
        try:
            eligibility = self.observer.store.continuation_eligibility(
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
        self._json(200, eligibility)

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
                required={"run_id", "session_id"},
                optional={"snapshot", "after", "limit"},
            )
            run_id = _archive_identifier(query["run_id"], name="run_id")
            session_id = _archive_identifier(query["session_id"], name="session_id")
            after = _query_int(
                query,
                "after",
                default=0,
                minimum=0,
                maximum=2**63 - 1,
            )
            snapshot = query.get("snapshot")
            if snapshot is None:
                if after != 0:
                    raise ValueError("archive cursor requires a snapshot")
                snapshot_max_id = None
            else:
                if "after" not in query or after == 0:
                    raise ValueError("archive snapshot requires a numeric cursor")
                snapshot_max_id = self.observer.archive_snapshot_max_id(
                    snapshot,
                    run_id=run_id,
                    session_id=session_id,
                )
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
            issued_snapshot = snapshot or self.observer.issue_archive_snapshot(
                run_id,
                session_id,
                0,
            )
            self._json(
                200,
                {
                    "events": [],
                    "next_cursor": None,
                    "snapshot": issued_snapshot,
                    "snapshot_cursor": snapshot_max_id or 0,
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
        next_cursor = next_row_id
        issued_snapshot = snapshot or self.observer.issue_archive_snapshot(
            run_id,
            session_id,
            snapshot_max_id,
        )
        self._json(
            200,
            {
                "events": events,
                "next_cursor": next_cursor,
                "snapshot_cursor": snapshot_max_id,
                "snapshot": issued_snapshot,
            },
        )

    def _reader_query(
        self,
        parsed: Any,
    ) -> tuple[str, str, int]:
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
        expected = {"run_id", "session_id", "after"}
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
        if not after_text.isascii() or not after_text.isdecimal():
            raise ValueError("reader cursor is invalid")
        after = int(after_text)
        if after < 0:
            raise ValueError("reader cursor is out of range")
        return run_id, session_id, after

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

    def _reader_stream(self, parsed: Any) -> None:
        try:
            run_id, session_id, cursor = self._reader_query(parsed)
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
        caught_up = False
        try:
            while True:
                queried = should_query
                events = (
                    self.observer.store.events_for_session(
                        run_id,
                        session_id,
                        after=cursor,
                        limit=200,
                    )
                    if queried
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
                if queried and not caught_up:
                    encoded = json.dumps(
                        {"cursor": cursor},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    self.wfile.write(f"event: caught-up\ndata: {encoded}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_write = time.monotonic()
                    caught_up = True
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
    parser.add_argument("--reader-token-file", type=Path)
    parser.add_argument("--archive-reader-token-file", type=Path)
    parser.add_argument("--create-ingest-token-file", type=Path)
    parser.add_argument("--create-reader-token-file", type=Path)
    parser.add_argument("--create-archive-reader-token-file", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if bool(args.ingest_token_file) == bool(args.create_ingest_token_file):
        parser.error("provide exactly one ingest token-file option")
    if bool(args.reader_token_file) == bool(args.create_reader_token_file):
        parser.error("provide exactly one reader token-file option")
    if args.archive_reader_token_file and args.create_archive_reader_token_file:
        parser.error("provide at most one archive reader token-file option")
    ingest_token = (
        create_token_file(args.create_ingest_token_file)
        if args.create_ingest_token_file
        else resolve_token(args.ingest_token_file)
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
