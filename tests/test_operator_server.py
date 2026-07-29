"""HTTP-boundary tests for the separate local Operator gateway."""

from __future__ import annotations

import contextlib
import copy
import http.client
import http.cookiejar
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from lab.client.target import RemoteTargetError
from lab.operator.server import (
    _build_parser,
    _distinct_credentials,
    build_operator_server,
)
from lab.operator.service import OperatorService

OPERATOR_TOKEN = "Oo1Pp2Qq3Rr4Ss5Tt6Uu7Vv8Ww9Xx0Yy"
TARGET_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
READER_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
RAW_SESSION_SECRET = "raw-target-session-secret"
RAW_REQUEST_SECRET = "a" * 64
OBSERVATION_RUN = "run-observation-secret"
OBSERVATION_SESSION = "session-observation-secret"
COOKIE_NAME = "aicomp_operator_session"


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

    def abandon(self) -> None:
        self.abandon_calls += 1


class FakeTargetClient:
    def __init__(self, *, observed: bool = True) -> None:
        self.observed = observed
        self.sessions: list[FakeTargetSession] = []

    def create_session(self, seed: int) -> FakeTargetSession:
        observation = (
            {"run_id": OBSERVATION_RUN, "session_id": OBSERVATION_SESSION}
            if self.observed
            else None
        )
        session = FakeTargetSession(seed, observation=observation)
        self.sessions.append(session)
        return session


class FakeReader:
    def __init__(
        self,
        records: list[dict[str, Any]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.records = [] if records is None else copy.deepcopy(records)
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def stream(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int = 0,
        last_event_id: int | None = None,
        heartbeat=None,
    ) -> Iterator[dict[str, Any]]:
        self.calls.append(
            {
                "run_id": run_id,
                "session_id": session_id,
                "after": after,
                "last_event_id": last_event_id,
                "heartbeat": heartbeat,
            }
        )
        if self.error is not None:
            raise self.error
        yield from copy.deepcopy(self.records)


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
    observed: bool = True,
    clock: ManualClock | None = None,
    client_io_timeout_s: float = 30.0,
) -> Iterator[tuple[str, object, FakeTargetClient]]:
    target = FakeTargetClient(observed=observed)
    conversation_ids = iter(("conversation-one", "conversation-two", "conversation-three"))
    request_ids = iter((RAW_REQUEST_SECRET, "b" * 64, "c" * 64))
    owner_ids = iter(("private-owner-one", "private-owner-two", "private-owner-three"))
    service = OperatorService(
        target,
        conversation_id_factory=lambda: next(conversation_ids),
        target_request_id_factory=lambda: next(request_ids),
        seed_factory=lambda: 777,
    )
    server = build_operator_server(
        service,
        host="localhost",
        port=0,
        operator_token=OPERATOR_TOKEN,
        target_manifest={
            "schema_version": 3,
            "backend_alias": "deterministic_rules",
            "model": None,
            "runtime": {"python_version": "3.11"},
        },
        reader_client=reader,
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
            ("/model.js", "text/javascript; charset=utf-8"),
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
            "/model.js",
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
            OBSERVATION_RUN,
            OBSERVATION_SESSION,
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
            }
        ]
        assert callable(reader.calls[0]["heartbeat"])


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

    _distinct_credentials(TARGET_TOKEN, OPERATOR_TOKEN, READER_TOKEN)
    with pytest.raises(ValueError, match="pairwise distinct"):
        _distinct_credentials(TARGET_TOKEN, OPERATOR_TOKEN, TARGET_TOKEN)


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
        ("/model.js", "POST", "GET, HEAD"),
        ("/web/static/target-identity.js", "POST", "GET, HEAD"),
        ("/web/static/telemetry-model.js", "POST", "GET, HEAD"),
        ("/v1/auth/session", "GET", "DELETE, POST"),
        ("/v1/capabilities", "POST", "GET, HEAD"),
        ("/v1/conversation", "POST", "GET, HEAD"),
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
