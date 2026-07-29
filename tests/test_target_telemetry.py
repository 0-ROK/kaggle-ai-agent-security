from __future__ import annotations

import http.server
import os
import threading
import time
from pathlib import Path

import pytest

from lab.observer.server import build_observer_server
from lab.observer.store import ObserverStore
from lab.target.telemetry import (
    HttpObserverTransport,
    TargetTelemetryError,
    build_telemetry_emitter,
    load_telemetry_config,
)
from lab.telemetry import TelemetryEvent

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
CONSOLE_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"


def _write_private(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)


def test_target_telemetry_config_is_private_and_loopback_only(tmp_path: Path) -> None:
    token_path = tmp_path / "ingest.token"
    _write_private(token_path, f"{INGEST_TOKEN}\n")
    config_path = tmp_path / "telemetry.toml"
    _write_private(
        config_path,
        "\n".join(
            [
                'endpoint = "http://127.0.0.1:8766"',
                f'ingest_token_file = "{token_path}"',
                "queue_capacity = 32",
                "",
            ]
        ),
    )

    config = load_telemetry_config(config_path)

    assert config.endpoint == "http://127.0.0.1:8766"
    assert config.queue_capacity == 32
    assert os.stat(config_path).st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://@127.0.0.1:8766",
        "http://127.0.0.1:not-a-port",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "https://127.0.0.1:8766",
        "http://127.0.0.1:8766/path",
    ],
)
def test_target_telemetry_rejects_ambiguous_or_non_http_origins(
    tmp_path: Path,
    endpoint: str,
) -> None:
    token_path = tmp_path / "ingest.token"
    _write_private(token_path, f"{INGEST_TOKEN}\n")
    config_path = tmp_path / "telemetry.toml"
    _write_private(
        config_path,
        "\n".join(
            [
                f'endpoint = "{endpoint}"',
                f'ingest_token_file = "{token_path}"',
                "queue_capacity = 32",
                "",
            ]
        ),
    )

    with pytest.raises(TargetTelemetryError, match="http loopback URL"):
        load_telemetry_config(config_path)


def test_target_emitter_delivers_only_to_authenticated_observer(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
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
    token_path = tmp_path / "ingest.token"
    _write_private(token_path, f"{INGEST_TOKEN}\n")
    config_path = tmp_path / "telemetry.toml"
    _write_private(
        config_path,
        "\n".join(
            [
                f'endpoint = "http://{host}:{port}"',
                f'ingest_token_file = "{token_path}"',
                "queue_capacity = 32",
                "",
            ]
        ),
    )
    emitter = build_telemetry_emitter(config_path)
    try:
        emitter.verify_ready()
        emitter.emit("session.created", {"seed": 1})
        for _ in range(40):
            if store.list_runs():
                break
            time.sleep(0.05)
        assert store.list_runs()[0]["event_count"] == 1
    finally:
        emitter.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        store.close()


def test_observer_transport_rejects_a_partial_fresh_batch_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = object.__new__(HttpObserverTransport)
    monkeypatch.setattr(
        transport,
        "_request",
        lambda method, path, payload: {"accepted": 0},
    )
    event = TelemetryEvent.create(
        run_id="run_ack",
        sequence=1,
        kind="target.manifest",
        payload={"agent_alias": "test"},
    )

    with pytest.raises(TargetTelemetryError, match="ingest response is invalid"):
        transport.publish([event])


class _RedirectingCollector(http.server.BaseHTTPRequestHandler):
    """An ingest endpoint that tries to bounce the producer elsewhere."""

    protocol_version = "HTTP/1.1"
    received: list[tuple[str, str | None]] = []

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:  # noqa: N802
        type(self).received.append((self.path, self.headers.get("Authorization")))
        self.send_response(302)
        self.send_header("Location", "/v1/ingest/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_ingest_transport_never_forwards_its_token_to_a_redirect(tmp_path: Path) -> None:
    """The ingest client carries a bearer token, so it must refuse redirects.

    The endpoint is validated as loopback http at config load, but the peer
    still chooses where a redirect points -- following one would hand the
    ingest credential to a destination the operator never configured.
    """

    _RedirectingCollector.received = []
    collector = http.server.HTTPServer(("127.0.0.1", 0), _RedirectingCollector)
    thread = threading.Thread(target=collector.serve_forever, daemon=True)
    thread.start()
    host, port = collector.server_address[:2]

    token_path = tmp_path / "ingest.token"
    _write_private(token_path, f"{INGEST_TOKEN}\n")
    config_path = tmp_path / "telemetry.toml"
    _write_private(
        config_path,
        "\n".join(
            [
                f'endpoint = "http://{host}:{port}"',
                f'ingest_token_file = "{token_path}"',
                "queue_capacity = 32",
                "",
            ]
        ),
    )

    emitter = build_telemetry_emitter(config_path)
    try:
        with pytest.raises(TargetTelemetryError):
            emitter.verify_ready()
    finally:
        # The emitter owns a worker thread; leaving it running would outlive
        # the test and hold the collector socket.
        emitter.close()
        collector.shutdown()
        collector.server_close()
        thread.join(timeout=2)

    assert _RedirectingCollector.received == [("/v1/ingest/health", f"Bearer {INGEST_TOKEN}")]


def test_telemetry_config_rejects_a_fifo_without_blocking(tmp_path: Path) -> None:
    """A FIFO opened read-only without O_NONBLOCK waits for a writer forever.

    The target loads this config during startup, so a hang here would stop the
    process before the regular-file check could reject the path.
    """

    fifo = tmp_path / "telemetry.toml"
    os.mkfifo(fifo, 0o600)
    finished = threading.Event()
    failure: list[BaseException] = []

    def load() -> None:
        try:
            with pytest.raises(TargetTelemetryError):
                load_telemetry_config(fifo)
        except BaseException as exc:  # pragma: no cover - reported by the assert
            failure.append(exc)
        finished.set()

    worker = threading.Thread(target=load, daemon=True)
    worker.start()

    assert finished.wait(timeout=5), "loading the telemetry config blocked on a FIFO"
    assert not failure
