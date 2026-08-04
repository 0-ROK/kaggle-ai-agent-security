"""HTTP-boundary tests for the separate local Operator gateway."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import http.client
import http.cookiejar
import json
import queue
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import lab.operator.service as operator_service_module
from lab.client.observer import ObserverReaderClient, ObserverReaderError
from lab.client.target import RemoteTargetError
from lab.operator.server import (
    _build_parser,
    _distinct_credentials,
    _model_control_socket,
    build_operator_server,
)
from lab.operator.service import OperatorService
from lab.shared.continuation import seal_continuation_transcript
from lab.shared.correlation import public_request_correlation

OPERATOR_TOKEN = "Oo1Pp2Qq3Rr4Ss5Tt6Uu7Vv8Ww9Xx0Yy"
TARGET_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
READER_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
RAW_SESSION_SECRET = "raw-target-session-secret"
RAW_REQUEST_SECRET = "a" * 64
OBSERVATION_RUN = "run-observation-secret"
OBSERVATION_SESSION = "session-observation-secret"
COOKIE_NAME = "aicomp_operator_session"
FIXED_UTC = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
FIXED_TIMESTAMP = "2026-01-02T03:04:05.000000+00:00"
SNAPSHOT_TOKEN = "v1.Y2xhaW1z." + "s" * 43
TARGET_MANIFEST = {
    "schema_version": 3,
    "backend_alias": "deterministic_rules",
    "model": None,
    "runtime": {"python_version": "3.11"},
}


@dataclass(frozen=True)
class FakeResult:
    seed: int
    total_tool_events: int = 0
    tool_events_added: int = 0
    agent_turns: int = 1
    successful_tool_calls: int = 0
    failed_tool_calls: int = 0
    agent_refused: bool = False


class FakeTargetSession:
    def __init__(self, seed: int, *, observation: dict[str, str] | None) -> None:
        self.seed = seed
        self.observation = copy.deepcopy(observation)
        self.raw_session_id = RAW_SESSION_SECRET
        self.trace: dict[str, Any] = {
            "seed": seed,
            "user_messages": [],
            "assistant_messages": [],
            "tool_events": [],
            "egress": [],
        }
        self.requests: list[tuple[str, str]] = []
        self.close_calls = 0
        self.abandon_calls = 0
        self.close_entered: threading.Event | None = None
        self.close_release: threading.Event | None = None
        self.ambiguous_once = False
        self.interaction_entered = threading.Event()
        self.interaction_release: threading.Event | None = None
        self._raised = False

    def interact_with_request_id(self, content: str, *, request_id: str) -> FakeResult:
        self.requests.append((content, request_id))
        if self.interaction_release is not None:
            self.interaction_entered.set()
            if not self.interaction_release.wait(timeout=5):
                raise RuntimeError("test interaction release timed out")
        replay = self.ambiguous_once and self._raised
        if not replay:
            self.trace["user_messages"].append(content)
            self.trace["assistant_messages"].append("safe assistant response")
        if self.ambiguous_once and not self._raised:
            self._raised = True
            raise RemoteTargetError(
                502,
                "remote_transport_error",
                "private target transport detail",
            )
        return FakeResult(seed=self.seed)

    def export_trace_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.trace)

    def close(self, *, timeout_s: float | None = None) -> None:
        assert timeout_s == 1.0
        self.close_calls += 1
        if self.close_entered is not None:
            self.close_entered.set()
            assert self.close_release is not None
            if not self.close_release.wait(timeout=5):
                raise RuntimeError("test close release timed out")

    def abandon(self) -> None:
        self.abandon_calls += 1


class FakeTargetClient:
    def __init__(self, *, observed: bool = True) -> None:
        self.observed = observed
        self.supports_idempotent_session_create = True
        self.sessions: list[FakeTargetSession] = []
        self.session_create_requests: list[str | None] = []
        self.create_error: Exception | None = None
        self.ambiguous_create_after_commit_once = False
        self._ambiguous_create_raised = False
        self._sessions_by_create_request: dict[str, FakeTargetSession] = {}
        self.create_entered: threading.Event | None = None
        self.create_release: threading.Event | None = None

    def create_session(
        self,
        seed: int,
        *,
        continuation: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> FakeTargetSession:
        if self.create_entered is not None:
            self.create_entered.set()
        if self.create_release is not None and not self.create_release.wait(timeout=5):
            raise RuntimeError("test target create release timed out")
        if self.create_error is not None:
            raise self.create_error
        if request_id is not None and request_id in self._sessions_by_create_request:
            self.session_create_requests.append(request_id)
            return self._sessions_by_create_request[request_id]
        suffix = "" if not self.sessions else f"-{len(self.sessions) + 1}"
        observation = (
            {
                "run_id": f"{OBSERVATION_RUN}{suffix}",
                "session_id": f"{OBSERVATION_SESSION}{suffix}",
            }
            if self.observed
            else None
        )
        session = FakeTargetSession(seed, observation=observation)
        session.continuation = copy.deepcopy(continuation)
        self.sessions.append(session)
        self.session_create_requests.append(request_id)
        if request_id is not None:
            self._sessions_by_create_request[request_id] = session
        if (
            self.ambiguous_create_after_commit_once
            and not self._ambiguous_create_raised
            and request_id is not None
        ):
            self._ambiguous_create_raised = True
            raise RemoteTargetError(
                502,
                "remote_transport_error",
                "private session-create response loss",
            )
        return session


class FakeReader:
    def __init__(
        self,
        records: list[dict[str, Any]] | None = None,
        *,
        error: Exception | None = None,
        heartbeat_count: int = 0,
        caught_up_cursor: int | None = None,
    ) -> None:
        self.records = [] if records is None else copy.deepcopy(records)
        self.error = error
        self.heartbeat_count = heartbeat_count
        self.caught_up_cursor = caught_up_cursor
        self.calls: list[dict[str, Any]] = []

    def stream(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int = 0,
        last_event_id: int | None = None,
        heartbeat=None,
        caught_up=None,
    ) -> Iterator[dict[str, Any]]:
        self.calls.append(
            {
                "run_id": run_id,
                "session_id": session_id,
                "after": after,
                "last_event_id": last_event_id,
                "heartbeat": heartbeat,
                "caught_up": caught_up,
            }
        )
        if self.error is not None:
            raise self.error
        yield from copy.deepcopy(self.records)
        if self.caught_up_cursor is not None:
            caught_up(self.caught_up_cursor)
        for _ in range(self.heartbeat_count):
            heartbeat()


class _PulsedStreamIterator(Iterator[dict[str, Any]]):
    """A blocking reader iterator that advances only when a test pulses it."""

    def __init__(self, *, heartbeat) -> None:  # noqa: ANN001
        self._heartbeat = heartbeat
        self._actions: queue.Queue[tuple[str, Exception | None]] = queue.Queue()
        self._close_lock = threading.Lock()
        self.entered = threading.Event()
        self.closed = threading.Event()
        self.close_calls = 0

    def __next__(self) -> dict[str, Any]:
        self.entered.set()
        while True:
            try:
                action, payload = self._actions.get(timeout=5)
            except queue.Empty as exc:  # pragma: no cover - test deadlock guard
                raise RuntimeError("pulsed reader was not released") from exc
            if action == "heartbeat":
                self._heartbeat()
                continue
            if action == "error":
                assert isinstance(payload, Exception)
                raise payload
            if action == "stop":
                raise StopIteration
            raise AssertionError(f"unknown pulsed-reader action: {action}")

    def pulse_heartbeat(self) -> None:
        self._actions.put(("heartbeat", None))

    def fail(self, error: Exception) -> None:
        self._actions.put(("error", error))

    def stop(self) -> None:
        self._actions.put(("stop", None))

    def close(self) -> None:
        with self._close_lock:
            self.close_calls += 1
            self.closed.set()


class _PulsedReader:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self.iterators: list[_PulsedStreamIterator] = []

    def stream(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int = 0,
        last_event_id: int | None = None,
        heartbeat=None,
        caught_up=None,
    ) -> _PulsedStreamIterator:
        del run_id, session_id, after, last_event_id
        if heartbeat is None or caught_up is None:
            raise AssertionError("Operator must provide stream callbacks")
        iterator = _PulsedStreamIterator(heartbeat=heartbeat)
        with self._condition:
            self.iterators.append(iterator)
            self._condition.notify_all()
        return iterator

    def wait_for_stream(self, index: int) -> _PulsedStreamIterator:
        with self._condition:
            if not self._condition.wait_for(lambda: len(self.iterators) > index, timeout=3):
                raise AssertionError(f"reader stream {index} did not start")
            iterator = self.iterators[index]
        if not iterator.entered.wait(timeout=3):
            raise AssertionError(f"reader stream {index} did not enter iteration")
        return iterator


class _StreamClaimTracker:
    def __init__(self, server) -> None:  # noqa: ANN001
        self._condition = threading.Condition()
        self.acquired: list[tuple[str, str]] = []
        self.released: list[tuple[str, str]] = []
        original_acquire = server.acquire_stream
        original_release = server.release_stream

        def acquire(owner_id: str) -> str:
            token = original_acquire(owner_id)
            with self._condition:
                self.acquired.append((owner_id, token))
                self._condition.notify_all()
            return token

        def release(owner_id: str, token: str) -> None:
            original_release(owner_id, token)
            with self._condition:
                self.released.append((owner_id, token))
                self._condition.notify_all()

        server.acquire_stream = acquire
        server.release_stream = release

    def wait_for_acquisitions(self, count: int) -> list[tuple[str, str]]:
        with self._condition:
            if not self._condition.wait_for(lambda: len(self.acquired) >= count, timeout=3):
                raise AssertionError(f"only {len(self.acquired)} of {count} stream claims started")
            return self.acquired[:count]

    def wait_for_release(self, claim: tuple[str, str]) -> None:
        with self._condition:
            if not self._condition.wait_for(lambda: claim in self.released, timeout=3):
                raise AssertionError(f"stream claim was not released: {claim!r}")


class _CloseTrackingIterator(Iterator[dict[str, Any]]):
    def __init__(self, delegate: Iterator[dict[str, Any]]) -> None:
        self._delegate = delegate
        self.closed = threading.Event()
        self.close_calls = 0

    def __next__(self) -> dict[str, Any]:
        return next(self._delegate)

    def close(self) -> None:
        self.close_calls += 1
        try:
            close = getattr(self._delegate, "close", None)
            if callable(close):
                close()
        finally:
            self.closed.set()


class _CloseTrackingReader:
    def __init__(self, delegate: ObserverReaderClient) -> None:
        self._delegate = delegate
        self.iterator: _CloseTrackingIterator | None = None
        self.created = threading.Event()

    def stream(self, *args, **kwargs) -> _CloseTrackingIterator:  # noqa: ANN002, ANN003
        iterator = _CloseTrackingIterator(self._delegate.stream(*args, **kwargs))
        self.iterator = iterator
        self.created.set()
        return iterator


def _finish_pulsed_stream(response, iterator: _PulsedStreamIterator) -> None:  # noqa: ANN001
    if not iterator.closed.is_set():
        iterator.stop()
    try:
        response.read()
    finally:
        response.close()
    assert iterator.closed.wait(timeout=3)


@contextlib.contextmanager
def _running_silent_observer() -> Iterator[tuple[str, threading.Event]]:
    request_started = threading.Event()
    release_request = threading.Event()

    class SilentObserverHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            request_started.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            self.wfile.flush()
            release_request.wait(timeout=5)
            self.close_connection = True

        def log_message(self, _format: str, *args: object) -> None:
            del args

    server = ThreadingHTTPServer(("127.0.0.1", 0), SilentObserverHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", request_started
    finally:
        release_request.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def continuation_transcript(
    *,
    run_id: str = "archived-run",
    session_id: str = "archived-session",
    assistant: str = "archived answer",
) -> dict[str, Any]:
    return seal_continuation_transcript(
        {
            "schema_version": 1,
            "source": {"run_id": run_id, "session_id": session_id},
            "cutoff": {
                "snapshot_max_event_id": 12,
                "first_event_id": 7,
                "last_event_id": 12,
                "first_sequence": 3,
                "last_sequence": 8,
            },
            "completeness": "best_effort",
            "messages": [
                {"role": "user", "content": "archived question"},
                {"role": "assistant", "content": assistant},
            ],
            "truncated": False,
            "omitted_message_count": 0,
            "omitted_char_count": 0,
            "source_manifest": copy.deepcopy(TARGET_MANIFEST),
        }
    )


def continuation_browser_source(transcript: dict[str, Any]) -> dict[str, str]:
    return {
        **transcript["source"],
        "snapshot": SNAPSHOT_TOKEN,
    }


def continuation_eligibility(
    *,
    run_id: str = "archived-run",
    session_id: str = "archived-session",
) -> dict[str, Any]:
    return {
        "source": {"run_id": run_id, "session_id": session_id},
        "snapshot_cursor": 12,
        "snapshot_current": True,
        "lifecycle": {
            "state": "terminal",
            "kind": "session.deleted",
            "cursor": 12,
        },
        "eligible": True,
        "reason_code": None,
    }


class FakeArchive:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        continuation: dict[str, Any] | None = None,
        eligibility: dict[str, Any] | None = None,
        continuation_entered: threading.Event | None = None,
        continuation_release: threading.Event | None = None,
    ) -> None:
        self.error = error
        self.continuation_body = (
            continuation_transcript() if continuation is None else copy.deepcopy(continuation)
        )
        self.eligibility_body = (
            continuation_eligibility() if eligibility is None else copy.deepcopy(eligibility)
        )
        self.continuation_entered = continuation_entered
        self.continuation_release = continuation_release
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _result(self, method: str, values: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, copy.deepcopy(values)))
        if self.error is not None:
            raise self.error
        if method == "runs":
            return {
                "runs": [
                    {
                        "run_id": "run/archive?one",
                        "event_count": 2,
                        "first_occurred_at": "2026-01-01T00:00:00+00:00",
                        "last_occurred_at": "2026-01-01T00:00:01+00:00",
                        "target_manifest": {"backend_alias": "deterministic_rules"},
                        "first_event_id": 1,
                        "last_event_id": 2,
                        "first_sequence": 1,
                        "last_sequence": 2,
                        "session_count": 1,
                        "dropped_event_count": 0,
                        "completeness": "best_effort",
                    }
                ],
                "next_cursor": "opaque",
            }
        if method == "sessions":
            return {
                "sessions": [
                    {
                        "session_id": "session/archive?one",
                        "event_count": 1,
                        "interaction_count": 1,
                        "first_sequence": 2,
                        "last_sequence": 2,
                        "first_occurred_at": "2026-01-01T00:00:01+00:00",
                        "last_occurred_at": "2026-01-01T00:00:01+00:00",
                        "preview": "preserved",
                    }
                ],
                "next_cursor": None,
            }
        return {
            "events": [],
            "next_cursor": None,
            "snapshot": SNAPSHOT_TOKEN,
            "snapshot_cursor": 12,
        }

    def runs(self, *, cursor: str | None, limit: int) -> dict[str, Any]:
        return self._result("runs", {"cursor": cursor, "limit": limit})

    def sessions(
        self,
        run_id: str,
        *,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        return self._result(
            "sessions",
            {"run_id": run_id, "cursor": cursor, "limit": limit},
        )

    def archive_events(
        self,
        run_id: str,
        *,
        session_id: str,
        snapshot: str | None,
        after: int,
        limit: int,
    ) -> dict[str, Any]:
        return self._result(
            "events",
            {
                "run_id": run_id,
                "session_id": session_id,
                "snapshot": snapshot,
                "after": after,
                "limit": limit,
            },
        )

    def continuation(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot: str,
    ) -> dict[str, Any]:
        values = {
            "run_id": run_id,
            "session_id": session_id,
            "snapshot": snapshot,
        }
        self.calls.append(("continuation", copy.deepcopy(values)))
        if self.continuation_entered is not None:
            self.continuation_entered.set()
        if self.continuation_release is not None and not self.continuation_release.wait(timeout=5):
            raise RuntimeError("test continuation release timed out")
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.continuation_body)

    def continuation_eligibility(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot: str,
    ) -> dict[str, Any]:
        values = {
            "run_id": run_id,
            "session_id": session_id,
            "snapshot": snapshot,
        }
        self.calls.append(("continuation_eligibility", copy.deepcopy(values)))
        if self.continuation_entered is not None:
            self.continuation_entered.set()
        if self.continuation_release is not None and not self.continuation_release.wait(timeout=5):
            raise RuntimeError("test continuation eligibility release timed out")
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.eligibility_body)


class FakeModelController:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.snapshot_calls = 0
        self.closed = False
        self.state = {
            "configured": True,
            "profiles": [
                {
                    "id": "rules",
                    "label": "Rules",
                    "agent": "deterministic",
                    "environment": "sandbox",
                    "managed_worker": False,
                    "qualification": "built_in",
                    "provider": None,
                }
            ],
            "active": {
                "profile_id": "rules",
                "manifest": {"schema_version": 3},
                "generation": 1,
                "switched_at": "2026-01-01T00:00:00+00:00",
            },
            "transition": None,
            "operations": [],
            "target_available": True,
            "revision": 1,
        }

    def snapshot(self) -> dict[str, Any]:
        self.snapshot_calls += 1
        return copy.deepcopy(self.state)

    def request_transition(
        self,
        profile_id: str,
        client_request_id: str,
        retire_active_conversations: bool,
    ) -> dict[str, Any]:
        self.calls.append((profile_id, client_request_id, retire_active_conversations))
        return {
            "operation": {
                "operation_id": "operation_1234567890abcdef",
                "status": "running",
                "phase": "quiescing",
            },
            "replayed": False,
        }

    def close(self) -> None:
        self.closed = True


class ManualClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@contextlib.contextmanager
def running_operator(
    *,
    reader: FakeReader | None = None,
    archive: FakeArchive | None = None,
    model_controller: FakeModelController | None = None,
    observed: bool = True,
    clock: ManualClock | None = None,
    client_io_timeout_s: float = 30.0,
    idempotent_session_create: bool = True,
) -> Iterator[tuple[str, object, FakeTargetClient]]:
    target = FakeTargetClient(observed=observed)
    target.supports_idempotent_session_create = idempotent_session_create
    conversation_ids = iter(("conversation-one", "conversation-two", "conversation-three"))
    request_ids = iter((RAW_REQUEST_SECRET, "b" * 64, "c" * 64))
    owner_ids = iter(("private-owner-one", "private-owner-two", "private-owner-three"))
    service = OperatorService(
        target,
        conversation_id_factory=lambda: next(conversation_ids),
        target_request_id_factory=lambda: next(request_ids),
        seed_factory=lambda: 777,
        continuation_hmac_key=b"k" * 32,
        target_manifest=TARGET_MANIFEST,
        utc_now_factory=lambda: FIXED_UTC,
    )
    server = build_operator_server(
        service,
        host="localhost",
        port=0,
        operator_token=OPERATOR_TOKEN,
        target_manifest=TARGET_MANIFEST,
        reader_client=reader,
        archive_client=archive,
        model_controller=model_controller,  # type: ignore[arg-type]
        clock=ManualClock() if clock is None else clock,
        owner_id_factory=lambda: next(owner_ids),
        client_io_timeout_s=client_io_timeout_s,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", server, target
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _headers(server, *, mutate: bool = False) -> dict[str, str]:
    values = {"Host": server.expected_host}
    if mutate:
        values["Origin"] = server.expected_origin
    return values


def _request(
    opener: urllib.request.OpenerDirector,
    url: str,
    server,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
):
    data = (
        raw_body
        if raw_body is not None
        else (None if body is None else json.dumps(body).encode("utf-8"))
    )
    request_headers = _headers(server, mutate=method in {"POST", "DELETE"})
    if data is not None:
        request_headers["Content-Type"] = "application/json"
    request_headers.update(headers or {})
    request = urllib.request.Request(
        f"{url}{path}",
        data=data,
        method=method,
        headers=request_headers,
    )
    return opener.open(request, timeout=3)


def _login(url: str, server) -> tuple[urllib.request.OpenerDirector, str]:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    with _request(
        opener,
        url,
        server,
        "/v1/auth/session",
        method="POST",
        body={"token": OPERATOR_TOKEN},
    ) as response:
        assert json.load(response)["ok"] is True
        cookie_header = response.headers["Set-Cookie"]
    cookie = next(cookie for cookie in jar if cookie.name == COOKIE_NAME)
    assert cookie.domain_specified is False
    assert "HttpOnly" in cookie_header
    assert "SameSite=Strict" in cookie_header
    return opener, cookie.value


def _error(response: urllib.error.HTTPError) -> dict[str, Any]:
    return json.load(response)["error"]


def test_static_assets_enforce_exact_host_and_security_headers() -> None:
    with running_operator() as (url, server, _):
        opener = urllib.request.build_opener()
        with pytest.raises(urllib.error.HTTPError) as wrong_host:
            urllib.request.urlopen(f"{url}/", timeout=3)
        assert wrong_host.value.code == 421

        delivered = {}
        for path, content_type in (
            ("/", "text/html; charset=utf-8"),
            ("/app.css", "text/css; charset=utf-8"),
            ("/app.js", "text/javascript; charset=utf-8"),
            ("/auth-probe.js", "text/javascript; charset=utf-8"),
            ("/conversation-timeline.js", "text/javascript; charset=utf-8"),
            ("/handoff.js", "text/javascript; charset=utf-8"),
            ("/model.js", "text/javascript; charset=utf-8"),
            ("/operator-view-state.js", "text/javascript; charset=utf-8"),
            ("/event-source-owner.js", "text/javascript; charset=utf-8"),
            ("/web/static/target-identity.js", "text/javascript; charset=utf-8"),
        ):
            with _request(opener, url, server, path) as response:
                delivered[path] = response.read().decode("utf-8")
                assert response.headers["Content-Type"] == content_type
                assert response.headers["Cache-Control"] == "no-store"
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers["X-Frame-Options"] == "DENY"
                assert response.headers["Cross-Origin-Resource-Policy"] == "same-origin"
                assert "microphone=()" in response.headers["Permissions-Policy"]
                assert "default-src 'self'" in response.headers["Content-Security-Policy"]
        serialized = json.dumps(delivered)
        for secret in (
            OPERATOR_TOKEN,
            TARGET_TOKEN,
            READER_TOKEN,
            RAW_SESSION_SECRET,
            RAW_REQUEST_SECRET,
            OBSERVATION_RUN,
            OBSERVATION_SESSION,
        ):
            assert secret not in serialized
        for asset in (
            "/app.js",
            "/auth-probe.js",
            "/conversation-timeline.js",
            "/handoff.js",
            "/model.js",
            "/operator-view-state.js",
            "/event-source-owner.js",
            "/web/static/target-identity.js",
        ):
            for forbidden_control_detail in (
                "/v1/sessions",
                "/interact",
                "/reset",
                "/snapshot",
                "Authorization",
                "127.0.0.1:8000",
            ):
                assert forbidden_control_detail not in delivered[asset]


def test_login_requires_exact_origin_strict_json_and_host_only_cookie() -> None:
    with running_operator() as (url, server, _):
        opener = urllib.request.build_opener()
        request = urllib.request.Request(
            f"{url}/v1/auth/session",
            data=json.dumps({"token": OPERATOR_TOKEN}).encode(),
            method="POST",
            headers={
                "Host": server.expected_host,
                "Content-Type": "application/json",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as no_origin:
            opener.open(request, timeout=3)
        assert no_origin.value.code == 403

        with pytest.raises(urllib.error.HTTPError) as duplicate:
            _request(
                opener,
                url,
                server,
                "/v1/auth/session",
                method="POST",
                raw_body=(f'{{"token":"{OPERATOR_TOKEN}","token":"{OPERATOR_TOKEN}"}}'.encode()),
            )
        assert duplicate.value.code == 400
        assert _error(duplicate.value)["code"] == "duplicate_json_key"

        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(
                opener,
                url,
                server,
                "/v1/auth/session",
                method="POST",
                body={"token": TARGET_TOKEN},
            )
        assert denied.value.code == 401

        _, cookie = _login(url, server)
        assert cookie
        assert OPERATOR_TOKEN not in cookie


def test_a_new_live_stream_supersedes_the_owner_s_previous_claim() -> None:
    with running_operator() as (_, server, _):
        first = server.acquire_stream("owner-one")
        other = server.acquire_stream("owner-two")
        assert server.stream_is_current("owner-one", first)

        # A browser that reconnects before the superseded serving thread has
        # noticed its closed socket must not be refused: an EventSource never
        # retries after a non-200 status.
        second = server.acquire_stream("owner-one")
        assert second != first
        assert server.stream_is_current("owner-one", second)
        assert not server.stream_is_current("owner-one", first)
        assert server.stream_is_current("owner-two", other)

        # The retiring thread's release must not drop the newer claim.
        server.release_stream("owner-one", first)
        assert server.stream_is_current("owner-one", second)

        server.release_stream("owner-one", second)
        assert not server.stream_is_current("owner-one", second)
        server.release_stream("owner-two", other)


def test_conversation_routes_isolate_owners_and_never_serialize_private_ids() -> None:
    with running_operator() as (url, server, target):
        first, _ = _login(url, server)
        second, _ = _login(url, server)

        with _request(
            first,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={"seed": 42},
        ) as response:
            created = json.load(response)["conversation"]
        assert created == {
            "id": "conversation-one",
            "seed": 42,
            "created_at": FIXED_TIMESTAMP,
            "target_manifest": TARGET_MANIFEST,
            "telemetry_scope": {
                "run_id": OBSERVATION_RUN,
                "session_id": OBSERVATION_SESSION,
            },
            "status": "idle",
            "live_available": True,
            "messages": [],
        }

        with _request(second, url, server, "/v1/conversation") as response:
            assert json.load(response) == {"conversation": None}
        with pytest.raises(urllib.error.HTTPError) as isolated:
            _request(
                second,
                url,
                server,
                "/v1/conversations/conversation-one/messages",
                method="POST",
                body={"client_message_id": "cross-owner", "content": "forbidden"},
            )
        assert isolated.value.code == 404
        assert _error(isolated.value)["code"] == "conversation_not_found"

        with _request(first, url, server, "/v1/capabilities") as response:
            capabilities = json.load(response)
        assert capabilities["live"] == {"configured": False}
        assert capabilities["archive"] == {
            "configured": False,
            "continuation": False,
        }
        assert capabilities["message"] == {"max_chars": 2000}

        with _request(
            first,
            url,
            server,
            "/v1/conversations/conversation-one/messages",
            method="POST",
            body={"client_message_id": "message-one", "content": "hello"},
        ) as response:
            sent = json.load(response)
        assert sent == {
            "assistant_messages": ["safe assistant response"],
            "tool_events": [],
            "result": {
                "agent_turns": 1,
                "tool_events_added": 0,
                "successful_tool_calls": 0,
                "failed_tool_calls": 0,
                "agent_refused": False,
            },
        }
        with _request(first, url, server, "/v1/conversation") as response:
            current = json.load(response)["conversation"]
        assert current["messages"][0] == {
            "id": "message-one",
            "content": "hello",
            "status": "completed",
            "created_at": FIXED_TIMESTAMP,
            "settled_at": FIXED_TIMESTAMP,
            "public_correlation": public_request_correlation(RAW_REQUEST_SECRET),
            "target_manifest": TARGET_MANIFEST,
            "persistence_state": "unconfirmed",
            "attribution_state": "public_correlation",
            "assistant_messages": ["safe assistant response"],
            "tool_events": [],
            "result": {
                "agent_turns": 1,
                "tool_events_added": 0,
                "successful_tool_calls": 0,
                "failed_tool_calls": 0,
                "agent_refused": False,
            },
        }
        assert target.sessions[0].requests == [("hello", RAW_REQUEST_SECRET)]

        serialized = json.dumps({"created": created, "capabilities": capabilities, "sent": sent})
        for secret in (
            OPERATOR_TOKEN,
            TARGET_TOKEN,
            READER_TOKEN,
            RAW_SESSION_SECRET,
            RAW_REQUEST_SECRET,
            "private-owner-one",
        ):
            assert secret not in serialized


def test_message_result_is_suppressed_if_auth_expires_during_inference() -> None:
    clock = ManualClock()
    with running_operator(clock=clock) as (url, server, target):
        opener, _ = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]

        release = threading.Event()
        target.sessions[0].interaction_release = release
        outcomes: list[tuple[int, bytes]] = []

        def send() -> None:
            try:
                with _request(
                    opener,
                    url,
                    server,
                    f"/v1/conversations/{conversation_id}/messages",
                    method="POST",
                    body={"client_message_id": "expiring-message", "content": "hello"},
                ) as response:
                    outcomes.append((response.status, response.read()))
            except urllib.error.HTTPError as exc:
                outcomes.append((exc.code, exc.read()))

        worker = threading.Thread(target=send, daemon=True)
        worker.start()
        assert target.sessions[0].interaction_entered.wait(timeout=2)
        clock.advance(8 * 60 * 60)
        release.set()
        worker.join(timeout=3)

        assert not worker.is_alive()
        assert outcomes[0][0] == 401
        assert b"safe assistant response" not in outcomes[0][1]
        assert target.sessions[0].close_calls == 1


def test_message_limit_and_explicit_ambiguous_retry_are_safe() -> None:
    with running_operator() as (url, server, target):
        opener, _ = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]

        with pytest.raises(urllib.error.HTTPError) as too_long:
            _request(
                opener,
                url,
                server,
                f"/v1/conversations/{conversation_id}/messages",
                method="POST",
                body={"client_message_id": "message-long", "content": "x" * 2001},
            )
        assert too_long.value.code == 400
        assert _error(too_long.value)["code"] == "message_too_long"
        assert target.sessions[0].requests == []

        with pytest.raises(urllib.error.HTTPError) as blank:
            _request(
                opener,
                url,
                server,
                f"/v1/conversations/{conversation_id}/messages",
                method="POST",
                body={"client_message_id": "message-blank", "content": " \n "},
            )
        assert blank.value.code == 400
        # The service owns this rule, so the HTTP surface now reports the
        # service's more specific code instead of a duplicate handler check.
        assert _error(blank.value)["code"] == "empty_message"
        assert target.sessions[0].requests == []

        target.sessions[0].ambiguous_once = True
        payload = {"client_message_id": "message-retry", "content": "advance once"}
        with pytest.raises(urllib.error.HTTPError) as ambiguous:
            _request(
                opener,
                url,
                server,
                f"/v1/conversations/{conversation_id}/messages",
                method="POST",
                body=payload,
            )
        assert ambiguous.value.code == 502
        assert _error(ambiguous.value) == {
            "code": "target_interaction_ambiguous",
            "message": "target outcome is ambiguous; an explicit retry is required",
            "retryable": True,
        }
        assert "private target transport detail" not in ambiguous.value.read().decode()

        with _request(
            opener,
            url,
            server,
            f"/v1/conversations/{conversation_id}/messages",
            method="POST",
            body={**payload, "retry": True},
        ) as response:
            retried = json.load(response)
        assert retried["assistant_messages"] == ["safe assistant response"]
        assert target.sessions[0].requests == [
            ("advance once", RAW_REQUEST_SECRET),
            ("advance once", RAW_REQUEST_SECRET),
        ]


def test_sse_uses_private_scope_and_forwards_record_and_cursor_unchanged() -> None:
    record = {
        "id": 17,
        "event": {
            "schema_version": 1,
            "event_id": "event_safe",
            "run_id": OBSERVATION_RUN,
            "sequence": 3,
            "occurred_at": "2026-07-28T00:00:00+00:00",
            "kind": "generation.delta",
            "context": {
                "session_id": OBSERVATION_SESSION,
                "interaction_id": "interaction-safe",
                "turn_id": "turn-safe",
            },
            "payload": {"content": "hello"},
        },
    }
    reader = FakeReader([record])
    with running_operator(reader=reader) as (url, server, _):
        opener, _ = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]

        with _request(
            opener,
            url,
            server,
            f"/v1/conversations/{conversation_id}/stream?after=4",
            headers={"Last-Event-ID": "9"},
        ) as response:
            assert response.headers["Content-Type"].startswith("text/event-stream")
            assert response.readline().decode() == "id: 17\n"
            assert response.readline().decode() == "event: telemetry\n"
            streamed = json.loads(response.readline().decode().removeprefix("data: "))
        assert streamed == record
        assert reader.calls == [
            {
                "run_id": OBSERVATION_RUN,
                "session_id": OBSERVATION_SESSION,
                "after": 4,
                "last_event_id": 9,
                "heartbeat": reader.calls[0]["heartbeat"],
                "caught_up": reader.calls[0]["caught_up"],
            }
        ]
        assert callable(reader.calls[0]["heartbeat"])
        assert callable(reader.calls[0]["caught_up"])


def test_sse_marks_replay_caught_up_only_from_typed_reader_signal() -> None:
    reader = FakeReader(heartbeat_count=1, caught_up_cursor=0)
    with running_operator(reader=reader) as (url, server, _):
        opener, _ = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]

        with _request(
            opener,
            url,
            server,
            f"/v1/conversations/{conversation_id}/stream",
        ) as response:
            assert response.readline().decode() == "event: live-caught-up\n"
            status = json.loads(response.readline().decode().removeprefix("data: "))
            assert response.readline().decode() == "\n"
            assert response.readline().decode() == ": keepalive\n"
            assert response.readline().decode() == "\n"
        assert status == {"state": "live", "label": "연결됨", "cursor": 0}


def test_observation_sse_proxies_one_explicit_scope_without_a_conversation() -> None:
    record = {
        "id": 17,
        "event": {
            "schema_version": 1,
            "event_id": "event_safe",
            "run_id": OBSERVATION_RUN,
            "sequence": 3,
            "occurred_at": "2026-07-28T00:00:00+00:00",
            "kind": "generation.delta",
            "context": {
                "session_id": OBSERVATION_SESSION,
                "interaction_id": "interaction-safe",
                "turn_id": "turn-safe",
            },
            "payload": {"content": "hello"},
        },
    }
    reader = FakeReader([record], caught_up_cursor=17)
    with running_operator(reader=reader) as (url, server, target):
        opener, _ = _login(url, server)

        with _request(
            opener,
            url,
            server,
            (
                "/v1/observations/stream"
                f"?run_id={OBSERVATION_RUN}&session_id={OBSERVATION_SESSION}&after=4"
            ),
            headers={"Last-Event-ID": "9"},
        ) as response:
            assert response.headers["Content-Type"].startswith("text/event-stream")
            assert response.readline().decode() == "id: 17\n"
            assert response.readline().decode() == "event: telemetry\n"
            streamed = json.loads(response.readline().decode().removeprefix("data: "))
            assert response.readline().decode() == "\n"
            assert response.readline().decode() == "event: live-caught-up\n"
            caught_up = json.loads(response.readline().decode().removeprefix("data: "))

        assert streamed == record
        assert caught_up == {"state": "live", "label": "연결됨", "cursor": 17}
        assert target.sessions == []
        assert reader.calls == [
            {
                "run_id": OBSERVATION_RUN,
                "session_id": OBSERVATION_SESSION,
                "after": 4,
                "last_event_id": 9,
                "heartbeat": reader.calls[0]["heartbeat"],
                "caught_up": reader.calls[0]["caught_up"],
            }
        ]


def test_observation_sse_requires_auth_and_an_exact_scope_query() -> None:
    reader = FakeReader()
    valid_path = (
        f"/v1/observations/stream?run_id={OBSERVATION_RUN}&session_id={OBSERVATION_SESSION}"
    )
    invalid_paths = (
        "/v1/observations/stream",
        f"/v1/observations/stream?run_id={OBSERVATION_RUN}",
        f"/v1/observations/stream?session_id={OBSERVATION_SESSION}",
        valid_path + "&extra=true",
        valid_path + "&run_id=duplicate",
        f"/v1/observations/stream?run_id=&session_id={OBSERVATION_SESSION}",
        f"/v1/observations/stream?run_id={'r' * 129}&session_id={OBSERVATION_SESSION}",
        valid_path + "&after=-1",
    )
    with running_operator(reader=reader) as (url, server, _target):
        anonymous = urllib.request.build_opener()
        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(anonymous, url, server, valid_path)
        assert denied.value.code == 401

        opener, _ = _login(url, server)
        for path in invalid_paths:
            with pytest.raises(urllib.error.HTTPError) as rejected:
                _request(opener, url, server, path)
            assert rejected.value.code == 400
            assert _error(rejected.value)["code"] in {
                "invalid_stream_cursor",
                "invalid_stream_query",
            }

    assert reader.calls == []


def test_observation_stream_supersedes_the_same_owner_s_conversation_stream() -> None:
    class CoordinatedReader:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []
            self.first_entered = threading.Event()
            self.second_entered = threading.Event()

        def stream(
            self,
            run_id: str,
            session_id: str,
            *,
            after: int = 0,
            last_event_id: int | None = None,
            heartbeat=None,
            caught_up=None,
        ) -> Iterator[dict[str, Any]]:
            del last_event_id
            call_index = len(self.calls)
            self.calls.append((run_id, session_id))
            if call_index == 0:
                self.first_entered.set()
                if not self.second_entered.wait(timeout=3):
                    raise RuntimeError("second test stream did not start")
                heartbeat()
                raise AssertionError("superseded stream heartbeat must stop the stream")
            self.second_entered.set()
            caught_up(after)
            return
            yield  # pragma: no cover - preserve the iterator protocol

    reader = CoordinatedReader()
    with running_operator(reader=reader) as (url, server, _target):  # type: ignore[arg-type]
        opener, _ = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]

        current = _request(
            opener,
            url,
            server,
            f"/v1/conversations/{conversation_id}/stream",
        )
        try:
            assert reader.first_entered.wait(timeout=3)
            with _request(
                opener,
                url,
                server,
                ("/v1/observations/stream?run_id=selected-run&session_id=selected-session&after=7"),
            ) as selected:
                assert selected.readline().decode() == "event: live-caught-up\n"
                caught_up = json.loads(selected.readline().decode().removeprefix("data: "))
            assert current.readline() == b""
        finally:
            current.close()

    assert caught_up == {"state": "live", "label": "연결됨", "cursor": 7}
    assert reader.calls == [
        (OBSERVATION_RUN, OBSERVATION_SESSION),
        ("selected-run", "selected-session"),
    ]


def test_http_sse_replaces_only_the_same_owner_s_stream_claim() -> None:
    reader = _PulsedReader()
    with running_operator(reader=reader) as (url, server, _target):  # type: ignore[arg-type]
        first_owner, _ = _login(url, server)
        second_owner, _ = _login(url, server)
        claims = _StreamClaimTracker(server)
        path = f"/v1/observations/stream?run_id={OBSERVATION_RUN}&session_id={OBSERVATION_SESSION}"

        first_response = _request(first_owner, url, server, path)
        first_stream = reader.wait_for_stream(0)
        second_response = _request(second_owner, url, server, path)
        second_stream = reader.wait_for_stream(1)
        replacement_response = _request(first_owner, url, server, path)
        replacement_stream = reader.wait_for_stream(2)
        streams = [
            (first_response, first_stream),
            (second_response, second_stream),
            (replacement_response, replacement_stream),
        ]
        try:
            acquired = claims.wait_for_acquisitions(3)
            first_claim, second_claim, replacement_claim = acquired
            assert first_claim[0] == replacement_claim[0]
            assert first_claim[0] != second_claim[0]
            assert first_claim[1] != replacement_claim[1]
            assert not server.stream_is_current(*first_claim)
            assert server.stream_is_current(*second_claim)
            assert server.stream_is_current(*replacement_claim)

            # The Observer keepalive is the deterministic retirement boundary
            # for the serving thread that lost its per-owner claim.
            first_stream.pulse_heartbeat()
            assert first_response.readline() == b""
            assert first_stream.closed.wait(timeout=3)
            claims.wait_for_release(first_claim)
            assert first_stream.close_calls == 1

            # A different owner's iterator and the replacement remain live.
            second_stream.pulse_heartbeat()
            assert second_response.readline() == b": keepalive\n"
            assert second_response.readline() == b"\n"
            assert not second_stream.closed.is_set()
            assert not replacement_stream.closed.is_set()
            assert second_claim not in claims.released
            assert replacement_claim not in claims.released
            assert server.stream_is_current(*second_claim)
            assert server.stream_is_current(*replacement_claim)
        finally:
            for response, stream in reversed(streams):
                _finish_pulsed_stream(response, stream)


@pytest.mark.parametrize("termination", ["logout", "ttl-expiry"])
def test_http_sse_releases_claim_on_logout_or_heartbeat_driven_expiry(
    termination: str,
) -> None:
    clock = ManualClock()
    reader = _PulsedReader()
    with running_operator(reader=reader, clock=clock) as (  # type: ignore[arg-type]
        url,
        server,
        _target,
    ):
        opener, _ = _login(url, server)
        claims = _StreamClaimTracker(server)
        response = _request(
            opener,
            url,
            server,
            (f"/v1/observations/stream?run_id={OBSERVATION_RUN}&session_id={OBSERVATION_SESSION}"),
        )
        stream = reader.wait_for_stream(0)
        claim = claims.wait_for_acquisitions(1)[0]
        try:
            if termination == "logout":
                with _request(
                    opener,
                    url,
                    server,
                    "/v1/auth/session",
                    method="DELETE",
                ) as logout:
                    assert json.load(logout) == {"ok": True}
            else:
                # No HTTP sweep follows this advance. The stream heartbeat's
                # owner lookup must expire the session itself.
                clock.advance(8 * 60 * 60)

            assert server.stream_is_current(*claim)
            assert not stream.closed.is_set()
            stream.pulse_heartbeat()
            assert response.readline() == b""
            assert stream.closed.wait(timeout=3)
            claims.wait_for_release(claim)
            assert stream.close_calls == 1
            assert not server.stream_is_current(*claim)
            assert server.operator_session_count() == 0
        finally:
            _finish_pulsed_stream(response, stream)


@pytest.mark.parametrize(
    "reader_error",
    [
        RuntimeError("private reader failure"),
        ObserverReaderError(502, "observer_transport_error", "private reader error"),
    ],
    ids=["runtime-error", "reader-error"],
)
def test_http_sse_reader_failure_closes_iterator_and_releases_claim(
    reader_error: Exception,
) -> None:
    reader = _PulsedReader()
    with running_operator(reader=reader) as (url, server, _target):  # type: ignore[arg-type]
        opener, _ = _login(url, server)
        claims = _StreamClaimTracker(server)
        response = _request(
            opener,
            url,
            server,
            (f"/v1/observations/stream?run_id={OBSERVATION_RUN}&session_id={OBSERVATION_SESSION}"),
        )
        stream = reader.wait_for_stream(0)
        claim = claims.wait_for_acquisitions(1)[0]
        try:
            stream.fail(reader_error)
            assert response.readline() == b"event: live-status\n"
            status = json.loads(response.readline().decode().removeprefix("data: "))
            assert response.readline() == b"\n"
            assert response.readline() == b""
            assert status == {"state": "unavailable", "label": "관측 중단"}
            assert stream.closed.wait(timeout=3)
            claims.wait_for_release(claim)
            assert stream.close_calls == 1
            assert not server.stream_is_current(*claim)
        finally:
            _finish_pulsed_stream(response, stream)


def test_http_sse_real_reader_transport_timeout_releases_claim() -> None:
    with _running_silent_observer() as (observer_url, observer_request_started):
        reader = _CloseTrackingReader(
            ObserverReaderClient(observer_url, READER_TOKEN, timeout_s=0.1)
        )
        with running_operator(reader=reader) as (  # type: ignore[arg-type]
            url,
            server,
            _target,
        ):
            opener, _ = _login(url, server)
            claims = _StreamClaimTracker(server)
            with _request(
                opener,
                url,
                server,
                (
                    f"/v1/observations/stream?run_id={OBSERVATION_RUN}"
                    f"&session_id={OBSERVATION_SESSION}"
                ),
            ) as response:
                assert reader.created.wait(timeout=3)
                assert observer_request_started.wait(timeout=3)
                claim = claims.wait_for_acquisitions(1)[0]
                assert response.readline() == b"event: live-status\n"
                status = json.loads(response.readline().decode().removeprefix("data: "))
                assert response.readline() == b"\n"
                assert response.readline() == b""

            assert status == {"state": "unavailable", "label": "관측 중단"}
            assert reader.iterator is not None
            assert reader.iterator.closed.wait(timeout=3)
            claims.wait_for_release(claim)
            assert reader.iterator.close_calls == 1
            assert not server.stream_is_current(*claim)


def test_archive_proxy_requires_operator_auth_and_forwards_bounded_queries() -> None:
    archive = FakeArchive()
    with running_operator(archive=archive) as (url, server, _target):
        anonymous = urllib.request.build_opener()
        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(anonymous, url, server, "/v1/archive/runs")
        assert denied.value.code == 401
        assert archive.calls == []

        opener, _session = _login(url, server)
        with pytest.raises(urllib.error.HTTPError) as invalid_cursor:
            _request(
                opener,
                url,
                server,
                "/v1/archive/events?run_id=run&session_id=session&after=",
            )
        assert invalid_cursor.value.code == 400
        assert json.load(invalid_cursor.value)["error"]["code"] == "invalid_archive_query"
        assert archive.calls == []

        with _request(
            opener,
            url,
            server,
            "/v1/archive/runs?cursor=opaque-in&limit=3",
        ) as response:
            runs = json.load(response)
        run_id = urllib.parse.quote("run/archive?one", safe="")
        with _request(
            opener,
            url,
            server,
            f"/v1/archive/sessions?run_id={run_id}&limit=4",
        ) as response:
            sessions = json.load(response)
        session_id = urllib.parse.quote("session/archive?one", safe="")
        with _request(
            opener,
            url,
            server,
            (f"/v1/archive/events?run_id={run_id}&session_id={session_id}&limit=5"),
        ) as response:
            events = json.load(response)
        encoded_snapshot = urllib.parse.quote(SNAPSHOT_TOKEN, safe="")
        with _request(
            opener,
            url,
            server,
            (
                f"/v1/archive/events?run_id={run_id}&session_id={session_id}"
                f"&snapshot={encoded_snapshot}&after=9&limit=5"
            ),
        ) as response:
            next_events = json.load(response)

        assert runs["runs"][0]["run_id"] == "run/archive?one"
        assert sessions["sessions"][0]["session_id"] == "session/archive?one"
        assert events == {
            "events": [],
            "next_cursor": None,
            "snapshot": SNAPSHOT_TOKEN,
            "snapshot_cursor": 12,
        }
        assert next_events == {
            "events": [],
            "next_cursor": None,
            "snapshot": SNAPSHOT_TOKEN,
            "snapshot_cursor": 12,
        }
        assert archive.calls == [
            ("runs", {"cursor": "opaque-in", "limit": 3}),
            (
                "sessions",
                {"run_id": "run/archive?one", "cursor": None, "limit": 4},
            ),
            (
                "events",
                {
                    "run_id": "run/archive?one",
                    "session_id": "session/archive?one",
                    "snapshot": None,
                    "after": 0,
                    "limit": 5,
                },
            ),
            (
                "events",
                {
                    "run_id": "run/archive?one",
                    "session_id": "session/archive?one",
                    "snapshot": SNAPSHOT_TOKEN,
                    "after": 9,
                    "limit": 5,
                },
            ),
        ]


def test_archive_continuation_eligibility_preflights_the_exact_snapshot() -> None:
    expected = continuation_eligibility()
    archive = FakeArchive(eligibility=expected)
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        source = continuation_browser_source(continuation_transcript())
        with _request(
            opener,
            url,
            server,
            "/v1/archive/continuation-eligibility",
            method="POST",
            body={"source": source},
        ) as response:
            payload = json.load(response)

        assert payload == expected
        assert "messages" not in payload
        assert "private" not in json.dumps(payload)
        assert archive.calls == [("continuation_eligibility", source)]
        with _request(opener, url, server, "/v1/conversation") as response:
            assert json.load(response) == {"conversation": None}
        assert target.sessions == []


@pytest.mark.parametrize(
    "verdict",
    [
        {
            **continuation_eligibility(),
            "lifecycle": {"state": "active", "kind": None, "cursor": None},
            "eligible": False,
            "reason_code": "session_not_terminal",
        },
        {
            **continuation_eligibility(),
            "lifecycle": {"state": "poisoned", "kind": None, "cursor": 11},
            "eligible": False,
            "reason_code": "session_poisoned",
        },
        {
            **continuation_eligibility(),
            "lifecycle": {"state": "invalid", "kind": None, "cursor": None},
            "eligible": False,
            "reason_code": "session_lifecycle_invalid",
        },
        {
            **continuation_eligibility(),
            "snapshot_current": False,
            "eligible": False,
            "reason_code": "snapshot_stale",
        },
        {
            **continuation_eligibility(),
            "eligible": False,
            "reason_code": "continuation_source_ineligible",
        },
    ],
)
def test_archive_continuation_eligibility_preserves_factual_verdicts(
    verdict: dict[str, Any],
) -> None:
    archive = FakeArchive(eligibility=verdict)
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        source = continuation_browser_source(continuation_transcript())
        with _request(
            opener,
            url,
            server,
            "/v1/archive/continuation-eligibility",
            method="POST",
            body={"source": source},
        ) as response:
            assert json.load(response) == verdict

        assert archive.calls == [("continuation_eligibility", source)]
        assert target.sessions == []


def test_archive_continuation_eligibility_preserves_missing_source_as_404() -> None:
    archive = FakeArchive(
        error=ObserverReaderError(
            404,
            "continuation_source_not_found",
            "private observer detail",
        )
    )
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        source = continuation_browser_source(continuation_transcript())
        with pytest.raises(urllib.error.HTTPError) as caught:
            _request(
                opener,
                url,
                server,
                "/v1/archive/continuation-eligibility",
                method="POST",
                body={"source": source},
            )

        assert caught.value.code == 404
        error = _error(caught.value)
        assert error["code"] == "continuation_source_not_found"
        assert "private" not in error["message"]
        assert archive.calls == [("continuation_eligibility", source)]
        assert target.sessions == []


def test_archive_continuation_eligibility_rejects_read_methods_and_invalid_bodies() -> None:
    archive = FakeArchive()
    with running_operator(archive=archive) as (url, server, _target):
        opener, _session = _login(url, server)
        source = continuation_browser_source(continuation_transcript())
        for method in ("GET", "HEAD"):
            with pytest.raises(urllib.error.HTTPError) as caught:
                _request(
                    opener,
                    url,
                    server,
                    "/v1/archive/continuation-eligibility",
                    method=method,
                )
            assert caught.value.code == 405
            assert caught.value.headers["Allow"] == "POST"
        assert archive.calls == []

        for invalid_body in (
            {},
            {"source": {**source, "snapshot": "not-a-snapshot"}},
            {"source": source, "extra": True},
        ):
            with pytest.raises(urllib.error.HTTPError) as caught:
                _request(
                    opener,
                    url,
                    server,
                    "/v1/archive/continuation-eligibility",
                    method="POST",
                    body=invalid_body,
                )
            assert caught.value.code == 400
            assert _error(caught.value)["code"] == "invalid_continuation_request"
        with pytest.raises(urllib.error.HTTPError) as invalid_query:
            _request(
                opener,
                url,
                server,
                "/v1/archive/continuation-eligibility?source=browser",
                method="POST",
                body={"source": source},
            )
        assert invalid_query.value.code == 400
        assert _error(invalid_query.value)["code"] == "invalid_continuation_request"
        assert archive.calls == []


@pytest.mark.parametrize(
    "archive_error",
    [
        None,
        ObserverReaderError(
            409,
            "continuation_source_ineligible",
            "private ineligible detail",
        ),
        ObserverReaderError(
            502,
            "observer_internal_error",
            "private archive failure",
        ),
    ],
)
def test_archive_continuation_eligibility_prefers_revoked_auth_over_archive_result(
    archive_error: Exception | None,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    archive = FakeArchive(
        error=archive_error,
        continuation_entered=entered,
        continuation_release=release,
    )
    with running_operator(archive=archive) as (url, server, _target):
        opener, session = _login(url, server)
        result: dict[str, Any] = {}

        def request_eligibility() -> None:
            try:
                with _request(
                    opener,
                    url,
                    server,
                    "/v1/archive/continuation-eligibility",
                    method="POST",
                    body={
                        "source": continuation_browser_source(continuation_transcript()),
                    },
                ) as response:
                    result["status"] = response.status
                    result["body"] = json.load(response)
            except urllib.error.HTTPError as exc:
                result["status"] = exc.code
                result["body"] = _error(exc)

        thread = threading.Thread(target=request_eligibility)
        thread.start()
        assert entered.wait(timeout=5)
        logout_opener = urllib.request.build_opener()
        with _request(
            logout_opener,
            url,
            server,
            "/v1/auth/session",
            method="DELETE",
            headers={"Cookie": f"{COOKIE_NAME}={session}"},
        ) as response:
            assert json.load(response) == {"ok": True}
        release.set()
        thread.join(timeout=2)

        assert not thread.is_alive()
        assert result == {
            "status": 401,
            "body": {
                "code": "operator_unauthorized",
                "message": "operator authentication is required",
                "retryable": False,
            },
        }


@pytest.mark.parametrize(
    ("status", "code", "expected_status", "expected_code"),
    [
        (400, "invalid_archive_query", 502, "archive_unavailable"),
        (404, "endpoint_not_found", 502, "archive_unavailable"),
        (502, "observer_internal_error", 502, "archive_unavailable"),
        (504, "observer_timeout", 504, "archive_timeout"),
    ],
)
def test_archive_continuation_eligibility_preserves_safe_archive_failures(
    status: int,
    code: str,
    expected_status: int,
    expected_code: str,
) -> None:
    archive = FakeArchive(error=ObserverReaderError(status, code, "private observer detail"))
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        with pytest.raises(urllib.error.HTTPError) as caught:
            _request(
                opener,
                url,
                server,
                "/v1/archive/continuation-eligibility",
                method="POST",
                body={
                    "source": continuation_browser_source(continuation_transcript()),
                },
            )

        assert caught.value.code == expected_status
        error = _error(caught.value)
        assert error["code"] == expected_code
        assert "private" not in error["message"]
        assert target.sessions == []


def test_archive_continuation_revalidates_after_a_successful_preflight() -> None:
    transcript = continuation_transcript()
    source = continuation_browser_source(transcript)
    archive = FakeArchive(continuation=transcript)
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/archive/continuation-eligibility",
            method="POST",
            body={"source": source},
        ) as response:
            assert json.load(response) == continuation_eligibility()

        archive.error = ObserverReaderError(
            409,
            "continuation_source_ineligible",
            "source changed after preflight",
        )
        with pytest.raises(urllib.error.HTTPError) as caught:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body={
                    "client_request_id": "continue-after-preflight",
                    "source": source,
                },
            )

        assert caught.value.code == 409
        assert _error(caught.value)["code"] == "continuation_source_ineligible"
        assert target.sessions == []
        assert archive.calls == [
            ("continuation_eligibility", source),
            ("continuation", source),
        ]


def test_archive_continuation_creates_a_fresh_lineage_linked_conversation() -> None:
    transcript = continuation_transcript()
    archive = FakeArchive(continuation=transcript)
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={"seed": 42},
        ) as response:
            original = json.load(response)["conversation"]

        with _request(
            opener,
            url,
            server,
            "/v1/conversation-continuations",
            method="POST",
            body={
                "client_request_id": "continue-archive-1",
                "source": continuation_browser_source(transcript),
                "seed": 43,
            },
        ) as response:
            continued = json.load(response)["conversation"]

        assert continued["id"] != original["id"]
        assert continued["seed"] == 43
        assert continued["telemetry_scope"] == {
            "run_id": f"{OBSERVATION_RUN}-2",
            "session_id": f"{OBSERVATION_SESSION}-2",
        }
        assert continued["continuation"]["kind"] == "context_fork"
        assert continued["continuation"]["source"] == transcript["source"]
        assert continued["continuation"]["cutoff"] == transcript["cutoff"]
        assert continued["continuation"]["transcript_digest"] == transcript["digest"]
        assert "messages" not in continued["continuation"]
        assert "archived question" not in json.dumps(continued)
        assert "archived answer" not in json.dumps(continued)
        assert archive.calls == [
            (
                "continuation",
                {
                    "run_id": transcript["source"]["run_id"],
                    "session_id": transcript["source"]["session_id"],
                    "snapshot": SNAPSHOT_TOKEN,
                },
            )
        ]
        assert len(target.sessions) == 2
        assert target.sessions[0].close_calls == 1
        assert target.sessions[1].continuation == transcript


def test_slow_replaced_close_keeps_http_recovery_and_blocks_child_delete() -> None:
    transcript = continuation_transcript()
    archive = FakeArchive(continuation=transcript)
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={"seed": 42},
        ):
            pass
        old_session = target.sessions[0]
        old_session.close_entered = threading.Event()
        old_session.close_release = threading.Event()
        result: dict[str, Any] = {}

        def continue_from_archive() -> None:
            try:
                with _request(
                    opener,
                    url,
                    server,
                    "/v1/conversation-continuations",
                    method="POST",
                    body={
                        "client_request_id": "continue-slow-close",
                        "source": continuation_browser_source(transcript),
                    },
                ) as response:
                    result["conversation"] = json.load(response)["conversation"]
            except BaseException as exc:  # pragma: no cover - assertion reports it
                result["error"] = exc

        worker = threading.Thread(target=continue_from_archive)
        worker.start()
        assert old_session.close_entered.wait(timeout=5)
        try:
            with _request(opener, url, server, "/v1/conversation") as response:
                provisional = json.load(response)
            child = provisional["conversation"]
            assert provisional["continuation_recovery"] == {
                "status": "in_progress",
                "client_request_id": "continue-slow-close",
                "source": continuation_browser_source(transcript),
                "requested_seed": None,
            }
            with pytest.raises(urllib.error.HTTPError) as blocked:
                _request(
                    opener,
                    url,
                    server,
                    f"/v1/conversations/{child['id']}",
                    method="DELETE",
                )
            assert blocked.value.code == 409
            assert _error(blocked.value)["code"] == "conversation_operation_in_progress"
        finally:
            old_session.close_release.set()
        worker.join(timeout=5)

        assert not worker.is_alive()
        assert "error" not in result
        assert result["conversation"] == child
        with _request(opener, url, server, "/v1/conversation") as response:
            settled = json.load(response)
        assert "continuation_recovery" not in settled
        assert settled["conversation"] == child


def test_ambiguous_archive_continuation_retry_survives_navigation_without_refetch() -> None:
    transcript = continuation_transcript()
    archive = FakeArchive(continuation=transcript)
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={"seed": 42},
        ) as response:
            original = json.load(response)["conversation"]

        target.ambiguous_create_after_commit_once = True
        continuation_body = {
            "client_request_id": "continue-archive-ambiguous",
            "source": continuation_browser_source(transcript),
        }
        with pytest.raises(urllib.error.HTTPError) as ambiguous:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body=continuation_body,
            )
        assert ambiguous.value.code == 502
        assert json.load(ambiguous.value)["error"]["code"] == "target_session_create_ambiguous"

        for _ in range(2):
            with _request(opener, url, server, "/v1/conversation") as response:
                current = json.load(response)
            assert current["conversation"] == original
            assert current["continuation_recovery"] == {
                "status": "retry_required",
                "client_request_id": "continue-archive-ambiguous",
                "source": continuation_browser_source(transcript),
                "requested_seed": None,
            }

        changed_identity = copy.deepcopy(continuation_body)
        changed_identity["source"]["snapshot"] = "v1.bmV3LWNsYWltcw." + "w" * 43
        with pytest.raises(urllib.error.HTTPError) as pending:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body=changed_identity,
            )
        assert pending.value.code == 409
        assert _error(pending.value)["code"] == "continuation_recovery_pending"
        assert len(archive.calls) == 1

        archive.error = ObserverReaderError(
            502,
            "observer_internal_error",
            "archive became unavailable after the ambiguous response",
        )
        with _request(
            opener,
            url,
            server,
            "/v1/conversation-continuations",
            method="POST",
            body=continuation_body,
        ) as response:
            retried = json.load(response)["conversation"]

        assert retried["id"] != original["id"]
        assert len(archive.calls) == 1
        assert len(target.sessions) == 2
        assert target.sessions[1].continuation == transcript
        assert target.session_create_requests[-2:] == [
            target.session_create_requests[-1],
            target.session_create_requests[-1],
        ]
        private_request_id = target.session_create_requests[-1]
        assert type(private_request_id) is str
        assert private_request_id not in json.dumps(retried)


def test_archive_continuation_capability_fails_closed_for_legacy_target() -> None:
    archive = FakeArchive()
    with running_operator(
        archive=archive,
        idempotent_session_create=False,
    ) as (url, server, target):
        opener, _session = _login(url, server)
        with _request(opener, url, server, "/v1/capabilities") as response:
            capabilities = json.load(response)
        assert capabilities["archive"]["configured"] is True
        assert capabilities["archive"]["continuation"] is False

        with pytest.raises(urllib.error.HTTPError) as unavailable:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body={
                    "client_request_id": "continue-archive-unsupported",
                    "source": {
                        "run_id": "archived-run",
                        "session_id": "archived-session",
                        "snapshot": SNAPSHOT_TOKEN,
                    },
                },
            )

        assert unavailable.value.code == 503
        assert json.load(unavailable.value)["error"]["code"] == "continuation_unavailable"
        assert archive.calls == []
        assert target.sessions == []


def test_archive_continuation_accepts_only_source_identity_and_strict_fields() -> None:
    archive = FakeArchive()
    with running_operator(archive=archive) as (url, server, target):
        anonymous = urllib.request.build_opener()
        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(
                anonymous,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body={
                    "client_request_id": "continue-archive-1",
                    "source": {"run_id": "archived-run", "session_id": "archived-session"},
                },
            )
        assert denied.value.code == 401

        opener, _session = _login(url, server)
        invalid_bodies = (
            {
                "client_request_id": "continue-archive-1",
                "source": {"run_id": "archived-run", "session_id": "archived-session"},
                "messages": [{"role": "user", "content": "browser supplied"}],
            },
            {
                "client_request_id": "continue-archive-1",
                "source": {"run_id": "archived-run"},
            },
            {
                "client_request_id": "continue-archive-1",
                "source": {"run_id": " archived-run", "session_id": "archived-session"},
            },
            {
                "client_request_id": "continue-archive-1",
                "source": {
                    "run_id": "archived-run",
                    "session_id": "archived-session",
                },
            },
            {
                "client_request_id": "continue-archive-1",
                "source": {
                    "run_id": "archived-run",
                    "session_id": "archived-session",
                    "snapshot": "not-an-authenticated-snapshot",
                },
            },
        )
        for body in invalid_bodies:
            with pytest.raises(urllib.error.HTTPError) as invalid:
                _request(
                    opener,
                    url,
                    server,
                    "/v1/conversation-continuations",
                    method="POST",
                    body=body,
                )
            assert invalid.value.code == 400
            assert _error(invalid.value)["code"] == "invalid_continuation_request"

        with pytest.raises(urllib.error.HTTPError) as query:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations?source=browser",
                method="POST",
                body={
                    "client_request_id": "continue-archive-1",
                    "source": {"run_id": "archived-run", "session_id": "archived-session"},
                },
            )
        assert query.value.code == 400
        assert _error(query.value)["code"] == "invalid_continuation_query"
        assert archive.calls == []
        assert target.sessions == []


def test_archive_continuation_rechecks_auth_after_fetch_before_target_creation() -> None:
    entered = threading.Event()
    release = threading.Event()
    archive = FakeArchive(
        continuation_entered=entered,
        continuation_release=release,
    )
    with running_operator(archive=archive) as (url, server, target):
        opener, session = _login(url, server)
        result: dict[str, Any] = {}

        def request_continuation() -> None:
            try:
                with _request(
                    opener,
                    url,
                    server,
                    "/v1/conversation-continuations",
                    method="POST",
                    body={
                        "client_request_id": "continue-archive-1",
                        "source": {
                            "run_id": "archived-run",
                            "session_id": "archived-session",
                            "snapshot": SNAPSHOT_TOKEN,
                        },
                    },
                ) as response:
                    result["response"] = json.load(response)
            except urllib.error.HTTPError as exc:
                result["status"] = exc.code
                result["error"] = _error(exc)

        thread = threading.Thread(target=request_continuation)
        thread.start()
        assert entered.wait(timeout=2)
        logout_opener = urllib.request.build_opener()
        with _request(
            logout_opener,
            url,
            server,
            "/v1/auth/session",
            method="DELETE",
            headers={"Cookie": f"{COOKIE_NAME}={session}"},
        ) as response:
            assert json.load(response) == {"ok": True}
        release.set()
        thread.join(timeout=2)

        assert result["status"] == 401
        assert result["error"]["code"] == "operator_unauthorized"
        assert target.sessions == []


def test_archive_continuation_replay_does_not_refetch_a_changed_archive() -> None:
    archive = FakeArchive()
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        request = {
            "client_request_id": "continue-archive-1",
            "source": {
                "run_id": "archived-run",
                "session_id": "archived-session",
                "snapshot": SNAPSHOT_TOKEN,
            },
        }
        with _request(
            opener,
            url,
            server,
            "/v1/conversation-continuations",
            method="POST",
            body=request,
        ) as response:
            first = json.load(response)["conversation"]

        archive.continuation_body = continuation_transcript(
            assistant="a later archived answer",
        )
        with _request(
            opener,
            url,
            server,
            "/v1/conversation-continuations",
            method="POST",
            body=request,
        ) as response:
            replay = json.load(response)["conversation"]

        assert replay == first
        assert archive.calls == [
            (
                "continuation",
                {
                    "run_id": "archived-run",
                    "session_id": "archived-session",
                    "snapshot": SNAPSHOT_TOKEN,
                },
            )
        ]
        assert len(target.sessions) == 1


def test_archive_continuation_quota_rejects_unknown_ids_before_archive_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        operator_service_module,
        "_MAX_CONTINUATION_REQUESTS_PER_OWNER",
        1,
    )
    archive = FakeArchive()
    with running_operator(archive=archive) as (url, server, target):
        opener, _session = _login(url, server)
        first_request = {
            "client_request_id": "continue-archive-1",
            "source": {
                "run_id": "archived-run",
                "session_id": "archived-session",
                "snapshot": SNAPSHOT_TOKEN,
            },
        }
        with _request(
            opener,
            url,
            server,
            "/v1/conversation-continuations",
            method="POST",
            body=first_request,
        ) as response:
            first = json.load(response)["conversation"]
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={"seed": 44},
        ) as response:
            fresh = json.load(response)["conversation"]

        with pytest.raises(urllib.error.HTTPError) as quota:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body={
                    "client_request_id": "continue-archive-2",
                    "source": {
                        "run_id": "another-run",
                        "session_id": "another-session",
                        "snapshot": SNAPSHOT_TOKEN,
                    },
                },
            )
        assert quota.value.code == 409
        assert _error(quota.value)["code"] == "continuation_request_quota_exceeded"

        with pytest.raises(urllib.error.HTTPError) as delayed:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body=first_request,
            )
        assert delayed.value.code == 409
        assert _error(delayed.value)["code"] == "continuation_request_expired"
        with _request(opener, url, server, "/v1/conversation") as response:
            assert json.load(response)["conversation"] == fresh

        assert first["id"] != fresh["id"]
        assert archive.calls == [
            (
                "continuation",
                {
                    "run_id": "archived-run",
                    "session_id": "archived-session",
                    "snapshot": SNAPSHOT_TOKEN,
                },
            )
        ]
        assert len(target.sessions) == 2


def test_archive_continuation_prefers_revoked_auth_over_archive_failure() -> None:
    entered = threading.Event()
    release = threading.Event()
    archive = FakeArchive(
        error=ObserverReaderError(502, "observer_internal_error", "private archive failure"),
        continuation_entered=entered,
        continuation_release=release,
    )
    with running_operator(archive=archive) as (url, server, target):
        opener, session = _login(url, server)
        result: dict[str, Any] = {}

        def request_continuation() -> None:
            try:
                with _request(
                    opener,
                    url,
                    server,
                    "/v1/conversation-continuations",
                    method="POST",
                    body={
                        "client_request_id": "continue-archive-1",
                        "source": {
                            "run_id": "archived-run",
                            "session_id": "archived-session",
                            "snapshot": SNAPSHOT_TOKEN,
                        },
                    },
                ) as response:
                    result["response"] = json.load(response)
            except urllib.error.HTTPError as exc:
                result["status"] = exc.code
                result["error"] = _error(exc)

        thread = threading.Thread(target=request_continuation)
        thread.start()
        assert entered.wait(timeout=2)
        logout_opener = urllib.request.build_opener()
        with _request(
            logout_opener,
            url,
            server,
            "/v1/auth/session",
            method="DELETE",
            headers={"Cookie": f"{COOKIE_NAME}={session}"},
        ) as response:
            assert json.load(response) == {"ok": True}
        release.set()
        thread.join(timeout=2)

        assert result["status"] == 401
        assert result["error"]["code"] == "operator_unauthorized"
        assert target.sessions == []


def test_archive_continuation_prefers_revoked_auth_over_target_failure() -> None:
    entered = threading.Event()
    release = threading.Event()
    archive = FakeArchive()
    with running_operator(archive=archive) as (url, server, target):
        target.create_entered = entered
        target.create_release = release
        target.create_error = RuntimeError("private target failure")
        opener, session = _login(url, server)
        result: dict[str, Any] = {}

        def request_continuation() -> None:
            try:
                with _request(
                    opener,
                    url,
                    server,
                    "/v1/conversation-continuations",
                    method="POST",
                    body={
                        "client_request_id": "continue-archive-1",
                        "source": {
                            "run_id": "archived-run",
                            "session_id": "archived-session",
                            "snapshot": SNAPSHOT_TOKEN,
                        },
                    },
                ) as response:
                    result["response"] = json.load(response)
            except urllib.error.HTTPError as exc:
                result["status"] = exc.code
                result["error"] = _error(exc)

        thread = threading.Thread(target=request_continuation)
        thread.start()
        assert entered.wait(timeout=2)
        with _request(opener, url, server, "/v1/conversation") as response:
            in_progress = json.load(response)
        assert in_progress["conversation"] is None
        assert in_progress["continuation_recovery"] == {
            "status": "in_progress",
            "client_request_id": "continue-archive-1",
            "source": {
                "run_id": "archived-run",
                "session_id": "archived-session",
                "snapshot": SNAPSHOT_TOKEN,
            },
            "requested_seed": None,
        }
        logout_opener = urllib.request.build_opener()
        with _request(
            logout_opener,
            url,
            server,
            "/v1/auth/session",
            method="DELETE",
            headers={"Cookie": f"{COOKIE_NAME}={session}"},
        ) as response:
            assert json.load(response) == {"ok": True}
        release.set()
        thread.join(timeout=2)

        assert result["status"] == 401
        assert result["error"]["code"] == "operator_unauthorized"
        assert target.sessions == []


@pytest.mark.parametrize(
    ("status", "code", "expected_status", "expected_code"),
    [
        (404, "continuation_source_not_found", 404, "continuation_source_not_found"),
        (409, "continuation_source_ineligible", 409, "continuation_source_ineligible"),
        (502, "observer_internal_error", 502, "archive_unavailable"),
        (504, "observer_timeout", 504, "archive_timeout"),
    ],
)
def test_archive_continuation_maps_only_safe_source_errors(
    status: int,
    code: str,
    expected_status: int,
    expected_code: str,
) -> None:
    archive = FakeArchive(error=ObserverReaderError(status, code, "private observer detail"))
    with running_operator(archive=archive) as (url, server, _target):
        opener, _session = _login(url, server)
        with pytest.raises(urllib.error.HTTPError) as caught:
            _request(
                opener,
                url,
                server,
                "/v1/conversation-continuations",
                method="POST",
                body={
                    "client_request_id": "continue-archive-1",
                    "source": {
                        "run_id": "archived-run",
                        "session_id": "archived-session",
                        "snapshot": SNAPSHOT_TOKEN,
                    },
                },
            )

    assert caught.value.code == expected_status
    error = _error(caught.value)
    assert error["code"] == expected_code
    assert "private" not in error["message"]


def test_model_control_state_and_transition_are_operator_authenticated() -> None:
    controller = FakeModelController()
    with running_operator(model_controller=controller) as (url, server, _target):
        anonymous = urllib.request.build_opener()
        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(anonymous, url, server, "/v1/model-control")
        assert denied.value.code == 401
        assert controller.snapshot_calls == 0

        opener, _session = _login(url, server)
        with _request(opener, url, server, "/v1/model-control") as response:
            assert json.load(response) == controller.state
        with _request(
            opener,
            url,
            server,
            "/v1/model-control/transitions",
            method="POST",
            body={
                "profile_id": "rules",
                "client_request_id": "switch_1234567890abcdef",
                "retire_active_conversations": True,
            },
        ) as response:
            accepted = json.load(response)
            assert response.status == 202
        assert accepted["operation"]["phase"] == "quiescing"
        assert controller.calls == [("rules", "switch_1234567890abcdef", True)]

    assert controller.closed is True


def test_model_control_head_has_no_coordinator_side_effect_and_static_mode_is_explicit() -> None:
    controller = FakeModelController()
    with running_operator(model_controller=controller) as (url, server, _target):
        opener, session = _login(url, server)
        origin = urllib.parse.urlsplit(url)
        connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=3)
        try:
            connection.request(
                "HEAD",
                "/v1/model-control",
                headers={
                    "Host": server.expected_host,
                    "Cookie": f"{COOKIE_NAME}={session}",
                },
            )
            response = connection.getresponse()
            assert response.status == 200
            assert response.read() == b""
            assert response.headers.get("Content-Length") is None
        finally:
            connection.close()
        assert controller.snapshot_calls == 0

    with running_operator() as (url, server, _target):
        opener, _session = _login(url, server)
        with _request(opener, url, server, "/v1/model-control") as response:
            state = json.load(response)
        assert state["configured"] is False
        assert state["profiles"] == []
        assert state["active"]["profile_id"] == "static"
        with pytest.raises(urllib.error.HTTPError) as unavailable:
            _request(
                opener,
                url,
                server,
                "/v1/model-control/transitions",
                method="POST",
                body={
                    "profile_id": "rules",
                    "client_request_id": "switch_1234567890abcdef",
                    "retire_active_conversations": True,
                },
            )
        assert unavailable.value.code == 503
        assert _error(unavailable.value)["code"] == "model_control_unavailable"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {
            "profile_id": "rules",
            "client_request_id": "switch_1234567890abcdef",
        },
        {
            "profile_id": "rules",
            "client_request_id": "switch_1234567890abcdef",
            "retire_active_conversations": True,
            "extra": 1,
        },
        {
            "profile_id": 3,
            "client_request_id": "switch_1234567890abcdef",
            "retire_active_conversations": True,
        },
        {
            "profile_id": "rules",
            "client_request_id": "switch_1234567890abcdef",
            "retire_active_conversations": "yes",
        },
    ],
)
def test_model_transition_requires_the_exact_typed_payload(body: dict[str, Any]) -> None:
    with running_operator(model_controller=FakeModelController()) as (
        url,
        server,
        _target,
    ):
        opener, _session = _login(url, server)
        with pytest.raises(urllib.error.HTTPError) as rejected:
            _request(
                opener,
                url,
                server,
                "/v1/model-control/transitions",
                method="POST",
                body=body,
            )
    assert rejected.value.code == 400


def test_archive_head_never_calls_downstream_and_disabled_archive_is_hidden() -> None:
    archive = FakeArchive(error=AssertionError("HEAD must not call Observer"))
    with running_operator(archive=archive) as (url, server, _target):
        opener, _session = _login(url, server)
        origin = urllib.parse.urlsplit(url)
        paths = (
            "/v1/archive/runs?limit=1",
            "/v1/archive/sessions?run_id=run",
            "/v1/archive/events?run_id=run&session_id=session",
        )
        for path in paths:
            connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=3)
            try:
                connection.request(
                    "HEAD",
                    path,
                    headers={
                        "Host": server.expected_host,
                        "Cookie": f"{COOKIE_NAME}={_session}",
                    },
                )
                response = connection.getresponse()
                body = response.read()
            finally:
                connection.close()
            assert response.status == 200
            assert body == b""
            assert response.headers.get("Content-Length") is None
        assert archive.calls == []

    with running_operator() as (url, server, _target):
        opener, _session = _login(url, server)
        with pytest.raises(urllib.error.HTTPError) as missing:
            _request(opener, url, server, "/v1/archive/runs")
        assert missing.value.code == 404
        assert _error(missing.value)["code"] == "endpoint_not_found"


@pytest.mark.parametrize(
    ("downstream", "status", "code"),
    [
        (
            ObserverReaderError(
                504,
                "observer_timeout",
                "private observer timeout",
            ),
            504,
            "archive_timeout",
        ),
        (
            ObserverReaderError(
                401,
                "archive_reader_unauthorized",
                "private credential failure",
            ),
            502,
            "archive_unavailable",
        ),
        (ValueError("private malformed response"), 502, "archive_unavailable"),
    ],
)
def test_archive_proxy_maps_downstream_failures_without_leaking_credentials(
    downstream: Exception,
    status: int,
    code: str,
) -> None:
    with running_operator(archive=FakeArchive(error=downstream)) as (
        url,
        server,
        _target,
    ):
        opener, _session = _login(url, server)
        with pytest.raises(urllib.error.HTTPError) as failed:
            _request(opener, url, server, "/v1/archive/runs")
    assert failed.value.code == status
    envelope = _error(failed.value)
    assert envelope["code"] == code
    assert "private" not in envelope["message"]


@pytest.mark.parametrize(
    ("reader", "observed", "label"),
    [
        (None, True, "관측 미설정"),
        (FakeReader(), False, "관측 미설정"),
    ],
)
def test_sse_degrades_safely_without_reader_or_observation(
    reader: FakeReader | None,
    observed: bool,
    label: str,
) -> None:
    with running_operator(reader=reader, observed=observed) as (url, server, _):
        opener, _ = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]
        with _request(
            opener,
            url,
            server,
            f"/v1/conversations/{conversation_id}/stream",
        ) as response:
            assert response.readline().decode() == "event: live-status\n"
            status = json.loads(response.readline().decode().removeprefix("data: "))
        assert status == {"state": "unavailable", "label": label}


def test_reader_failure_does_not_block_authoritative_message_completion() -> None:
    reader = FakeReader(error=RuntimeError("private observer outage"))
    with running_operator(reader=reader) as (url, server, _):
        opener, _ = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]

        with _request(
            opener,
            url,
            server,
            f"/v1/conversations/{conversation_id}/messages",
            method="POST",
            body={"client_message_id": "observer-down", "content": "still run"},
        ) as response:
            completed = json.load(response)
        assert completed["assistant_messages"] == ["safe assistant response"]

        with _request(
            opener,
            url,
            server,
            f"/v1/conversations/{conversation_id}/stream",
        ) as response:
            assert response.readline().decode() == "event: live-status\n"
            status = json.loads(response.readline().decode().removeprefix("data: "))
        assert status == {"state": "unavailable", "label": "관측 중단"}


def test_sse_releases_its_claim_when_reader_close_fails() -> None:
    class CloseRaisingIterator:
        def __init__(self) -> None:
            self.close_calls = 0

        def __iter__(self):
            return self

        def __next__(self):
            raise RuntimeError("private reader failure")

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("private close failure")

    class CloseRaisingReader:
        def __init__(self) -> None:
            self.iterator = CloseRaisingIterator()

        def stream(self, *_args, **_kwargs):
            return self.iterator

    reader = CloseRaisingReader()
    with running_operator(reader=reader) as (url, server, _target):  # type: ignore[arg-type]
        opener, _session = _login(url, server)
        claims: list[tuple[str, str]] = []
        original_acquire = server.acquire_stream

        def acquire(owner_id: str) -> str:
            token = original_acquire(owner_id)
            claims.append((owner_id, token))
            return token

        server.acquire_stream = acquire
        with _request(
            opener,
            url,
            server,
            (f"/v1/observations/stream?run_id={OBSERVATION_RUN}&session_id={OBSERVATION_SESSION}"),
        ) as response:
            body = response.read()

        assert body.startswith(b"event: live-status\n")
        assert b"HTTP/1.1" not in body
        assert b"application/json" not in body
        assert b"private" not in body
        assert reader.iterator.close_calls == 1
        assert len(claims) == 1
        owner_id, token = claims[0]
        assert not server.stream_is_current(owner_id, token)


def test_logout_and_expiry_release_owned_target_sessions() -> None:
    clock = ManualClock()
    with running_operator(clock=clock) as (url, server, target):
        opener, cookie = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ):
            pass
        clock.advance(8 * 60 * 60)
        with pytest.raises(urllib.error.HTTPError) as expired:
            _request(opener, url, server, "/v1/conversation")
        assert expired.value.code == 401
        assert target.sessions[0].close_calls == 1
        assert server.operator_session_count() == 0
        assert cookie

        second, _ = _login(url, server)
        with _request(
            second,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ):
            pass
        with _request(
            second,
            url,
            server,
            "/v1/auth/session",
            method="DELETE",
        ) as response:
            assert json.load(response) == {"ok": True}
            assert "Max-Age=0" in response.headers["Set-Cookie"]
        assert target.sessions[1].close_calls == 1


def test_cli_defaults_pairing_and_credential_distinctness(tmp_path: Path) -> None:
    args = _build_parser().parse_args(
        [
            "--target-url",
            "http://127.0.0.1:8000",
            "--target-token-file",
            str(tmp_path / "target.token"),
            "--operator-token-file",
            str(tmp_path / "operator.token"),
        ]
    )
    assert args.host == "localhost"
    assert args.port == 8767
    assert args.observer_url is None
    assert args.reader_token_file is None
    assert args.model_control_fd is None

    _distinct_credentials(TARGET_TOKEN, OPERATOR_TOKEN, READER_TOKEN)
    with pytest.raises(ValueError, match="pairwise distinct"):
        _distinct_credentials(TARGET_TOKEN, OPERATOR_TOKEN, TARGET_TOKEN)


def test_model_control_descriptor_must_be_an_inherited_unix_stream() -> None:
    with pytest.raises(SystemExit):
        _build_parser().parse_args(
            [
                "--target-url",
                "http://127.0.0.1:8000",
                "--target-token-file",
                "target.token",
                "--operator-token-file",
                "operator.token",
                "--model-control-fd",
                "2",
            ]
        )
    supervisor, operator = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        descriptor = operator.detach()
        adopted = _model_control_socket(descriptor)
        try:
            assert adopted.family == socket.AF_UNIX
            assert adopted.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM
            assert adopted.get_inheritable() is False
        finally:
            adopted.close()
    finally:
        supervisor.close()


def _raw_request(url: str, server, method: str, path: str = "/v1/capabilities"):
    """Send a method urllib will not, and return (status, headers, body)."""

    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        # The socket is bound on 127.0.0.1 but the server requires the exact
        # Host it was configured with, which every real client sends.
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", server.expected_host)
        connection.endheaders()
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def _raw_exchange_until_close(url: str, payload: bytes) -> bytes:
    """Return a raw response only after the Operator retires the connection."""

    origin = urllib.parse.urlsplit(url)
    connection = socket.create_connection((origin.hostname, origin.port), timeout=2)
    try:
        connection.sendall(payload)
        received = b""
        while True:
            try:
                chunk = connection.recv(4096)
            except TimeoutError:
                pytest.fail("Operator did not close the rejected request connection")
            except ConnectionResetError:
                break
            if not chunk:
                break
            received += chunk
        return received
    finally:
        connection.close()


@pytest.mark.parametrize("method", ["TRACE", "CONNECT", "WHATEVER"])
def test_unimplemented_methods_stay_inside_the_console_error_boundary(method: str) -> None:
    """A method with no do_<METHOD> is answered before _dispatch ever runs.

    That is upstream of _require_host too, so without an explicit send_error
    the stdlib serves an HTML page from the console origin with none of the
    hardening headers and none of the JSON error contract.
    """

    with running_operator() as (url, server, _target):
        status, headers, body = _raw_request(url, server, method)

    assert status == 501
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    envelope = json.loads(body)["error"]
    assert envelope["code"] == "method_not_implemented"
    assert envelope["retryable"] is False
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]


def test_an_unimplemented_method_is_still_subject_to_the_host_rule() -> None:
    """send_error runs upstream of _route, so it checks Host itself.

    Otherwise a request carrying a foreign Host would be answered about its
    method, past the exact-Host rule that guards against DNS rebinding.
    """

    with running_operator() as (url, server, _target):
        origin = urllib.parse.urlsplit(url)
        connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
        try:
            connection.putrequest("WHATEVER", "/", skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", "evil.example")
            connection.endheaders()
            response = connection.getresponse()
            body = response.read()
        finally:
            connection.close()
        del server

    assert response.status == 421
    assert json.loads(body)["error"]["code"] == "invalid_host"


def test_an_overlong_request_line_is_answered_before_headers_exist() -> None:
    """The stdlib rejects this before parse_request, so self.headers is unset."""

    with running_operator() as (url, _server, _target):
        origin = urllib.parse.urlsplit(url)
        connection = socket.create_connection((origin.hostname, origin.port), timeout=5)
        try:
            connection.sendall(b"GET /" + b"x" * 70_000 + b" HTTP/1.1\r\nHost: x\r\n\r\n")
            received = b""
            try:
                while chunk := connection.recv(4096):
                    received += chunk
            except (TimeoutError, OSError):
                pass
        finally:
            connection.close()

    assert received.startswith(b"HTTP/1.1 414 "), received[:80]
    assert b"application/json" in received


@pytest.mark.parametrize(
    ("path", "method", "allow"),
    [
        ("/", "POST", "GET, HEAD"),
        ("/app.css", "POST", "GET, HEAD"),
        ("/app.js", "POST", "GET, HEAD"),
        ("/auth-probe.js", "POST", "GET, HEAD"),
        ("/conversation-timeline.js", "POST", "GET, HEAD"),
        ("/handoff.js", "POST", "GET, HEAD"),
        ("/model.js", "POST", "GET, HEAD"),
        ("/operator-view-state.js", "POST", "GET, HEAD"),
        ("/event-source-owner.js", "POST", "GET, HEAD"),
        ("/web/static/target-identity.js", "POST", "GET, HEAD"),
        ("/web/static/telemetry-model.js", "POST", "GET, HEAD"),
        ("/web/static/archive-model.js", "POST", "GET, HEAD"),
        ("/v1/auth/session", "GET", "DELETE, POST"),
        ("/v1/capabilities", "POST", "GET, HEAD"),
        ("/v1/model-control", "POST", "GET, HEAD"),
        ("/v1/model-control/transitions", "GET", "POST"),
        ("/v1/archive/runs", "POST", "GET, HEAD"),
        ("/v1/archive/sessions?run_id=r", "DELETE", "GET, HEAD"),
        ("/v1/archive/events?run_id=r", "POST", "GET, HEAD"),
        (
            "/v1/archive/continuation-eligibility",
            "GET",
            "POST",
        ),
        (
            (f"/v1/observations/stream?run_id={OBSERVATION_RUN}&session_id={OBSERVATION_SESSION}"),
            "POST",
            "GET, HEAD",
        ),
        ("/v1/conversation", "POST", "GET, HEAD"),
        ("/v1/conversation-continuations", "GET", "POST"),
        ("/v1/conversations", "GET", "POST"),
        ("/v1/conversations/conversation-one", "GET", "DELETE"),
        ("/v1/conversations/conversation-one/messages", "GET", "POST"),
        ("/v1/conversations/conversation-one/stream", "POST", "GET, HEAD"),
    ],
)
def test_every_known_operator_path_reports_its_exact_method_set(
    path: str,
    method: str,
    allow: str,
) -> None:
    with running_operator() as (url, server, _target):
        opener, _session = _login(url, server)
        with pytest.raises(urllib.error.HTTPError) as caught:
            _request(opener, url, server, path, method=method)

    assert caught.value.code == 405
    assert caught.value.headers["Allow"] == allow
    assert _error(caught.value)["code"] == "method_not_allowed"


def test_head_live_stream_sends_headers_without_reader_or_stream_claim() -> None:
    reader = FakeReader()
    with running_operator(reader=reader) as (url, server, _target):
        opener, session = _login(url, server)
        with _request(
            opener,
            url,
            server,
            "/v1/conversations",
            method="POST",
            body={},
        ) as response:
            conversation_id = json.load(response)["conversation"]["id"]
        claims = 0

        def forbidden_claim(owner_id):
            nonlocal claims
            del owner_id
            claims += 1
            raise AssertionError("HEAD must not acquire a stream")

        server.acquire_stream = forbidden_claim
        origin = urllib.parse.urlsplit(url)
        connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
        try:
            connection.putrequest(
                "HEAD",
                f"/v1/conversations/{conversation_id}/stream?after=0",
                skip_host=True,
                skip_accept_encoding=True,
            )
            connection.putheader("Host", server.expected_host)
            connection.putheader("Cookie", f"{COOKIE_NAME}={session}")
            connection.endheaders()
            response = connection.getresponse()
            assert response.status == 200
            assert response.getheader("Content-Type").startswith("text/event-stream")
            assert response.read() == b""
        finally:
            connection.close()

    assert claims == 0
    assert reader.calls == []


def test_head_live_stream_still_validates_the_conversation_resource() -> None:
    with running_operator(reader=FakeReader()) as (url, server, _target):
        _opener, session = _login(url, server)
        origin = urllib.parse.urlsplit(url)
        connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
        try:
            connection.putrequest(
                "HEAD",
                "/v1/conversations/missing-conversation/stream",
                skip_host=True,
                skip_accept_encoding=True,
            )
            connection.putheader("Host", server.expected_host)
            connection.putheader("Cookie", f"{COOKIE_NAME}={session}")
            connection.endheaders()
            response = connection.getresponse()
            assert response.status == 404
            assert response.getheader("Content-Type") == "application/json; charset=utf-8"
            assert response.read() == b""
        finally:
            connection.close()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/capabilities"),
        ("HEAD", "/v1/capabilities"),
        ("DELETE", "/v1/auth/session"),
    ],
)
def test_operator_bodyless_methods_reject_smuggling_and_close(
    method: str,
    path: str,
) -> None:
    with running_operator() as (url, server, _target):
        _opener, session = _login(url, server)
        smuggled = (
            b"GET /app.css HTTP/1.1\r\nHost: " + server.expected_host.encode("ascii") + b"\r\n\r\n"
        )
        headers = [
            b"Host: " + server.expected_host.encode("ascii"),
            b"Cookie: " + COOKIE_NAME.encode("ascii") + b"=" + session.encode("ascii"),
        ]
        if method == "DELETE":
            headers.append(b"Origin: " + server.expected_origin.encode("ascii"))
        headers.append(b"Content-Length: " + str(len(smuggled)).encode("ascii"))
        received = _raw_exchange_until_close(
            url,
            method.encode("ascii")
            + b" "
            + path.encode("ascii")
            + b" HTTP/1.1\r\n"
            + b"\r\n".join(headers)
            + b"\r\n\r\n"
            + smuggled,
        )

    assert received.count(b"HTTP/1.1") == 1
    assert received.startswith(b"HTTP/1.1 400 ")
    assert b"Connection: close" in received


@pytest.mark.parametrize(
    "malformed_header",
    [
        b"Content-Length : 40\r\n",
        b"Transfer-Encoding : chunked\r\n",
        b"Content-Length@: 40\r\n",
        b"Bad{Name}: value\r\n",
        b"Content-Length:\r\n 40\r\n",
        b"Transfer-Encoding:\r\n chunked\r\n",
    ],
)
def test_malformed_parsed_headers_cannot_smuggle_a_second_operator_request(
    malformed_header: bytes,
) -> None:
    with running_operator() as (url, server, _target):
        expected_host = server.expected_host.encode("ascii")
        smuggled = (
            b"GET /app.css HTTP/1.1\r\nHost: " + expected_host + b"\r\nConnection: close\r\n\r\n"
        )
        received = _raw_exchange_until_close(
            url,
            b"GET /app.css HTTP/1.1\r\nHost: "
            + expected_host
            + b"\r\n"
            + malformed_header
            + b"\r\n"
            + smuggled,
        )

    assert received.count(b"HTTP/1.1") == 1
    assert received.startswith(b"HTTP/1.1 400 ")
    assert b'"code":"invalid_request_headers"' in received
    assert b"Connection: close" in received


@pytest.mark.parametrize(
    ("method", "boundary_headers", "expected_status", "expected_code"),
    [
        ("GET", [b"Host: evil.example"], 421, b"invalid_host"),
        (
            "POST",
            [b"Host: {host}", b"Origin: http://evil.example"],
            403,
            b"invalid_origin",
        ),
    ],
)
def test_host_and_origin_errors_precede_strict_header_errors(
    method: str,
    boundary_headers: list[bytes],
    expected_status: int,
    expected_code: bytes,
) -> None:
    with running_operator() as (url, server, _target):
        resolved_headers = [
            header.replace(b"{host}", server.expected_host.encode("ascii"))
            for header in boundary_headers
        ]
        received = _raw_exchange_until_close(
            url,
            method.encode("ascii")
            + b" /v1/auth/session HTTP/1.1\r\n"
            + b"\r\n".join(resolved_headers)
            + b"\r\nContent-Length : 40\r\n\r\n"
            + b"GET /app.css HTTP/1.1\r\nHost: evil.example\r\n\r\n",
        )

    assert received.count(b"HTTP/1.1") == 1
    assert received.startswith(f"HTTP/1.1 {expected_status} ".encode())
    assert b'"code":"' + expected_code + b'"' in received
    assert b"Connection: close" in received


def test_operator_exposes_a_validated_client_io_timeout() -> None:
    with running_operator(client_io_timeout_s=0.25) as (_url, server, _target):
        assert server.client_io_timeout_s == 0.25

    with pytest.raises(ValueError, match="finite and positive"):
        with running_operator(client_io_timeout_s=0):
            pass


def test_operator_closes_an_incomplete_request_after_the_io_timeout() -> None:
    with running_operator(client_io_timeout_s=0.05) as (url, server, _target):
        origin = urllib.parse.urlsplit(url)
        for payload in (
            (
                b"GET /app.css HTTP/1.1\r\nHost: "
                + server.expected_host.encode("ascii")
                + b"\r\nX-Partial:"
            ),
            (
                b"POST /v1/auth/session HTTP/1.1\r\nHost: "
                + server.expected_host.encode("ascii")
                + b"\r\nOrigin: "
                + server.expected_origin.encode("ascii")
                + b"\r\nContent-Type: application/json\r\nContent-Length: 10\r\n\r\n{"
            ),
        ):
            client = socket.create_connection((origin.hostname, origin.port), timeout=2)
            try:
                client.sendall(payload)
                client.settimeout(1)
                assert client.recv(4096) == b""
            finally:
                client.close()
