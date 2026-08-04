from __future__ import annotations

import contextlib
import io
import json
import threading
import urllib.error
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lab.client.observer import ObserverArchiveClient, ObserverReaderClient, ObserverReaderError
from lab.observer.server import build_observer_server
from lab.observer.store import ObserverStore
from lab.shared.continuation import seal_continuation_transcript
from lab.telemetry import TelemetryContext, TelemetryEvent

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
CONSOLE_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"
ARCHIVE_SNAPSHOT = f"v1.e30.{'A' * 43}"


@contextlib.contextmanager
def running_observer(database: Path) -> Iterator[tuple[str, ObserverStore]]:
    store = ObserverStore(database)
    server = build_observer_server(
        store,
        host="127.0.0.1",
        port=0,
        ingest_token=INGEST_TOKEN,
        reader_token=READER_TOKEN,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", store
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        store.close()


def _event(sequence: int, content: str, *, session_id: str = "session_123") -> TelemetryEvent:
    return TelemetryEvent.create(
        run_id="run_123",
        sequence=sequence,
        kind="generation.delta",
        payload={"content": content},
        context=TelemetryContext(session_id=session_id),
    )


class _StaticSseResponse:
    def __init__(self, body: bytes) -> None:
        self.headers = {"Content-Type": "text/event-stream"}
        self._body = io.BytesIO(body)

    def __enter__(self) -> _StaticSseResponse:
        return self

    def __exit__(self, *args) -> None:  # noqa: ANN002
        del args

    def readline(self, limit: int) -> bytes:
        return self._body.readline(limit)


class _StaticSseOpener:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def open(self, request, timeout) -> _StaticSseResponse:  # noqa: ANN001
        del request, timeout
        return _StaticSseResponse(self._body)


def _sse_record(record_id: int, event: TelemetryEvent) -> bytes:
    record = {"id": record_id, "event": event.to_dict()}
    data = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    return f"id: {record_id}\nevent: telemetry\ndata: {data}\n\n".encode()


def _caught_up(cursor: int) -> bytes:
    return f'event: caught-up\ndata: {{"cursor":{cursor}}}\n\n'.encode()


def test_reader_client_health_and_reconnect_stream(tmp_path: Path, monkeypatch) -> None:
    # A proxy in the ambient process must not receive the reader credential.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    with running_observer(tmp_path / "observer.sqlite3") as (url, store):
        first = _event(1, "first")
        hidden = _event(2, "hidden", session_id="session_other")
        second = _event(3, "second")
        store.append([first, hidden, second])
        client = ObserverReaderClient(url, READER_TOKEN)

        assert client.health() == {"status": "ok"}
        stream = client.stream(
            "run_123",
            "session_123",
            after=0,
            last_event_id=1,
        )
        try:
            streamed = next(stream)
        finally:
            stream.close()
        assert streamed["event"] == second.to_dict()
        assert streamed["id"] > 1


def test_reader_client_deduplicates_replay_and_advances_from_reconnect_cursor() -> None:
    client = ObserverReaderClient("http://127.0.0.1:8766", READER_TOKEN)
    replay = _event(103, "replay")
    next_events = [_event(104, "next"), _event(105, "latest")]
    client._opener = _StaticSseOpener(  # type: ignore[assignment]
        _sse_record(103, replay)
        + _sse_record(104, next_events[0])
        + _sse_record(105, next_events[1])
        + _caught_up(105)
    )
    caught_up: list[int] = []

    streamed = list(
        client.stream(
            "run_123",
            "session_123",
            after=103,
            caught_up=caught_up.append,
        )
    )

    assert [record["id"] for record in streamed] == [104, 105]
    assert [record["event"] for record in streamed] == [event.to_dict() for event in next_events]
    assert caught_up == [105]


def test_reader_reconnect_at_103_streams_events_appended_after_caught_up(tmp_path: Path) -> None:
    with running_observer(tmp_path / "observer.sqlite3") as (url, store):
        store.append([_event(sequence, f"seed-{sequence}") for sequence in range(1, 104)])
        caught_up_seen = threading.Event()
        caught_up_cursors: list[int] = []
        streamed: list[dict] = []
        client = ObserverReaderClient(url, READER_TOKEN, timeout_s=2)

        def mark_caught_up(cursor: int) -> None:
            caught_up_cursors.append(cursor)
            caught_up_seen.set()

        stream = client.stream(
            "run_123",
            "session_123",
            after=103,
            caught_up=mark_caught_up,
        )

        def read_appended_events() -> None:
            streamed.extend([next(stream), next(stream)])

        worker = threading.Thread(target=read_appended_events, daemon=True)
        worker.start()
        assert caught_up_seen.wait(timeout=2)
        store.append([_event(104, "next"), _event(105, "latest")])
        worker.join(timeout=2)
        stream.close()

        assert not worker.is_alive()
        assert caught_up_cursors == [103]
        assert [record["id"] for record in streamed] == [104, 105]


def test_reader_client_rejects_regressed_stream_cursor() -> None:
    client = ObserverReaderClient("http://127.0.0.1:8766", READER_TOKEN)
    client._opener = _StaticSseOpener(  # type: ignore[assignment]
        _sse_record(104, _event(104, "next")) + _sse_record(102, _event(102, "regressed"))
    )
    stream = client.stream("run_123", "session_123", after=103)

    assert next(stream)["id"] == 104
    with pytest.raises(ObserverReaderError, match="regressed cursor") as rejected:
        next(stream)

    assert rejected.value.status == 502
    assert rejected.value.code == "invalid_observer_response"


def test_reader_client_validates_scope_before_deduplicating_equal_cursor() -> None:
    client = ObserverReaderClient("http://127.0.0.1:8766", READER_TOKEN)
    client._opener = _StaticSseOpener(  # type: ignore[assignment]
        _sse_record(103, _event(103, "wrong scope", session_id="session_other"))
    )

    with pytest.raises(ObserverReaderError, match="outside the requested scope") as rejected:
        next(client.stream("run_123", "session_123", after=103))

    assert rejected.value.status == 502
    assert rejected.value.code == "invalid_observer_response"


def test_reader_heartbeat_keeps_quiet_stream_observable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr("lab.observer.server._STREAM_HEARTBEAT_S", 0.01)
    with running_observer(tmp_path / "observer.sqlite3") as (url, store):
        heartbeat_seen = threading.Event()
        streamed: list[dict] = []
        client = ObserverReaderClient(url, READER_TOKEN, timeout_s=2)
        stream = client.stream(
            "run_123",
            "session_123",
            heartbeat=heartbeat_seen.set,
        )

        worker = threading.Thread(target=lambda: streamed.append(next(stream)), daemon=True)
        worker.start()
        assert heartbeat_seen.wait(timeout=2)
        event = _event(1, "after-heartbeat")
        store.append([event])
        worker.join(timeout=2)
        stream.close()

        assert not worker.is_alive()
        assert streamed[0]["event"] == event.to_dict()


def test_reader_caught_up_callback_precedes_new_live_events(
    tmp_path: Path,
) -> None:
    with running_observer(tmp_path / "observer.sqlite3") as (url, store):
        caught_up_seen = threading.Event()
        caught_up_cursors: list[int] = []
        streamed: list[dict] = []
        client = ObserverReaderClient(url, READER_TOKEN, timeout_s=2)

        def mark_caught_up(cursor: int) -> None:
            caught_up_cursors.append(cursor)
            caught_up_seen.set()

        stream = client.stream(
            "run_123",
            "session_123",
            caught_up=mark_caught_up,
        )
        worker = threading.Thread(target=lambda: streamed.append(next(stream)), daemon=True)
        worker.start()
        assert caught_up_seen.wait(timeout=2)
        event = _event(1, "after-caught-up")
        store.append([event])
        worker.join(timeout=2)
        stream.close()

        assert not worker.is_alive()
        assert caught_up_cursors == [0]
        assert streamed[0]["event"] == event.to_dict()


def test_reader_rejects_non_callable_caught_up_callback() -> None:
    client = ObserverReaderClient("http://127.0.0.1:8766", READER_TOKEN)
    with pytest.raises(TypeError, match="caught_up must be callable"):
        client.stream("run_123", "session_123", caught_up=False)  # type: ignore[arg-type]


def test_reader_client_preserves_structured_observer_errors(tmp_path: Path) -> None:
    with running_observer(tmp_path / "observer.sqlite3") as (url, _):
        client = ObserverReaderClient(url, CONSOLE_TOKEN)

        with pytest.raises(ObserverReaderError) as denied:
            client.health()

    assert denied.value.status == 401
    assert denied.value.code == "reader_unauthorized"
    assert denied.value.message == "reader authentication is required"


@pytest.mark.parametrize(
    "url",
    [
        "",
        " http://127.0.0.1:8766",
        "ftp://127.0.0.1:8766",
        "http://reader:secret@127.0.0.1:8766",
        "http://@127.0.0.1:8766",
        "http://127.0.0.1:not-a-port",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:8766/path",
        "http://127.0.0.1:8766?query=true",
        "http://example.com:8766",
    ],
)
def test_reader_client_accepts_only_explicit_loopback_service_urls(url: str) -> None:
    with pytest.raises(ValueError):
        ObserverReaderClient(url, READER_TOKEN)


def test_reader_client_maps_a_urllib_wrapped_timeout_to_504() -> None:
    client = ObserverReaderClient("http://127.0.0.1:8766", READER_TOKEN)

    class TimeoutOpener:
        def open(self, request, timeout):  # noqa: ANN001
            del request, timeout
            raise urllib.error.URLError(TimeoutError())

    client._opener = TimeoutOpener()
    with pytest.raises(ObserverReaderError) as exc_info:
        client.health()

    assert exc_info.value.status == 504
    assert exc_info.value.code == "observer_timeout"


def test_reader_client_rejects_redirect_without_forwarding_token() -> None:
    sink_requests: list[str | None] = []

    class SinkHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            sink_requests.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "15")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, format, *args) -> None:  # noqa: ANN001
            del format, args

    sink = ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler)
    sink_thread = threading.Thread(target=sink.serve_forever, daemon=True)
    sink_thread.start()
    sink_host, sink_port = sink.server_address[:2]

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            destination = f"http://{sink_host}:{sink_port}/v1/read/health"
            self.send_response(302)
            self.send_header("Location", destination)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format, *args) -> None:  # noqa: ANN001
            del format, args

    redirect = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
    redirect_thread.start()
    redirect_host, redirect_port = redirect.server_address[:2]
    try:
        client = ObserverReaderClient(
            f"http://{redirect_host}:{redirect_port}",
            READER_TOKEN,
        )
        with pytest.raises(ObserverReaderError) as rejected:
            client.health()
        assert rejected.value.code == "invalid_observer_error"
        assert sink_requests == []
    finally:
        redirect.shutdown()
        redirect.server_close()
        redirect_thread.join(timeout=2)
        sink.shutdown()
        sink.server_close()
        sink_thread.join(timeout=2)


def test_archive_client_validates_bounded_catalog_and_session_event_pages() -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    requested: list[str] = []
    responses = iter(
        (
            {
                "runs": [
                    {
                        "run_id": "run/legacy?value",
                        "event_count": 3,
                        "first_occurred_at": "2026-01-01T00:00:00+00:00",
                        "last_occurred_at": "2026-01-01T00:00:01+00:00",
                        "target_manifest": None,
                        "first_event_id": 1,
                        "last_event_id": 3,
                        "first_sequence": 1,
                        "last_sequence": 3,
                        "session_count": 1,
                        "dropped_event_count": 0,
                        "completeness": "unknown",
                    }
                ],
                "next_cursor": "opaque_next",
            },
            {
                "sessions": [
                    {
                        "session_id": "session/legacy",
                        "event_count": 2,
                        "interaction_count": 1,
                        "first_sequence": 2,
                        "last_sequence": 3,
                        "first_occurred_at": "2026-01-01T00:00:00+00:00",
                        "last_occurred_at": "2026-01-01T00:00:01+00:00",
                        "preview": "hello",
                    }
                ],
                "next_cursor": None,
            },
            {
                "events": [],
                "next_cursor": None,
                "snapshot": ARCHIVE_SNAPSHOT,
                "snapshot_cursor": 23,
            },
        )
    )

    def request(path: str):
        requested.append(path)
        return next(responses)

    client._request_json = request  # type: ignore[method-assign]
    assert client.runs(limit=1)["next_cursor"] == "opaque_next"
    assert client.sessions("run/legacy?value", limit=1)["sessions"][0]["preview"] == "hello"
    assert client.archive_events(
        "run/legacy?value",
        session_id="session/legacy",
    ) == {
        "events": [],
        "next_cursor": None,
        "snapshot": ARCHIVE_SNAPSHOT,
        "snapshot_cursor": 23,
    }
    assert "run_id=run%2Flegacy%3Fvalue" in requested[1]
    assert "session_id=session%2Flegacy" in requested[2]


def test_archive_client_binds_numeric_event_cursors_to_one_snapshot() -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    event = _event(2, "preserved")
    requested: list[str] = []
    responses = iter(
        (
            {
                "events": [{"id": 7, "event": event.to_dict()}],
                "next_cursor": 7,
                "snapshot": ARCHIVE_SNAPSHOT,
                "snapshot_cursor": 20,
            },
            {
                "events": [{"id": 8, "event": _event(3, "next").to_dict()}],
                "next_cursor": None,
                "snapshot": ARCHIVE_SNAPSHOT,
                "snapshot_cursor": 20,
            },
        )
    )

    def request(path: str):
        requested.append(path)
        return next(responses)

    client._request_json = request  # type: ignore[method-assign]
    first_page = client.archive_events(
        "run_123",
        session_id="session_123",
        limit=1,
    )
    assert first_page["next_cursor"] == 7
    assert first_page["snapshot"] == ARCHIVE_SNAPSHOT
    assert first_page["snapshot_cursor"] == 20
    assert "after=0" in requested[0]
    assert "snapshot=" not in requested[0]

    next_page = client.archive_events(
        "run_123",
        session_id="session_123",
        snapshot=ARCHIVE_SNAPSHOT,
        after=7,
        limit=1,
    )
    assert next_page["next_cursor"] is None
    assert next_page["snapshot"] == ARCHIVE_SNAPSHOT
    assert next_page["snapshot_cursor"] == 20
    assert "after=7" in requested[1]
    assert f"snapshot={ARCHIVE_SNAPSHOT}" in requested[1]


@pytest.mark.parametrize(
    "values",
    [
        {"after": 1},
        {"snapshot": ARCHIVE_SNAPSHOT},
        {"after": "opaque-cursor"},
    ],
)
def test_archive_client_rejects_unbound_or_legacy_event_cursors(values: dict) -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    client._request_json = lambda path: pytest.fail(  # type: ignore[method-assign]
        f"invalid archive cursor reached transport: {path}"
    )

    with pytest.raises(ValueError):
        client.archive_events("run_123", session_id="session_123", **values)


def test_archive_client_rejects_snapshot_substitution_between_pages() -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    other_snapshot = f"v1.e30.B{'A' * 42}"
    client._request_json = lambda path: {  # type: ignore[method-assign]
        "events": [],
        "next_cursor": None,
        "snapshot": other_snapshot,
        "snapshot_cursor": 20,
    }

    with pytest.raises(ObserverReaderError, match="changed the requested snapshot"):
        client.archive_events(
            "run_123",
            session_id="session_123",
            snapshot=ARCHIVE_SNAPSHOT,
            after=7,
        )


@pytest.mark.parametrize(
    "response",
    [
        {"events": [], "next_cursor": None},
        {
            "events": [],
            "next_cursor": None,
            "snapshot": ARCHIVE_SNAPSHOT,
            "extra": True,
        },
        {"events": [], "next_cursor": None, "snapshot": None},
        {"events": [], "next_cursor": None, "snapshot": ""},
        {"events": [], "next_cursor": None, "snapshot": "v2.e30." + ("A" * 43)},
        {"events": [], "next_cursor": None, "snapshot": "v1.e30=." + ("A" * 43)},
        {"events": [], "next_cursor": None, "snapshot": "v1.e30.short"},
        {"events": [], "next_cursor": None, "snapshot": "v1.é." + ("A" * 43)},
        {"events": [], "next_cursor": None, "snapshot": "A" * 2_049},
        {
            "events": [],
            "next_cursor": None,
            "snapshot": ARCHIVE_SNAPSHOT,
            "snapshot_cursor": None,
        },
        {
            "events": [],
            "next_cursor": None,
            "snapshot": ARCHIVE_SNAPSHOT,
            "snapshot_cursor": True,
        },
        {
            "events": [],
            "next_cursor": None,
            "snapshot": ARCHIVE_SNAPSHOT,
            "snapshot_cursor": -1,
        },
        {
            "events": [],
            "next_cursor": None,
            "snapshot": ARCHIVE_SNAPSHOT,
            "snapshot_cursor": 2**63,
        },
        {
            "events": [{"id": 2, "event": _event(1, "outside-snapshot").to_dict()}],
            "next_cursor": None,
            "snapshot": ARCHIVE_SNAPSHOT,
            "snapshot_cursor": 1,
        },
    ],
)
def test_archive_client_strictly_rejects_invalid_snapshot_responses(response: dict) -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    client._request_json = lambda path: response  # type: ignore[method-assign]

    with pytest.raises(ObserverReaderError) as rejected:
        client.archive_events("run_123", session_id="session_123")

    assert rejected.value.status == 502
    assert rejected.value.code == "invalid_observer_response"


@pytest.mark.parametrize(
    "snapshot",
    [
        "",
        "v2.e30." + ("A" * 43),
        "v1.e30=." + ("A" * 43),
        "v1.e30.short",
        "v1.é." + ("A" * 43),
        "A" * 2_049,
    ],
)
def test_archive_client_rejects_invalid_continuation_snapshots_before_request(
    snapshot: str,
) -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)

    def forbidden_request(path: str) -> dict:
        raise AssertionError(f"invalid snapshot reached transport: {path}")

    client._request_json = forbidden_request  # type: ignore[method-assign]
    for method in (client.continuation, client.continuation_eligibility):
        with pytest.raises(ValueError, match="opaque archive snapshot token"):
            method("run_123", "session_123", snapshot=snapshot)


def test_archive_client_rejects_invalid_summary_and_cursor_shapes() -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    client._request_json = lambda path: {  # type: ignore[method-assign]
        "runs": [],
        "next_cursor": 3,
    }
    with pytest.raises(ObserverReaderError, match="catalog cursor"):
        client.runs()

    client._request_json = lambda path: {  # type: ignore[method-assign]
        "sessions": [{"session_id": "session_only"}],
        "next_cursor": None,
    }
    with pytest.raises(ObserverReaderError, match="session summary"):
        client.sessions("run_one")

    for invalid_limit in (0, 101, True):
        with pytest.raises(ValueError):
            client.runs(limit=invalid_limit)


def _sealed_continuation(
    *,
    run_id: str = "run/legacy?value",
    session_id: str = "session/legacy?value",
) -> dict:
    return seal_continuation_transcript(
        {
            "schema_version": 1,
            "source": {"run_id": run_id, "session_id": session_id},
            "cutoff": {
                "snapshot_max_event_id": 8,
                "first_event_id": 2,
                "last_event_id": 8,
                "first_sequence": 2,
                "last_sequence": 8,
            },
            "completeness": "best_effort",
            "messages": [
                {"role": "user", "content": "resume this"},
                {"role": "assistant", "content": "safe final"},
            ],
            "truncated": False,
            "omitted_message_count": 0,
            "omitted_char_count": 0,
            "source_manifest": {
                "schema_version": 3,
                "backend_alias": "deterministic_rules",
            },
        }
    )


def _continuation_eligibility_response() -> dict:
    return {
        "source": {
            "run_id": "run/legacy?value",
            "session_id": "session/legacy?value",
        },
        "snapshot_cursor": 8,
        "snapshot_current": True,
        "lifecycle": {
            "state": "terminal",
            "kind": "session.deleted",
            "cursor": 8,
        },
        "eligible": True,
        "reason_code": None,
    }


def test_archive_client_validates_and_defensively_copies_a_continuation() -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    sealed = _sealed_continuation()
    requested: list[str] = []

    def request(path: str):
        requested.append(path)
        return sealed

    client._request_json = request  # type: ignore[method-assign]
    transcript = client.continuation(
        "run/legacy?value",
        "session/legacy?value",
        snapshot=ARCHIVE_SNAPSHOT,
    )

    assert transcript == sealed
    assert requested == [
        (
            "/v1/read/archive/continuation?"
            "run_id=run%2Flegacy%3Fvalue&session_id=session%2Flegacy%3Fvalue"
            f"&snapshot={ARCHIVE_SNAPSHOT}"
        )
    ]
    transcript["messages"][0]["content"] = "caller mutation"
    transcript["source_manifest"]["backend_alias"] = "caller mutation"
    assert sealed["messages"][0]["content"] == "resume this"
    assert sealed["source_manifest"]["backend_alias"] == "deterministic_rules"


def test_archive_client_strictly_validates_continuation_eligibility() -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    response = _continuation_eligibility_response()
    requested: list[str] = []

    def request(path: str):
        requested.append(path)
        return response

    client._request_json = request  # type: ignore[method-assign]
    eligibility = client.continuation_eligibility(
        "run/legacy?value",
        "session/legacy?value",
        snapshot=ARCHIVE_SNAPSHOT,
    )

    assert eligibility == response
    assert requested == [
        (
            "/v1/read/archive/continuation-eligibility?"
            "run_id=run%2Flegacy%3Fvalue&session_id=session%2Flegacy%3Fvalue"
            f"&snapshot={ARCHIVE_SNAPSHOT}"
        )
    ]
    eligibility["source"]["run_id"] = "caller mutation"
    eligibility["lifecycle"]["state"] = "invalid"
    assert response["source"]["run_id"] == "run/legacy?value"
    assert response["lifecycle"]["state"] == "terminal"


@pytest.mark.parametrize(
    "invalid_kind",
    [
        "extra",
        "missing",
        "scope",
        "snapshot_cursor",
        "snapshot_current",
        "state",
        "terminal_kind",
        "terminal_cursor",
        "poisoned_kind",
        "active_cursor",
        "eligible_reason",
        "stale_eligible",
        "ineligible_reason",
        "unknown_reason",
    ],
)
def test_archive_client_rejects_invalid_continuation_eligibility(
    invalid_kind: str,
) -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    response = _continuation_eligibility_response()
    if invalid_kind == "extra":
        response["private"] = "must not cross"
    elif invalid_kind == "missing":
        response.pop("snapshot_current")
    elif invalid_kind == "scope":
        response["source"]["session_id"] = "session_other"
    elif invalid_kind == "snapshot_cursor":
        response["snapshot_cursor"] = True
    elif invalid_kind == "snapshot_current":
        response["snapshot_current"] = 1
    elif invalid_kind == "state":
        response["lifecycle"]["state"] = "final"
    elif invalid_kind == "terminal_kind":
        response["lifecycle"]["kind"] = "interaction.completed"
    elif invalid_kind == "terminal_cursor":
        response["lifecycle"]["cursor"] = 9
    elif invalid_kind == "poisoned_kind":
        response.update({"eligible": False, "reason_code": "session_poisoned"})
        response["lifecycle"] = {
            "state": "poisoned",
            "kind": "interaction.poisoned",
            "cursor": 8,
        }
    elif invalid_kind == "active_cursor":
        response.update({"eligible": False, "reason_code": "session_not_terminal"})
        response["lifecycle"] = {"state": "active", "kind": None, "cursor": 8}
    elif invalid_kind == "eligible_reason":
        response["reason_code"] = "continuation_source_ineligible"
    elif invalid_kind == "stale_eligible":
        response["snapshot_current"] = False
        response["reason_code"] = "snapshot_stale"
    elif invalid_kind == "ineligible_reason":
        response.update({"eligible": False, "reason_code": "session_not_terminal"})
    else:
        response.update({"eligible": False, "reason_code": "unknown_reason"})
    client._request_json = lambda path: response  # type: ignore[method-assign]

    with pytest.raises(ObserverReaderError) as rejected:
        client.continuation_eligibility(
            "run/legacy?value",
            "session/legacy?value",
            snapshot=ARCHIVE_SNAPSHOT,
        )

    assert rejected.value.status == 502
    assert rejected.value.code == "invalid_observer_response"


@pytest.mark.parametrize("invalid_kind", ["digest", "scope", "extra"])
def test_archive_client_rejects_tampered_or_out_of_scope_continuations(
    invalid_kind: str,
) -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)
    response = _sealed_continuation(run_id="run_source", session_id="session_source")
    if invalid_kind == "digest":
        response["messages"][1]["content"] = "tampered after sealing"
    elif invalid_kind == "scope":
        response = _sealed_continuation(
            run_id="run_adjacent",
            session_id="session_source",
        )
    else:
        response["provider_payload"] = {"secret": "must not cross the boundary"}
    client._request_json = lambda path: response  # type: ignore[method-assign]

    with pytest.raises(ObserverReaderError) as rejected:
        client.continuation(
            "run_source",
            "session_source",
            snapshot=ARCHIVE_SNAPSHOT,
        )

    assert rejected.value.status == 502
    assert rejected.value.code == "invalid_observer_response"


@pytest.mark.parametrize(
    ("run_id", "session_id"),
    [
        ("", "session"),
        (" run", "session"),
        ("run", ""),
        ("run", "session "),
    ],
)
def test_archive_client_rejects_invalid_continuation_scope(
    run_id: str,
    session_id: str,
) -> None:
    client = ObserverArchiveClient("http://127.0.0.1:8766", READER_TOKEN)

    for method in (client.continuation, client.continuation_eligibility):
        with pytest.raises(ValueError):
            method(run_id, session_id, snapshot=ARCHIVE_SNAPSHOT)
