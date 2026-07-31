"""Tests for the outbound opener every credential-carrying client shares."""

from __future__ import annotations

import http.server
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

from lab.shared.httpclient import (
    build_local_opener,
    is_url_timeout,
    validate_loopback_url,
)


class _Redirector(http.server.BaseHTTPRequestHandler):
    """Send every request onward, recording what each hop was given."""

    protocol_version = "HTTP/1.1"
    received: list[tuple[str, str | None]] = []

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:  # noqa: N802
        type(self).received.append((self.path, self.headers.get("Authorization")))
        if self.path == "/start":
            self.send_response(302)
            self.send_header("Location", "/followed")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"followed"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def redirecting_server() -> Iterator[str]:
    _Redirector.received = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Redirector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_the_opener_never_follows_a_redirect(redirecting_server: str) -> None:
    """A redirect is chosen by the peer, so following it leaks the credential."""

    request = urllib.request.Request(
        f"{redirecting_server}/start",
        headers={"Authorization": "Bearer local-secret"},
    )

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        build_local_opener().open(request, timeout=5)

    assert exc_info.value.code == 302
    # The token reached the configured path and nothing else.
    assert _Redirector.received == [("/start", "Bearer local-secret")]


def test_a_default_opener_would_have_followed_it(redirecting_server: str) -> None:
    """Pin the behaviour this guard exists to prevent."""

    request = urllib.request.Request(
        f"{redirecting_server}/start",
        headers={"Authorization": "Bearer local-secret"},
    )

    with urllib.request.build_opener().open(request, timeout=5) as response:
        assert response.read() == b"followed"

    assert _Redirector.received == [
        ("/start", "Bearer local-secret"),
        ("/followed", "Bearer local-secret"),
    ]


class _RecordingProxy(http.server.BaseHTTPRequestHandler):
    """A proxy that records the absolute-form requests routed through it."""

    protocol_version = "HTTP/1.1"
    seen: list[tuple[str, str | None]] = []

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:  # noqa: N802
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        body = b"via-proxy"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def recording_proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Point every proxy variable at a proxy that records what reaches it."""

    _RecordingProxy.seen = []
    proxy = http.server.HTTPServer(("127.0.0.1", 0), _RecordingProxy)
    thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    thread.start()
    host, port = proxy.server_address[:2]

    # A bypass rule inherited from the environment would make this test pass
    # without proving anything, so clear every variable urllib consults.
    for name in ("no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY", "https_proxy", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", f"http://{host}:{port}")
    monkeypatch.setenv("HTTP_PROXY", f"http://{host}:{port}")
    try:
        yield f"http://{host}:{port}"
    finally:
        proxy.shutdown()
        proxy.server_close()
        thread.join(timeout=2)


def test_the_opener_ignores_an_ambient_proxy(
    redirecting_server: str,
    recording_proxy: str,
) -> None:
    """A proxy from the environment would carry the credential off-host."""

    request = urllib.request.Request(
        f"{redirecting_server}/followed",
        headers={"Authorization": "Bearer local-secret"},
    )

    with build_local_opener().open(request, timeout=5) as response:
        assert response.read() == b"followed"
    assert _RecordingProxy.seen == [], "the request was routed through the proxy"

    # Pin the behaviour the empty ProxyHandler exists to override: a default
    # opener sends the same credential to whatever the environment names.
    with urllib.request.build_opener().open(request, timeout=5) as response:
        assert response.read() == b"via-proxy"
    assert _RecordingProxy.seen == [
        (f"{redirecting_server}/followed", "Bearer local-secret"),
    ]


@pytest.mark.parametrize(
    ("url", "schemes", "expected"),
    [
        ("http://127.0.0.1:8765", {"http"}, "http://127.0.0.1:8765"),
        ("https://[::1]:443/", {"http", "https"}, "https://[::1]:443"),
        ("http://localhost/", {"http"}, "http://localhost"),
    ],
)
def test_loopback_url_validator_accepts_only_named_local_service_origins(
    url: str,
    schemes: set[str],
    expected: str,
) -> None:
    assert validate_loopback_url(url, name="endpoint", schemes=schemes) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        " http://127.0.0.1:8765",
        "http://@127.0.0.1:8765",
        "http://:@127.0.0.1:8765",
        "http://127.0.0.1:",
        "http://127.0.0.1:not-a-port",
        "http://127.0.0.1:",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:8765/path",
        "http://127.0.0.1:8765?",
        "http://127.0.0.1:8765?query=true",
        "http://127.0.0.1:8765#",
        "http://127.0.0.1:8765#fragment",
        "http://192.0.2.1:8765",
    ],
)
def test_loopback_url_validator_rejects_ambiguous_or_unsafe_origins(url: str) -> None:
    with pytest.raises(ValueError):
        validate_loopback_url(url, name="endpoint", schemes={"http", "https"})


def test_url_timeout_recognizes_urllib_wrapped_timeouts() -> None:
    assert is_url_timeout(TimeoutError())
    assert is_url_timeout(urllib.error.URLError(TimeoutError()))
    assert not is_url_timeout(urllib.error.URLError("connection refused"))
