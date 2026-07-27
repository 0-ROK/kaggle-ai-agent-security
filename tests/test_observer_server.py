from __future__ import annotations

import http.cookiejar
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from lab.observer.server import DEFAULT_OBSERVER_DATABASE, _build_parser, build_observer_server
from lab.observer.store import ObserverStore
from lab.telemetry import TelemetryEvent

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
CONSOLE_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"


@pytest.fixture
def observer(tmp_path: Path) -> Iterator[tuple[str, object]]:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    server = build_observer_server(
        store,
        host="127.0.0.1",
        port=0,
        ingest_token=INGEST_TOKEN,
        console_token=CONSOLE_TOKEN,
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


def _request(url: str, path: str, *, method: str = "GET", body: dict | None = None, headers=None):
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        f"{url}{path}",
        data=payload,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    return urllib.request.urlopen(request, timeout=2)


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

    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    login_request = urllib.request.Request(
        f"{url}/v1/auth/session",
        data=json.dumps({"token": CONSOLE_TOKEN}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with opener.open(login_request, timeout=2) as response:
        assert json.load(response) == {"ok": True}

    with opener.open(f"{url}/v1/runs", timeout=2) as response:
        assert json.load(response)["runs"][0]["run_id"] == "run_123"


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

    with _request(url, "/") as response:
        html = response.read().decode("utf-8")
        assert response.headers["Content-Type"] == "text/html; charset=utf-8"
    assert "Target Observatory" in html
    assert 'id="conversation-thread"' in html
    assert 'id="conversation-scroll" role="region"' in html
    assert 'aria-label="대화 및 실행 흐름" tabindex="0"' in html
    assert 'id="session-list"' in html
    assert 'id="detail-drawer"' in html
    assert "도구의 요청·안전 검사·결과" in html

    with _request(url, "/app.css") as response:
        css = response.read().decode("utf-8")
        assert response.headers["Content-Type"] == "text/css; charset=utf-8"
    assert ".tool-flow" in css
    assert "@media (max-width: 980px)" in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    conversation_panel_rule = css.split(".conversation-panel {", 1)[1].split("}", 1)[0]
    assert "min-height: 0;" in conversation_panel_rule
    assert "overflow: hidden;" in conversation_panel_rule

    with _request(url, "/app.js") as response:
        javascript = response.read().decode("utf-8")
        assert response.headers["Content-Type"] == "text/javascript; charset=utf-8"
    assert "function buildInteraction" in javascript
    assert "function appendToolCard" in javascript
    assert "new EventSource(`/v1/stream" in javascript
    for forbidden_control_surface in (
        "/v1/targets",
        "/interact",
        "/reset",
        "/snapshot",
        "127.0.0.1:8000",
        "Authorization",
    ):
        assert forbidden_control_surface not in javascript

    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    login_request = urllib.request.Request(
        f"{url}/v1/auth/session",
        data=json.dumps({"token": CONSOLE_TOKEN}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with opener.open(login_request, timeout=2):
        pass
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

    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    login_request = urllib.request.Request(
        f"{url}/v1/auth/session",
        data=json.dumps({"token": CONSOLE_TOKEN}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with opener.open(login_request, timeout=2):
        pass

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


def test_observer_module_has_a_console_entrypoint() -> None:
    from lab.observer.__main__ import main

    assert callable(main)


def test_observer_defaults_to_the_private_application_support_database() -> None:
    args = _build_parser().parse_args([])

    assert args.database == DEFAULT_OBSERVER_DATABASE
