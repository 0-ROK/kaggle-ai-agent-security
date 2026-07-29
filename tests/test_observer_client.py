from __future__ import annotations

import contextlib
import threading
import urllib.error
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lab.client.observer import ObserverReaderClient, ObserverReaderError
from lab.observer.server import build_observer_server
from lab.observer.store import ObserverStore
from lab.telemetry import TelemetryContext, TelemetryEvent

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
CONSOLE_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"


@contextlib.contextmanager
def running_observer(database: Path) -> Iterator[tuple[str, ObserverStore]]:
    store = ObserverStore(database)
    server = build_observer_server(
        store,
        host="127.0.0.1",
        port=0,
        ingest_token=INGEST_TOKEN,
        console_token=CONSOLE_TOKEN,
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


def test_reader_client_health_pages_and_reconnect_stream(tmp_path: Path, monkeypatch) -> None:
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
        page = client.events("run_123", "session_123", limit=1)
        assert [item["event"] for item in page["events"]] == [first.to_dict()]
        assert page["next_cursor"] == page["events"][0]["id"]

        stream = client.stream(
            "run_123",
            "session_123",
            after=0,
            last_event_id=page["next_cursor"],
        )
        try:
            streamed = next(stream)
        finally:
            stream.close()
        assert streamed["event"] == second.to_dict()
        assert streamed["id"] > page["next_cursor"]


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
