from __future__ import annotations

import contextlib
import http.client
import http.cookiejar
import json
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from lab.observer.server import (
    DEFAULT_OBSERVER_DATABASE,
    _build_parser,
    build_observer_server,
)
from lab.observer.store import ObserverStore
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryContext, TelemetryEvent

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
CONSOLE_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"
CONSOLE_COOKIE = "aicomp_observer_session"


class ManualClock:
    """A monotonic clock the console-session tests advance explicitly."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@contextlib.contextmanager
def running_observer(
    database: Path,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[tuple[str, object]]:
    store = ObserverStore(database)
    server = build_observer_server(
        store,
        host="127.0.0.1",
        port=0,
        ingest_token=INGEST_TOKEN,
        console_token=CONSOLE_TOKEN,
        reader_token=READER_TOKEN,
        clock=clock,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        store.close()


@pytest.fixture
def observer(tmp_path: Path) -> Iterator[tuple[str, object]]:
    with running_observer(tmp_path / "observer.sqlite3") as running:
        yield running


def _request(url: str, path: str, *, method: str = "GET", body: dict | None = None, headers=None):
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        f"{url}{path}",
        data=payload,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    return urllib.request.urlopen(request, timeout=2)


def _login(url: str) -> tuple[urllib.request.OpenerDirector, http.cookiejar.CookieJar]:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    request = urllib.request.Request(
        f"{url}/v1/auth/session",
        data=json.dumps({"token": CONSOLE_TOKEN}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with opener.open(request, timeout=2) as response:
        body = json.load(response)
    assert body["ok"] is True
    assert body["expires_in_s"] > 0
    return opener, jar


def _session_cookie(jar: http.cookiejar.CookieJar) -> str:
    return next(cookie.value for cookie in jar if cookie.name == CONSOLE_COOKIE)


def test_ingest_is_separate_from_console_session_and_persists_events(observer) -> None:
    url, _ = observer
    event = TelemetryEvent.create(
        run_id="run_123",
        sequence=1,
        kind="session.created",
        payload={"seed": 123},
    )

    with pytest.raises(urllib.error.HTTPError) as unauthorized:
        _request(url, "/v1/ingest/events", method="POST", body={"events": [event.to_dict()]})
    assert unauthorized.value.code == 401

    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict()]},
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ) as response:
        assert json.load(response) == {"accepted": 1}

    with pytest.raises(urllib.error.HTTPError) as no_console_session:
        _request(url, "/v1/runs")
    assert no_console_session.value.code == 401

    opener, _ = _login(url)
    with opener.open(f"{url}/v1/runs", timeout=2) as response:
        run = json.load(response)["runs"][0]
    assert run["run_id"] == "run_123"
    assert run["target_manifest"] is None


def test_manifest_is_additively_projected_for_runs_and_remains_raw_in_history_and_sse(
    observer,
) -> None:
    url, _ = observer
    manifest_payload = {
        "schema_version": 3,
        "model": {"id": "example/model"},
        "backend_alias": "hf_transformers",
        "opaque": {"nested": [1, None, True]},
    }
    manifest = TelemetryEvent.create(
        run_id="run_manifest",
        sequence=1,
        kind=TARGET_MANIFEST_KIND,
        payload=manifest_payload,
    )
    following = TelemetryEvent.create(
        run_id="run_manifest",
        sequence=2,
        kind="session.created",
        payload={"seed": 123},
    )
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [manifest.to_dict(), following.to_dict()]},
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ) as response:
        assert json.load(response) == {"accepted": 2}

    with pytest.raises(urllib.error.HTTPError) as unauthorized:
        _request(
            url,
            "/v1/runs",
            headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
        )
    assert unauthorized.value.code == 401

    opener, _ = _login(url)
    with opener.open(f"{url}/v1/runs", timeout=2) as response:
        run = json.load(response)["runs"][0]
    assert set(run) == {
        "run_id",
        "event_count",
        "first_occurred_at",
        "last_occurred_at",
        "target_manifest",
    }
    assert run["run_id"] == "run_manifest"
    assert run["event_count"] == 2
    assert run["target_manifest"] == manifest_payload

    with opener.open(f"{url}/v1/runs/run_manifest/events", timeout=2) as response:
        history = json.load(response)
    assert history["next_cursor"] is None
    assert [item["event"] for item in history["events"]] == [
        manifest.to_dict(),
        following.to_dict(),
    ]

    with opener.open(f"{url}/v1/stream?after=0", timeout=2) as response:
        assert response.readline().decode("utf-8") == "id: 1\n"
        assert response.readline().decode("utf-8") == "event: telemetry\n"
        data = response.readline().decode("utf-8")
    streamed = json.loads(data.removeprefix("data: "))
    assert streamed == {"id": 1, "event": manifest.to_dict()}


def test_console_serves_static_flight_recorder_and_replays_events_over_sse(observer) -> None:
    url, _ = observer
    event = TelemetryEvent.create(
        run_id="run_123",
        sequence=1,
        kind="generation.delta",
        payload={"content": "ready"},
    )
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict()]},
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ):
        pass

    # Console structure and behaviour are covered by tests/frontend; the server
    # is responsible for serving each declared asset and for never shipping a
    # target control surface or a credential to the browser.
    delivered = {}
    for path, content_type in (
        ("/", "text/html; charset=utf-8"),
        ("/app.css", "text/css; charset=utf-8"),
        ("/app.js", "text/javascript; charset=utf-8"),
        ("/model.js", "text/javascript; charset=utf-8"),
        ("/web/static/target-identity.js", "text/javascript; charset=utf-8"),
    ):
        with _request(url, path) as response:
            delivered[path] = response.read().decode("utf-8")
            assert response.headers["Content-Type"] == content_type
            assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert delivered[path].strip()

    assert '<script type="module" src="/app.js">' in delivered["/"]
    assert 'from "/model.js"' in delivered["/app.js"]
    assert 'from "../../web/static/target-identity.js"' in delivered["/model.js"]
    for asset in ("/app.js", "/model.js", "/web/static/target-identity.js"):
        for forbidden_control_surface in (
            "/v1/targets",
            "/interact",
            "/reset",
            "/snapshot",
            "127.0.0.1:8000",
            "Authorization",
        ):
            assert forbidden_control_surface not in delivered[asset]

    opener, _ = _login(url)
    with opener.open(f"{url}/v1/stream?after=0", timeout=2) as response:
        assert response.headers["Content-Type"].startswith("text/event-stream")
        assert response.readline().decode("utf-8").startswith("id: ")
        assert response.readline().decode("utf-8").startswith("event: telemetry")
        assert b"generation.delta" in response.readline()


def test_console_uses_last_event_id_for_sse_reconnect_and_run_pagination(observer) -> None:
    url, _ = observer
    events = [
        TelemetryEvent.create(
            run_id="run_123",
            sequence=index,
            kind="generation.delta",
            payload={"content": f"chunk-{index}"},
        )
        for index in (1, 2, 3)
    ]
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict() for event in events]},
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ):
        pass

    opener, _ = _login(url)

    with opener.open(f"{url}/v1/runs/run_123/events?after=1&limit=1", timeout=2) as response:
        page = json.load(response)
    assert [item["event"]["sequence"] for item in page["events"]] == [2]
    assert page["next_cursor"] == 2

    reconnect = urllib.request.Request(
        f"{url}/v1/stream?after=0",
        headers={"Last-Event-ID": "2"},
    )
    with opener.open(reconnect, timeout=2) as response:
        assert response.readline().decode("utf-8") == "id: 3\n"
        assert b"chunk-3" in response.readline() + response.readline()


def test_reader_is_bearer_only_session_scoped_and_preserves_sse_cursor(observer) -> None:
    url, _ = observer
    requested = [
        TelemetryEvent.create(
            run_id="run_123",
            sequence=1,
            kind="generation.delta",
            payload={"content": "first"},
            context=TelemetryContext(session_id="session_123"),
        ),
        TelemetryEvent.create(
            run_id="run_123",
            sequence=3,
            kind="generation.delta",
            payload={"content": "third"},
            context=TelemetryContext(session_id="session_123"),
        ),
    ]
    other_session = TelemetryEvent.create(
        run_id="run_123",
        sequence=2,
        kind="generation.delta",
        payload={"content": "private-other-session"},
        context=TelemetryContext(session_id="session_other"),
    )
    other_run = TelemetryEvent.create(
        run_id="run_456",
        sequence=1,
        kind="generation.delta",
        payload={"content": "private-other-run"},
        context=TelemetryContext(session_id="session_123"),
    )
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={
            "events": [
                requested[0].to_dict(),
                other_session.to_dict(),
                requested[1].to_dict(),
                other_run.to_dict(),
            ]
        },
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ):
        pass

    for headers in (
        {},
        {"Authorization": f"Bearer {INGEST_TOKEN}"},
        {"Authorization": f"Bearer {CONSOLE_TOKEN}"},
    ):
        with pytest.raises(urllib.error.HTTPError) as unauthorized:
            _request(url, "/v1/read/health", headers=headers)
        assert unauthorized.value.code == 401

    reader_headers = {"Authorization": f"Bearer {READER_TOKEN}"}
    with _request(url, "/v1/read/health", headers=reader_headers) as response:
        assert json.load(response) == {"status": "ok"}

    scope = "run_id=run_123&session_id=session_123"
    with _request(
        url,
        f"/v1/read/events?{scope}&after=0&limit=1",
        headers=reader_headers,
    ) as response:
        first_page = json.load(response)
    assert [item["event"] for item in first_page["events"]] == [requested[0].to_dict()]
    assert first_page["next_cursor"] == first_page["events"][0]["id"]

    reconnect = urllib.request.Request(
        f"{url}/v1/read/stream?{scope}&after=0",
        headers={
            **reader_headers,
            "Last-Event-ID": str(first_page["next_cursor"]),
        },
    )
    with urllib.request.urlopen(reconnect, timeout=2) as response:
        assert response.readline().decode("utf-8") == "id: 3\n"
        assert response.readline().decode("utf-8") == "event: telemetry\n"
        streamed = json.loads(response.readline().decode("utf-8").removeprefix("data: "))
    assert streamed["event"] == requested[1].to_dict()
    assert "private-other-session" not in json.dumps(streamed)
    assert "private-other-run" not in json.dumps(streamed)

    for path, method, body in (
        ("/v1/runs", "GET", None),
        ("/v1/runs/run_123", "DELETE", None),
        ("/v1/ingest/events", "POST", {"events": [requested[0].to_dict()]}),
    ):
        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(
                url,
                path,
                method=method,
                body=body,
                headers=reader_headers,
            )
        assert denied.value.code == 401


@pytest.mark.parametrize(
    "query",
    [
        "",
        "run_id=run_123",
        "session_id=session_123",
        "run_id=run_123&session_id=session_123&extra=true",
        "run_id=run_123&run_id=run_456&session_id=session_123",
        "run_id=run_123&session_id=session_123&after=-1",
        "run_id=run_123&session_id=session_123&limit=0",
    ],
)
def test_reader_rejects_ambiguous_or_invalid_scope_queries(observer, query: str) -> None:
    url, _ = observer
    suffix = f"?{query}" if query else ""
    with pytest.raises(urllib.error.HTTPError) as rejected:
        _request(
            url,
            f"/v1/read/events{suffix}",
            headers={"Authorization": f"Bearer {READER_TOKEN}"},
        )
    assert rejected.value.code == 400
    assert json.load(rejected.value)["error"]["code"] == "invalid_reader_query"


def test_observer_requires_pairwise_distinct_role_tokens(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        with pytest.raises(ValueError, match="pairwise distinct"):
            build_observer_server(
                store,
                host="127.0.0.1",
                port=0,
                ingest_token=INGEST_TOKEN,
                console_token=CONSOLE_TOKEN,
                reader_token=INGEST_TOKEN,
            )
    finally:
        store.close()


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b'{"events": [], "events": []}', "duplicate_json_key"),
        (b'{"events": NaN}', "invalid_json"),
        # An overflowing literal decodes to inf, and is refused when the event
        # itself is validated rather than by the JSON boundary.
        (b'{"events": [1e999]}', "invalid_ingest_payload"),
        (b'{"events": [], "extra": true}', "unknown_fields"),
        (b"{}", "missing_fields"),
        (b'{"events": []}', "invalid_ingest_payload"),
        (b'{"events": {}}', "invalid_ingest_payload"),
        (b"[]", "invalid_json_object"),
    ],
)
def test_ingest_uses_the_shared_strict_json_boundary(observer, body: bytes, code: str) -> None:
    url, _ = observer
    request = urllib.request.Request(
        f"{url}/v1/ingest/events",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {INGEST_TOKEN}",
        },
    )

    with pytest.raises(urllib.error.HTTPError) as rejected:
        urllib.request.urlopen(request, timeout=2)

    assert rejected.value.code == 400
    assert json.load(rejected.value)["error"]["code"] == code


def test_ingest_rejects_transfer_encoded_bodies(observer) -> None:
    _, server = observer
    host, port = server.server_address[:2]
    with socket.create_connection((host, port), timeout=3) as client:
        client.sendall(
            (
                "POST /v1/ingest/events HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Authorization: Bearer {INGEST_TOKEN}\r\n"
                "Content-Type: application/json\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n"
                "\r\n"
                "0\r\n\r\n"
            ).encode("ascii")
        )
        chunks = []
        while chunk := client.recv(4096):
            chunks.append(chunk)
    response = b"".join(chunks)

    assert response.startswith(b"HTTP/1.1 400 ")
    payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
    assert payload["error"]["code"] == "unsupported_transfer_encoding"


def test_console_sessions_expire_on_their_own_deadline(tmp_path: Path) -> None:
    clock = ManualClock()
    with running_observer(tmp_path / "observer.sqlite3", clock=clock) as (url, server):
        opener, jar = _login(url)
        with opener.open(f"{url}/v1/runs", timeout=2) as response:
            assert json.load(response) == {"runs": []}
        assert server.console_session_count() == 1

        clock.advance(8 * 60 * 60)

        with pytest.raises(urllib.error.HTTPError) as expired:
            opener.open(f"{url}/v1/runs", timeout=2)
        assert expired.value.code == 401
        # The deadline is enforced, not merely advertised in the cookie, and the
        # expired session is swept rather than retained for the process lifetime.
        assert server.console_session_count() == 0
        assert _session_cookie(jar)


def test_console_logout_revokes_the_session_server_side(observer) -> None:
    url, server = observer
    opener, jar = _login(url)
    session = _session_cookie(jar)

    logout = urllib.request.Request(f"{url}/v1/auth/session", method="DELETE")
    with opener.open(logout, timeout=2) as response:
        assert json.load(response) == {"ok": True}
        assert "Max-Age=0" in response.headers["Set-Cookie"]
    assert server.console_session_count() == 0

    with pytest.raises(urllib.error.HTTPError) as revoked:
        _request(url, "/v1/runs", headers={"Cookie": f"{CONSOLE_COOKIE}={session}"})
    assert revoked.value.code == 401

    with pytest.raises(urllib.error.HTTPError) as repeated:
        _request(url, "/v1/auth/session", method="DELETE")
    assert repeated.value.code == 401


def test_revoking_a_session_ends_its_open_event_stream(observer) -> None:
    url, _ = observer
    opener, jar = _login(url)
    session = _session_cookie(jar)
    stream = opener.open(f"{url}/v1/stream?after=0", timeout=5)
    try:
        _request(
            url,
            "/v1/auth/session",
            method="DELETE",
            headers={"Cookie": f"{CONSOLE_COOKIE}={session}"},
        ).close()
        assert stream.read() == b""
    finally:
        stream.close()


def test_observer_module_has_a_console_entrypoint() -> None:
    from lab.observer.__main__ import main

    assert callable(main)


def test_observer_defaults_to_the_private_application_support_database() -> None:
    args = _build_parser().parse_args([])

    assert args.database == DEFAULT_OBSERVER_DATABASE
    assert args.reader_token_file is None
    assert args.create_reader_token_file is None


def _raw_request(url: str, method: str, path: str = "/v1/runs"):
    """Send a method urllib will not, and return (status, headers, body)."""

    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("method", ["PUT", "OPTIONS", "PATCH", "TRACE", "WHATEVER"])
def test_unimplemented_methods_stay_inside_the_console_error_boundary(
    observer,
    method: str,
) -> None:
    """A method with no do_<METHOD> is answered before _dispatch ever runs.

    Without an explicit send_error, the stdlib replies with an HTML page that
    carries none of the console's hardening headers and none of its JSON error
    contract.  The status stays 501: the console implements these methods for
    no resource at all, which is what 501 means.
    """

    url, _ = observer
    status, headers, body = _raw_request(url, method)

    assert status == 501
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert json.loads(body)["error"]["code"] == "method_not_implemented"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]


def test_head_answers_exactly_as_the_get_it_stands_in_for(observer) -> None:
    """HEAD shares GET's routing and metadata; only the body is withheld."""

    url, _ = observer
    unauthenticated, headers, _body = _raw_request(url, "HEAD", "/v1/runs")
    assert unauthenticated == 401, "HEAD must route as GET, not fall through"
    assert headers["X-Frame-Options"] == "DENY"

    opener, jar = _login(url)
    del opener
    session = _session_cookie(jar)
    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request("HEAD", "/v1/runs", headers={"Cookie": f"{CONSOLE_COOKIE}={session}"})
        response = connection.getresponse()
        response.read()
        assert response.status == 200
        assert int(response.getheader("Content-Length")) > 0
    finally:
        connection.close()


def _raw_exchange(url: str, payload: bytes) -> bytes:
    """Speak to the socket directly; http.client hides framing defects."""

    origin = urllib.parse.urlsplit(url)
    connection = socket.create_connection((origin.hostname, origin.port), timeout=2)
    try:
        connection.sendall(payload)
        received = b""
        try:
            while chunk := connection.recv(4096):
                received += chunk
        except (TimeoutError, OSError):
            # A server that wrongly keeps the connection open never sends EOF.
            # Return what it did send so the assertion reports the real defect
            # rather than a timeout.
            pass
        return received
    finally:
        connection.close()


def _status_lines(raw: bytes) -> list[bytes]:
    # A smuggled response follows the previous body with no CRLF before it, so
    # splitting on CRLF would miss exactly the case this guards against.
    return [b"HTTP/1.1" + part for part in raw.split(b"HTTP/1.1")[1:]]


def test_an_error_answer_retires_the_connection_it_did_not_drain(observer) -> None:
    """An error answered without reading the body must not reuse the socket.

    The unread bytes would otherwise be parsed as the next request on the
    connection, so a body can smuggle a whole second request past the handler
    that rejected the first one.
    """

    url, _ = observer
    smuggled = b"GET /app.css HTTP/1.1\r\nHost: x\r\n\r\n"
    raw = _raw_exchange(
        url,
        b"WHATEVER /v1/runs HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: " + str(len(smuggled)).encode("ascii") + b"\r\n\r\n" + smuggled,
    )

    assert len(_status_lines(raw)) == 1, "the request body was executed as a second request"
    assert raw.startswith(b"HTTP/1.1 501 ")
    assert b"Connection: close" in raw


def test_a_rejected_credential_also_retires_its_undrained_connection(observer) -> None:
    """The same rule covers a routed error that never reads the body."""

    url, _ = observer
    smuggled = b"GET /app.css HTTP/1.1\r\nHost: x\r\n\r\n"
    raw = _raw_exchange(
        url,
        b"POST /v1/ingest/events HTTP/1.1\r\nHost: x\r\n"
        b"Authorization: Bearer " + b"z" * 32 + b"\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(smuggled)).encode("ascii") + b"\r\n\r\n" + smuggled,
    )

    assert len(_status_lines(raw)) == 1, "the request body was executed as a second request"
    assert raw.startswith(b"HTTP/1.1 401 ")


def test_head_sends_no_body_on_the_wire(observer) -> None:
    """Assert the socket, not http.client, which zeroes HEAD reads for you."""

    url, _ = observer
    raw = _raw_exchange(url, b"HEAD /v1/runs HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    head, _separator, body = raw.partition(b"\r\n\r\n")

    assert b"Content-Length: " in head
    assert body == b""


def test_a_failing_stream_ends_without_writing_a_status_into_it(observer) -> None:
    """Once the 200 is on the wire there is no status left to send.

    Letting a mid-stream failure reach the request boundary would append a
    JSON error envelope to the event stream, which no SSE client can parse.
    """

    url, server = observer
    _login(url)

    def explode(*args, **kwargs):
        raise sqlite3.OperationalError("injected mid-stream failure")

    server.store.events_after = explode

    origin = urllib.parse.urlsplit(url)
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    with opener.open(
        urllib.request.Request(
            f"{url}/v1/auth/session",
            data=json.dumps({"token": CONSOLE_TOKEN}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        ),
        timeout=2,
    ) as response:
        response.read()
    session = _session_cookie(jar)

    raw = _raw_exchange(
        f"http://{origin.hostname}:{origin.port}",
        b"GET /v1/stream?after=0 HTTP/1.1\r\nHost: x\r\n"
        b"Cookie: " + CONSOLE_COOKIE.encode("ascii") + b"=" + session.encode("ascii") + b"\r\n\r\n",
    )

    assert len(_status_lines(raw)) == 1, "an HTTP status was written into an open stream"
    assert raw.startswith(b"HTTP/1.1 200 ")
    assert b"text/event-stream" in raw
