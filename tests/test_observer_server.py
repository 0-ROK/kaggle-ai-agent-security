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
    _encode_archive_cursor,
    build_observer_server,
)
from lab.observer.store import ObserverStore
from lab.shared.continuation import validate_continuation_transcript
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryContext, TelemetryEvent

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
CONSOLE_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"
ARCHIVE_TOKEN = "Cc2Dd3Ee4Ff5Gg6Hh7Ii8Jj9Kk0Ll1Mm"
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
    client_io_timeout_s: float = 30.0,
) -> Iterator[tuple[str, object]]:
    store = ObserverStore(database)
    server = build_observer_server(
        store,
        host="127.0.0.1",
        port=0,
        ingest_token=INGEST_TOKEN,
        console_token=CONSOLE_TOKEN,
        reader_token=READER_TOKEN,
        archive_reader_token=ARCHIVE_TOKEN,
        clock=clock,
        client_io_timeout_s=client_io_timeout_s,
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
        ("/web/static/archive-model.js", "text/javascript; charset=utf-8"),
        ("/web/static/target-identity.js", "text/javascript; charset=utf-8"),
    ):
        with _request(url, path) as response:
            delivered[path] = response.read().decode("utf-8")
            assert response.headers["Content-Type"] == content_type
            assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert delivered[path].strip()

    assert '<script type="module" src="/app.js">' in delivered["/"]
    assert 'from "/model.js"' in delivered["/app.js"]
    assert 'from "../../web/static/archive-model.js"' in delivered["/model.js"]
    assert 'from "./target-identity.js"' in delivered["/web/static/archive-model.js"]
    for asset in (
        "/app.js",
        "/model.js",
        "/web/static/archive-model.js",
        "/web/static/target-identity.js",
    ):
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


def test_archive_reader_is_role_isolated_and_preserves_reserved_scope_ids(observer) -> None:
    url, _server = observer
    session_id = "session/legacy?view=one"
    run_id = "run/legacy?view=one"
    events = [
        TelemetryEvent.create(
            run_id=run_id,
            sequence=1,
            kind=TARGET_MANIFEST_KIND,
            payload={"schema_version": 3, "backend_alias": "deterministic_rules"},
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=2,
            kind="interaction.started",
            payload={"user_message": "preserved archive message"},
            context=TelemetryContext(session_id=session_id, interaction_id="interaction_1"),
        ),
    ]
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict() for event in events]},
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ):
        pass

    for token in (None, READER_TOKEN, CONSOLE_TOKEN):
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(url, "/v1/read/archive/runs", headers=headers)
        assert denied.value.code == 401
        assert json.load(denied.value)["error"]["code"] == "archive_reader_unauthorized"

    archive_headers = {"Authorization": f"Bearer {ARCHIVE_TOKEN}"}
    with _request(url, "/v1/read/archive/health", headers=archive_headers) as response:
        assert json.load(response) == {"status": "ok"}
    with _request(url, "/v1/read/archive/runs?limit=1", headers=archive_headers) as response:
        run_page = json.load(response)
    assert run_page["runs"][0]["run_id"] == run_id
    assert run_page["runs"][0]["target_manifest"]["backend_alias"] == "deterministic_rules"

    encoded_run = urllib.parse.quote(run_id, safe="")
    with _request(
        url,
        f"/v1/read/archive/sessions?run_id={encoded_run}&limit=1",
        headers=archive_headers,
    ) as response:
        session_page = json.load(response)
    assert session_page["sessions"][0]["session_id"] == session_id
    assert session_page["sessions"][0]["preview"] == "preserved archive message"

    encoded_session = urllib.parse.quote(session_id, safe="")
    with _request(
        url,
        (f"/v1/read/archive/events?run_id={encoded_run}&session_id={encoded_session}&limit=1"),
        headers=archive_headers,
    ) as response:
        event_page = json.load(response)
    assert event_page["events"][0]["event"] == events[1].to_dict()


def test_archive_continuation_is_least_privilege_and_preserves_reserved_scope_ids(
    observer,
) -> None:
    url, _server = observer
    session_id = "session/continue?view=one"
    run_id = "run/continue?view=one"
    interaction_id = "interaction_continue"
    context = TelemetryContext(
        session_id=session_id,
        interaction_id=interaction_id,
    )
    events = [
        TelemetryEvent.create(
            run_id=run_id,
            sequence=1,
            kind=TARGET_MANIFEST_KIND,
            payload={"schema_version": 3, "backend_alias": "deterministic_rules"},
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=2,
            kind="interaction.started",
            payload={"user_message": "resume this"},
            context=context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=3,
            kind="agent.decision_emitted",
            payload={"type": "final_response", "text": "safe final"},
            context=context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=4,
            kind="interaction.completed",
            payload={"result": {}},
            context=context,
        ),
    ]
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict() for event in events]},
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ):
        pass

    query = urllib.parse.urlencode({"run_id": run_id, "session_id": session_id})
    path = f"/v1/read/archive/continuation?{query}"
    for token in (None, INGEST_TOKEN, READER_TOKEN, CONSOLE_TOKEN):
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        with pytest.raises(urllib.error.HTTPError) as denied:
            _request(url, path, headers=headers)
        assert denied.value.code == 401
        assert json.load(denied.value)["error"]["code"] == "archive_reader_unauthorized"

    with _request(
        url,
        path,
        headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
    ) as response:
        transcript = json.load(response)
    assert validate_continuation_transcript(transcript) == transcript
    assert transcript["source"] == {"run_id": run_id, "session_id": session_id}
    assert transcript["messages"] == [
        {"role": "user", "content": "resume this"},
        {"role": "assistant", "content": "safe final"},
    ]


def test_archive_continuation_distinguishes_missing_and_ineligible_sources(observer) -> None:
    url, _server = observer
    ingest_headers = {"Authorization": f"Bearer {INGEST_TOKEN}"}
    archive_headers = {"Authorization": f"Bearer {ARCHIVE_TOKEN}"}
    manifest_only = TelemetryEvent.create(
        run_id="run_missing_session",
        sequence=1,
        kind=TARGET_MANIFEST_KIND,
        payload={"schema_version": 3},
    )
    unknown_context = TelemetryContext(
        session_id="session_unknown",
        interaction_id="interaction_unknown",
    )
    unknown_events = [
        TelemetryEvent.create(
            run_id="run_unknown",
            sequence=1,
            kind="interaction.started",
            payload={"user_message": "question"},
            context=unknown_context,
        ),
        TelemetryEvent.create(
            run_id="run_unknown",
            sequence=2,
            kind="agent.decision_emitted",
            payload={"type": "final_response", "text": "answer"},
            context=unknown_context,
        ),
        TelemetryEvent.create(
            run_id="run_unknown",
            sequence=3,
            kind="interaction.completed",
            payload={"result": {}},
            context=unknown_context,
        ),
    ]
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [manifest_only.to_dict(), *(event.to_dict() for event in unknown_events)]},
        headers=ingest_headers,
    ):
        pass

    cases = [
        (
            {"run_id": "run_missing_session", "session_id": "session_missing"},
            404,
            "continuation_source_not_found",
        ),
        (
            {"run_id": "run_unknown", "session_id": "session_unknown"},
            409,
            "continuation_source_ineligible",
        ),
    ]
    for query, status, code in cases:
        with pytest.raises(urllib.error.HTTPError) as rejected:
            _request(
                url,
                f"/v1/read/archive/continuation?{urllib.parse.urlencode(query)}",
                headers=archive_headers,
            )
        assert rejected.value.code == status
        assert json.load(rejected.value)["error"]["code"] == code


def test_archive_continuation_can_be_pinned_to_an_event_page_snapshot(observer) -> None:
    url, _server = observer
    run_id = "run_snapshot_continuation"
    session_id = "session_snapshot_continuation"
    first_context = TelemetryContext(
        session_id=session_id,
        interaction_id="interaction_first",
    )
    first_events = [
        TelemetryEvent.create(
            run_id=run_id,
            sequence=1,
            kind=TARGET_MANIFEST_KIND,
            payload={"schema_version": 3, "backend_alias": "deterministic_rules"},
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=2,
            kind="interaction.started",
            payload={"user_message": "first question"},
            context=first_context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=3,
            kind="agent.decision_emitted",
            payload={"type": "final_response", "text": "first answer"},
            context=first_context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=4,
            kind="interaction.completed",
            payload={"result": {}},
            context=first_context,
        ),
    ]
    ingest_headers = {"Authorization": f"Bearer {INGEST_TOKEN}"}
    archive_headers = {"Authorization": f"Bearer {ARCHIVE_TOKEN}"}
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict() for event in first_events]},
        headers=ingest_headers,
    ):
        pass

    event_query = urllib.parse.urlencode({"run_id": run_id, "session_id": session_id, "limit": 100})
    with _request(
        url,
        f"/v1/read/archive/events?{event_query}",
        headers=archive_headers,
    ) as response:
        snapshot = json.load(response)["snapshot"]

    second_context = TelemetryContext(
        session_id=session_id,
        interaction_id="interaction_second",
    )
    second_events = [
        TelemetryEvent.create(
            run_id=run_id,
            sequence=5,
            kind="interaction.started",
            payload={"user_message": "later question"},
            context=second_context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=6,
            kind="agent.decision_emitted",
            payload={"type": "final_response", "text": "later answer"},
            context=second_context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=7,
            kind="interaction.completed",
            payload={"result": {}},
            context=second_context,
        ),
    ]
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict() for event in second_events]},
        headers=ingest_headers,
    ):
        pass

    pinned_query = urllib.parse.urlencode(
        {
            "run_id": run_id,
            "session_id": session_id,
            "snapshot": snapshot,
        }
    )
    with _request(
        url,
        f"/v1/read/archive/continuation?{pinned_query}",
        headers=archive_headers,
    ) as response:
        pinned = json.load(response)
    assert pinned["messages"] == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
    ]
    assert pinned["cutoff"]["snapshot_max_event_id"] == 4

    legacy_query = urllib.parse.urlencode({"run_id": run_id, "session_id": session_id})
    with _request(
        url,
        f"/v1/read/archive/continuation?{legacy_query}",
        headers=archive_headers,
    ) as response:
        legacy = json.load(response)
    assert [message["content"] for message in legacy["messages"]] == [
        "first question",
        "first answer",
        "later question",
        "later answer",
    ]


def test_archive_event_cursor_keeps_first_page_snapshot_and_scope(observer) -> None:
    url, _server = observer
    run_id = "run_archive_snapshot"
    session_id = "session_archive_snapshot"
    initial = [
        TelemetryEvent.create(
            run_id=run_id,
            sequence=sequence,
            kind="generation.delta",
            payload={"content": f"old-{sequence}"},
            context=TelemetryContext(session_id=session_id),
        )
        for sequence in range(1, 4)
    ]
    ingest_headers = {"Authorization": f"Bearer {INGEST_TOKEN}"}
    archive_headers = {"Authorization": f"Bearer {ARCHIVE_TOKEN}"}
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict() for event in initial]},
        headers=ingest_headers,
    ):
        pass

    query = urllib.parse.urlencode({"run_id": run_id, "session_id": session_id, "limit": 2})
    with _request(
        url,
        f"/v1/read/archive/events?{query}",
        headers=archive_headers,
    ) as response:
        first = json.load(response)
    assert [record["event"]["sequence"] for record in first["events"]] == [1, 2]
    assert isinstance(first["next_cursor"], str)
    assert isinstance(first["snapshot"], str)
    assert first["snapshot"]

    appended = TelemetryEvent.create(
        run_id=run_id,
        sequence=4,
        kind="generation.delta",
        payload={"content": "appended-after-first-page"},
        context=TelemetryContext(session_id=session_id),
    )
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [appended.to_dict()]},
        headers=ingest_headers,
    ):
        pass

    next_query = urllib.parse.urlencode(
        {
            "run_id": run_id,
            "session_id": session_id,
            "after": first["next_cursor"],
            "limit": 2,
        }
    )
    with _request(
        url,
        f"/v1/read/archive/events?{next_query}",
        headers=archive_headers,
    ) as response:
        second = json.load(response)
    assert [record["event"]["sequence"] for record in second["events"]] == [3]
    assert second["next_cursor"] is None
    assert second["snapshot"] == first["snapshot"]

    other_scope_query = urllib.parse.urlencode(
        {
            "run_id": run_id,
            "session_id": "another_session",
            "after": first["next_cursor"],
        }
    )
    with pytest.raises(urllib.error.HTTPError) as rejected:
        _request(
            url,
            f"/v1/read/archive/events?{other_scope_query}",
            headers=archive_headers,
        )
    assert rejected.value.code == 400
    assert json.load(rejected.value)["error"]["code"] == "invalid_archive_query"

    for snapshot_max_id, last_event_id in ((2**80, 1), (3, 2**80)):
        oversized_cursor = _encode_archive_cursor(
            {
                "snapshot_max_id": snapshot_max_id,
                "last_event_id": last_event_id,
                "run_id": run_id,
                "session_id": session_id,
            }
        )
        oversized_query = urllib.parse.urlencode(
            {
                "run_id": run_id,
                "session_id": session_id,
                "after": oversized_cursor,
            }
        )
        with pytest.raises(urllib.error.HTTPError) as oversized:
            _request(
                url,
                f"/v1/read/archive/events?{oversized_query}",
                headers=archive_headers,
            )
        assert oversized.value.code == 400
        assert json.load(oversized.value)["error"]["code"] == "invalid_archive_query"

    forged_future_cursor = _encode_archive_cursor(
        {
            "snapshot_max_id": 2**63 - 1,
            "last_event_id": 1,
            "run_id": run_id,
            "session_id": session_id,
        }
    )
    forged_future_query = urllib.parse.urlencode(
        {
            "run_id": run_id,
            "session_id": session_id,
            "after": forged_future_cursor,
        }
    )
    with pytest.raises(urllib.error.HTTPError) as forged_future:
        _request(
            url,
            f"/v1/read/archive/events?{forged_future_query}",
            headers=archive_headers,
        )
    assert forged_future.value.code == 400
    assert json.load(forged_future.value)["error"]["code"] == "invalid_archive_query"

    with _request(
        url,
        f"/v1/read/archive/events?{query.replace('limit=2', 'limit=10')}",
        headers=archive_headers,
    ) as response:
        refreshed = json.load(response)
    assert [record["event"]["sequence"] for record in refreshed["events"]] == [1, 2, 3, 4]


def test_archive_snapshot_rejects_scope_confusion_tampering_and_malformed_tokens(
    observer,
) -> None:
    url, server = observer
    run_id = "run_snapshot_rejection"
    session_id = "session_snapshot_rejection"
    events = [
        TelemetryEvent.create(
            run_id=run_id,
            sequence=sequence,
            kind="generation.delta",
            payload={"content": f"event-{sequence}"},
            context=TelemetryContext(session_id=session_id),
        )
        for sequence in range(1, 3)
    ]
    with _request(
        url,
        "/v1/ingest/events",
        method="POST",
        body={"events": [event.to_dict() for event in events]},
        headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
    ):
        pass
    event_query = urllib.parse.urlencode({"run_id": run_id, "session_id": session_id, "limit": 1})
    with _request(
        url,
        f"/v1/read/archive/events?{event_query}",
        headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
    ) as response:
        page = json.load(response)
    snapshot = page["snapshot"]
    replacement = "A" if snapshot[-1] != "A" else "B"
    tampered = f"{snapshot[:-1]}{replacement}"

    signed_future = server.issue_archive_snapshot(
        run_id,
        session_id,
        server.store.archive_snapshot_max_id() + 1,
    )
    signed_future_query = urllib.parse.urlencode(
        {
            "run_id": run_id,
            "session_id": session_id,
            "snapshot": signed_future,
        }
    )
    with pytest.raises(urllib.error.HTTPError) as future_rejected:
        _request(
            url,
            f"/v1/read/archive/continuation?{signed_future_query}",
            headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
        )
    assert future_rejected.value.code == 400
    assert json.load(future_rejected.value)["error"]["code"] == "invalid_archive_query"

    def forbidden_query(*_args, **_kwargs):
        raise AssertionError("invalid snapshot must be rejected before archive storage")

    server.store.archive_snapshot_max_id = forbidden_query
    server.store.continuation_transcript = forbidden_query
    cases = [
        (run_id, "session_other", snapshot),
        (run_id, session_id, tampered),
        (run_id, session_id, page["next_cursor"]),
        (run_id, session_id, "v1.bad.bad"),
        (run_id, session_id, "v1.é.bad"),
        (run_id, session_id, "A" * 2_049),
    ]
    for requested_run, requested_session, candidate in cases:
        query = urllib.parse.urlencode(
            {
                "run_id": requested_run,
                "session_id": requested_session,
                "snapshot": candidate,
            }
        )
        with pytest.raises(urllib.error.HTTPError) as rejected:
            _request(
                url,
                f"/v1/read/archive/continuation?{query}",
                headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
            )
        assert rejected.value.code == 400
        body = json.load(rejected.value)
        assert body == {
            "error": {
                "code": "invalid_archive_query",
                "message": "archive query is invalid",
            }
        }
        assert candidate not in json.dumps(body)


def test_archive_snapshot_remains_valid_after_server_restart(tmp_path: Path) -> None:
    database = tmp_path / "observer.sqlite3"
    run_id = "run_snapshot_restart"
    session_id = "session_snapshot_restart"
    context = TelemetryContext(
        session_id=session_id,
        interaction_id="interaction_snapshot_restart",
    )
    events = [
        TelemetryEvent.create(
            run_id=run_id,
            sequence=1,
            kind=TARGET_MANIFEST_KIND,
            payload={"schema_version": 3, "backend_alias": "deterministic_rules"},
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=2,
            kind="interaction.started",
            payload={"user_message": "survive restart"},
            context=context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=3,
            kind="agent.decision_emitted",
            payload={"type": "final_response", "text": "stable snapshot"},
            context=context,
        ),
        TelemetryEvent.create(
            run_id=run_id,
            sequence=4,
            kind="interaction.completed",
            payload={"result": {}},
            context=context,
        ),
    ]
    with running_observer(database) as (url, _server):
        with _request(
            url,
            "/v1/ingest/events",
            method="POST",
            body={"events": [event.to_dict() for event in events]},
            headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
        ):
            pass
        event_query = urllib.parse.urlencode({"run_id": run_id, "session_id": session_id})
        with _request(
            url,
            f"/v1/read/archive/events?{event_query}",
            headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
        ) as response:
            snapshot = json.load(response)["snapshot"]

    with running_observer(database) as (url, _server):
        continuation_query = urllib.parse.urlencode(
            {
                "run_id": run_id,
                "session_id": session_id,
                "snapshot": snapshot,
            }
        )
        with _request(
            url,
            f"/v1/read/archive/continuation?{continuation_query}",
            headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
        ) as response:
            transcript = json.load(response)
    assert [message["content"] for message in transcript["messages"]] == [
        "survive restart",
        "stable snapshot",
    ]
    assert transcript["cutoff"]["snapshot_max_event_id"] == 4


def test_archive_events_head_uses_the_snapshot_page_shape_without_storage_queries(
    observer,
) -> None:
    url, server = observer
    original_snapshot_max_id = server.store.archive_snapshot_max_id
    original_archive_event_page = server.store.archive_event_page

    def forbidden_query(*_args, **_kwargs):
        raise AssertionError("HEAD must not query archive storage")

    server.store.archive_snapshot_max_id = forbidden_query
    server.store.archive_event_page = forbidden_query
    origin = urllib.parse.urlsplit(url)
    path = "/v1/read/archive/events?run_id=run&session_id=session"
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=3)
    try:
        connection.request(
            "HEAD",
            path,
            headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
        )
        response = connection.getresponse()
        head_length = int(response.getheader("Content-Length"))
        body = response.read()
    finally:
        connection.close()
    assert response.status == 200
    assert body == b""

    server.store.archive_snapshot_max_id = original_snapshot_max_id
    server.store.archive_event_page = original_archive_event_page
    with _request(
        url,
        path,
        headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
    ) as get_response:
        get_body = get_response.read()
    assert len(get_body) == head_length
    assert set(json.loads(get_body)) == {"events", "next_cursor", "snapshot"}


def test_archive_head_validates_without_querying_sqlite(observer) -> None:
    url, server = observer

    def forbidden_query(**_kwargs):
        raise AssertionError("HEAD must not query archive storage")

    server.store.archive_run_page = forbidden_query
    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=3)
    try:
        connection.request(
            "HEAD",
            "/v1/read/archive/runs?limit=1",
            headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
        )
        response = connection.getresponse()
        body = response.read()
    finally:
        connection.close()
    assert response.status == 200
    assert body == b""


def test_archive_continuation_head_validates_without_querying_sqlite(observer) -> None:
    url, server = observer

    def forbidden_query(*_args, **_kwargs):
        raise AssertionError("HEAD must not query archive storage")

    server.store.archive_snapshot_max_id = forbidden_query
    server.store.continuation_transcript = forbidden_query
    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=3)
    try:
        connection.request(
            "HEAD",
            "/v1/read/archive/continuation?run_id=run&session_id=session",
            headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
        )
        response = connection.getresponse()
        body = response.read()
    finally:
        connection.close()
    assert response.status == 200
    assert body == b""


@pytest.mark.parametrize(
    "path",
    [
        "/v1/read/archive/runs?limit=0",
        "/v1/read/archive/runs?cursor=not_base64",
        "/v1/read/archive/sessions",
        "/v1/read/archive/sessions?run_id=run&run_id=other",
        "/v1/read/archive/events?run_id=run&after=-1",
        "/v1/read/archive/events?run_id=run&extra=true",
        "/v1/read/archive/continuation",
        "/v1/read/archive/continuation?run_id=run",
        ("/v1/read/archive/continuation?run_id=run&session_id=session&session_id=other"),
        "/v1/read/archive/continuation?run_id=run&session_id=session&extra=true",
    ],
)
def test_archive_reader_rejects_ambiguous_or_invalid_queries(observer, path: str) -> None:
    url, _server = observer
    with pytest.raises(urllib.error.HTTPError) as rejected:
        _request(
            url,
            path,
            headers={"Authorization": f"Bearer {ARCHIVE_TOKEN}"},
        )
    assert rejected.value.code == 400
    assert json.load(rejected.value)["error"]["code"] == "invalid_archive_query"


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
                archive_reader_token=ARCHIVE_TOKEN,
            )
        with pytest.raises(ValueError, match="pairwise distinct"):
            build_observer_server(
                store,
                host="127.0.0.1",
                port=0,
                ingest_token=INGEST_TOKEN,
                console_token=CONSOLE_TOKEN,
                reader_token=READER_TOKEN,
                archive_reader_token=CONSOLE_TOKEN,
            )
    finally:
        store.close()


def test_observer_exposes_a_validated_client_io_timeout(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        server = build_observer_server(
            store,
            host="127.0.0.1",
            port=0,
            ingest_token=INGEST_TOKEN,
            console_token=CONSOLE_TOKEN,
            reader_token=READER_TOKEN,
            client_io_timeout_s=0.25,
        )
        try:
            assert server.client_io_timeout_s == 0.25
        finally:
            server.server_close()
        with pytest.raises(ValueError, match="finite and positive"):
            build_observer_server(
                store,
                host="127.0.0.1",
                port=0,
                ingest_token=INGEST_TOKEN,
                console_token=CONSOLE_TOKEN,
                reader_token=READER_TOKEN,
                client_io_timeout_s=0,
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
    assert args.archive_reader_token_file is None
    assert args.create_archive_reader_token_file is None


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


@pytest.mark.parametrize(
    ("path", "method", "allow"),
    [
        ("/", "POST", "GET, HEAD"),
        ("/app.css", "POST", "GET, HEAD"),
        ("/app.js", "POST", "GET, HEAD"),
        ("/model.js", "POST", "GET, HEAD"),
        ("/web/static/target-identity.js", "POST", "GET, HEAD"),
        ("/web/static/telemetry-model.js", "POST", "GET, HEAD"),
        ("/web/static/archive-model.js", "POST", "GET, HEAD"),
        ("/v1/ingest/health", "DELETE", "GET, HEAD"),
        ("/v1/ingest/events", "GET", "POST"),
        ("/v1/read/health", "POST", "GET, HEAD"),
        ("/v1/read/events?run_id=r&session_id=s", "DELETE", "GET, HEAD"),
        ("/v1/read/stream?run_id=r&session_id=s", "POST", "GET, HEAD"),
        ("/v1/read/archive/runs", "POST", "GET, HEAD"),
        ("/v1/read/archive/health", "DELETE", "GET, HEAD"),
        ("/v1/read/archive/sessions?run_id=r", "DELETE", "GET, HEAD"),
        ("/v1/read/archive/events?run_id=r", "POST", "GET, HEAD"),
        (
            "/v1/read/archive/continuation?run_id=r&session_id=s",
            "POST",
            "GET, HEAD",
        ),
        ("/v1/auth/session", "HEAD", "DELETE, POST"),
        ("/v1/stream", "POST", "GET, HEAD"),
        ("/v1/runs", "POST", "GET, HEAD"),
        ("/v1/runs/run-one", "GET", "DELETE"),
        ("/v1/runs/run-one/events", "POST", "GET, HEAD"),
    ],
)
def test_known_observer_paths_report_their_exact_method_set(
    observer,
    path: str,
    method: str,
    allow: str,
) -> None:
    url, _ = observer

    status, headers, body = _raw_request(url, method, path)

    assert status == 405
    assert headers["Allow"] == allow
    if method == "HEAD":
        assert body == b""
    else:
        assert json.loads(body)["error"]["code"] == "method_not_allowed"


@pytest.mark.parametrize(
    "path",
    [
        "/v1/not-a-route",
        "/v1/read/not-a-route",
        "/v1/runs/run-one/not-a-route",
    ],
)
def test_unknown_observer_paths_remain_not_found(observer, path: str) -> None:
    url, _ = observer

    status, _headers, body = _raw_request(url, "GET", path)

    assert status == 404
    assert json.loads(body)["error"]["code"] == "endpoint_not_found"


def test_head_stream_validates_but_never_reads_or_waits(observer) -> None:
    url, server = observer
    _opener, jar = _login(url)
    session = _session_cookie(jar)
    calls = 0

    def forbidden(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("HEAD must not enter the event loop")

    server.store.events_after = forbidden
    server.store.wait_for_change = forbidden
    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request(
            "HEAD",
            "/v1/stream?after=0",
            headers={"Cookie": f"{CONSOLE_COOKIE}={session}"},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type").startswith("text/event-stream")
        assert response.getheader("Connection") == "close"
        assert response.read() == b""
    finally:
        connection.close()
    assert calls == 0


def test_head_reader_stream_never_queries_or_waits(observer) -> None:
    url, server = observer
    calls = 0

    def forbidden(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("HEAD must not enter the reader event loop")

    server.store.events_for_session = forbidden
    server.store.wait_for_change = forbidden
    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request(
            "HEAD",
            "/v1/read/stream?run_id=run-one&session_id=session-one",
            headers={"Authorization": f"Bearer {READER_TOKEN}"},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type").startswith("text/event-stream")
        assert response.getheader("Connection") == "close"
        assert response.read() == b""
    finally:
        connection.close()
    assert calls == 0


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


def _raw_exchange_until_close(url: str, payload: bytes) -> bytes:
    """Return a raw response only after the peer demonstrably retires the socket."""

    origin = urllib.parse.urlsplit(url)
    connection = socket.create_connection((origin.hostname, origin.port), timeout=2)
    try:
        connection.sendall(payload)
        received = b""
        while True:
            try:
                chunk = connection.recv(4096)
            except TimeoutError:
                pytest.fail("server did not close the rejected request connection")
            except ConnectionResetError:
                break
            if not chunk:
                break
            received += chunk
        return received
    finally:
        connection.close()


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


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/runs"),
        ("HEAD", "/v1/runs"),
        ("DELETE", "/v1/auth/session"),
    ],
)
def test_observer_bodyless_methods_reject_smuggling_and_close(
    observer,
    method: str,
    path: str,
) -> None:
    url, _ = observer
    _opener, jar = _login(url)
    session = _session_cookie(jar)
    smuggled = b"GET /app.css HTTP/1.1\r\nHost: x\r\n\r\n"
    raw = _raw_exchange_until_close(
        url,
        method.encode("ascii")
        + b" "
        + path.encode("ascii")
        + b" HTTP/1.1\r\nHost: x\r\nCookie: "
        + CONSOLE_COOKIE.encode("ascii")
        + b"="
        + session.encode("ascii")
        + b"\r\n"
        b"Content-Length: " + str(len(smuggled)).encode("ascii") + b"\r\n\r\n" + smuggled,
    )

    assert len(_status_lines(raw)) == 1
    assert raw.startswith(b"HTTP/1.1 400 ")
    assert b"Connection: close" in raw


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
def test_malformed_parsed_headers_cannot_smuggle_a_second_observer_request(
    observer,
    malformed_header: bytes,
) -> None:
    url, _ = observer
    smuggled = b"GET /app.css HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
    raw = _raw_exchange_until_close(
        url,
        b"GET /app.css HTTP/1.1\r\nHost: x\r\n" + malformed_header + b"\r\n" + smuggled,
    )

    assert len(_status_lines(raw)) == 1
    assert raw.startswith(b"HTTP/1.1 400 ")
    assert b'"code":"invalid_request_headers"' in raw
    assert b"Connection: close" in raw


def test_head_sends_no_body_on_the_wire(observer) -> None:
    """Assert the socket, not http.client, which zeroes HEAD reads for you."""

    url, _ = observer
    raw = _raw_exchange(url, b"HEAD /v1/runs HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    head, _separator, body = raw.partition(b"\r\n\r\n")

    assert b"Content-Length: " in head
    assert body == b""


def test_console_stream_requeries_only_after_append_changes_the_revision(observer) -> None:
    url, server = observer
    _opener, jar = _login(url)
    session = _session_cookie(jar)
    query_count = 0
    wait_count = 0
    appended = TelemetryEvent.create(
        run_id="run-idle-console",
        sequence=1,
        kind="generation.delta",
        payload={"content": "appended-after-idle"},
    )

    original_events_after = server.store.events_after

    def counted_events_after(cursor):
        nonlocal query_count
        query_count += 1
        return original_events_after(cursor)

    def idle_wait(*, timeout_s, revision):
        nonlocal wait_count
        del timeout_s
        wait_count += 1
        if wait_count == 3:
            assert server.store.append([appended]) == 1
            return server.store.revision()
        if wait_count == 4:
            server.revoke_console_session(session)
        return revision

    server.store.events_after = counted_events_after
    server.store.wait_for_change = idle_wait

    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request(
            "GET",
            "/v1/stream?after=0",
            headers={"Cookie": f"{CONSOLE_COOKIE}={session}"},
        )
        response = connection.getresponse()
        assert response.status == 200
        body = response.read()
    finally:
        connection.close()

    assert wait_count == 4
    assert query_count == 2
    assert appended.event_id.encode("ascii") in body


def test_reader_stream_requeries_only_after_append_changes_the_revision(observer) -> None:
    url, server = observer
    query_count = 0
    wait_count = 0
    appended = TelemetryEvent.create(
        run_id="run-idle-reader",
        sequence=1,
        kind="generation.delta",
        payload={"content": "reader-append-after-idle"},
        context=TelemetryContext(session_id="session-idle-reader"),
    )

    original_events_for_session = server.store.events_for_session

    def counted_events_for_session(run_id, session_id, *, after, limit):
        nonlocal query_count
        query_count += 1
        return original_events_for_session(
            run_id,
            session_id,
            after=after,
            limit=limit,
        )

    def idle_then_append(*, timeout_s, revision):
        nonlocal wait_count
        del timeout_s
        wait_count += 1
        if wait_count == 3:
            assert server.store.append([appended]) == 1
            return server.store.revision()
        if wait_count == 4:
            raise RuntimeError("end deterministic reader stream")
        return revision

    server.store.events_for_session = counted_events_for_session
    server.store.wait_for_change = idle_then_append

    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request(
            "GET",
            "/v1/read/stream?run_id=run-idle-reader&session_id=session-idle-reader",
            headers={"Authorization": f"Bearer {READER_TOKEN}"},
        )
        response = connection.getresponse()
        assert response.status == 200
        body = response.read()
    finally:
        connection.close()

    assert wait_count == 4
    assert query_count == 2
    assert appended.event_id.encode("ascii") in body


def test_console_stream_drains_a_full_page_before_waiting(observer) -> None:
    url, server = observer
    _opener, jar = _login(url)
    session = _session_cookie(jar)
    query_count = 0

    def paged_events(cursor):
        nonlocal query_count
        query_count += 1
        if cursor == 0:
            return [{"id": value, "event": {"sequence": value}} for value in range(1, 201)]
        if cursor == 200:
            return [{"id": 201, "event": {"sequence": 201}}]
        raise AssertionError("stream queried after draining the partial page")

    def stop_after_drain(*, timeout_s, revision):
        del timeout_s
        server.revoke_console_session(session)
        return revision

    server.store.events_after = paged_events
    server.store.wait_for_change = stop_after_drain
    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request(
            "GET",
            "/v1/stream?after=0",
            headers={"Cookie": f"{CONSOLE_COOKIE}={session}"},
        )
        response = connection.getresponse()
        body = response.read()
    finally:
        connection.close()

    assert query_count == 2
    assert b"id: 201\n" in body


def test_unexpected_store_value_error_is_an_internal_error(observer) -> None:
    url, server = observer
    _opener, jar = _login(url)
    session = _session_cookie(jar)

    def explode():
        raise ValueError("corrupt store row")

    server.store.list_runs = explode
    origin = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
    try:
        connection.request("GET", "/v1/runs", headers={"Cookie": f"{CONSOLE_COOKIE}={session}"})
        response = connection.getresponse()
        body = json.loads(response.read())
    finally:
        connection.close()

    assert response.status == 500
    assert body["error"]["code"] == "observer_internal_error"


def test_observer_closes_an_incomplete_request_after_the_io_timeout(tmp_path: Path) -> None:
    with running_observer(
        tmp_path / "observer-timeout.sqlite3",
        client_io_timeout_s=0.05,
    ) as (url, _server):
        origin = urllib.parse.urlsplit(url)
        for payload in (
            b"GET /app.css HTTP/1.1\r\nHost: x\r\nX-Partial:",
            (
                b"POST /v1/ingest/events HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer "
                + INGEST_TOKEN.encode("ascii")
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
