from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from lab.observer.server import build_observer_server
from lab.observer.store import ObserverStore
from lab.target.telemetry import build_telemetry_emitter, load_telemetry_config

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
