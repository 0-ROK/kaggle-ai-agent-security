"""Tests for the outbound opener every credential-carrying client shares."""

from __future__ import annotations

import http.server
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

from lab.shared.httpclient import build_local_opener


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


def test_the_opener_ignores_an_ambient_proxy(
    redirecting_server: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proxy from the environment would carry the credential off-host."""

    # Port 1 is reserved and refuses connections, so a proxied request fails
    # loudly instead of silently succeeding through a real proxy.
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    request = urllib.request.Request(
        f"{redirecting_server}/followed",
        headers={"Authorization": "Bearer local-secret"},
    )

    with build_local_opener().open(request, timeout=5) as response:
        assert response.read() == b"followed"

    # Pin the behaviour the empty ProxyHandler exists to override.
    with pytest.raises(urllib.error.URLError):
        urllib.request.build_opener().open(request, timeout=5)
