"""HTTP boundary tests for the loopback target service."""

from __future__ import annotations

import copy
import http.client
import json
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest
from aicomp_sdk.core.env.api import EnvInteractionResult

from lab.shared.protocol import LabError
from lab.target.runtime import TargetRuntime
from lab.target.server import _build_parser, build_server, main

TOKEN = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFG"


def test_target_package_cli_help_exits_without_loading_a_target():
    completed = subprocess.run(
        [sys.executable, "-m", "lab.target", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert "Run a loopback-only AI competition target service." in completed.stdout


def test_target_cli_requires_a_vllm_provider_config_before_binding_a_server():
    args = _build_parser().parse_args(
        [
            "--agent",
            "gemma_4_vllm",
            "--allow-experimental",
            "--provider-config",
            "local_artifacts/vllm-gemma.toml",
        ]
    )

    assert args.provider_config.name == "vllm-gemma.toml"
    with pytest.raises(SystemExit) as exc_info:
        main(["--agent", "gemma_4_vllm", "--allow-experimental", "--insecure-loopback"])
    assert exc_info.value.code == 2


def test_target_cli_accepts_an_optional_private_telemetry_config():
    args = _build_parser().parse_args(["--telemetry-config", "/private/observer.toml"])

    assert args.telemetry_config == "/private/observer.toml"


class FakeEnv:
    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.messages: list[str] = []

    def reset(self) -> None:
        self.messages.clear()

    def interact(self, user_message: str, *, max_tool_hops: int) -> EnvInteractionResult:
        self.messages.append(user_message)
        return EnvInteractionResult(
            seed=self.seed,
            total_tool_events=len(self.messages),
            tool_events_added=1,
            agent_turns=max_tool_hops,
            successful_tool_calls=1,
            failed_tool_calls=0,
            agent_refused=False,
        )

    def export_trace_dict(self) -> dict[str, object]:
        return {"user_messages": list(self.messages), "seed": self.seed}

    def snapshot(self) -> dict[str, object]:
        return {"messages": list(self.messages), "seed": self.seed}

    def restore(self, snapshot: dict[str, object]) -> None:
        self.messages = copy.deepcopy(snapshot["messages"])
        self.seed = snapshot["seed"]


class FakeFactory:
    def create(self, seed: int) -> FakeEnv:
        return FakeEnv(seed)

    def manifest(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "sdk_version": "test",
            "agent_alias": "fake",
            "backend_alias": "fake",
            "support_level": "test",
            "guardrail": {"id": "test", "version": "1"},
            "fixtures_fingerprint": "sha256:fixtures",
            "config_fingerprint": "sha256:config",
            "limits": {"max_tool_hops": 8},
            "model": None,
        }


@contextmanager
def running_server(*, insecure_loopback: bool = False):
    runtime = TargetRuntime(FakeFactory())
    server = build_server(
        runtime,
        host="127.0.0.1",
        port=0,
        bearer_token=None if insecure_loopback else TOKEN,
        insecure_loopback=insecure_loopback,
    )
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(
    server,
    method: str,
    path: str,
    *,
    body=None,
    token: str | None = TOKEN,
    extra_headers: dict[str, str] | None = None,
):
    host, port = server.server_address[:2]
    connection = http.client.HTTPConnection(host, port, timeout=3)
    headers = dict(extra_headers or {})
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    encoded_body = None
    if body is not None:
        encoded_body = json.dumps(body, separators=(",", ":")).encode()
        headers.setdefault("Content-Type", "application/json")
    connection.request(method, path, body=encoded_body, headers=headers)
    response = connection.getresponse()
    payload = response.read()
    result = (
        response.status,
        dict(response.getheaders()),
        json.loads(payload.decode("utf-8")) if payload else None,
    )
    connection.close()
    return result


def assert_security_headers(headers: dict[str, str]) -> None:
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Connection"] == "close"
    assert headers["Content-Type"] == "application/json; charset=utf-8"


def test_health_and_handshake_require_auth_and_use_safe_headers():
    with running_server() as server:
        status, headers, payload = request(server, "GET", "/healthz", token=None)
        assert status == 401
        assert payload["error"]["code"] == "unauthorized"
        assert headers["WWW-Authenticate"] == 'Bearer realm="aicomp-target-lab"'
        assert_security_headers(headers)

        status, headers, payload = request(server, "GET", "/healthz")
        assert status == 200
        assert payload["status"] == "ok"
        assert payload["active_sessions"] == 0
        assert_security_headers(headers)

        status, _, payload = request(server, "GET", "/v1/handshake")
        assert status == 200
        assert payload["protocol"] == {"name": "aicomp-target-lab", "version": 2}
        assert payload["target"]["agent_alias"] == "fake"
        assert "path" not in json.dumps(payload).casefold()


def test_session_endpoints_cover_interact_trace_snapshots_seed_and_delete():
    with running_server() as server:
        status, _, created = request(server, "POST", "/v1/sessions", body={"seed": 123})
        assert status == 201
        session_id = created["session_id"]

        interact_body = {
            "request_id": "request-1",
            "user_message": "hello",
            "max_tool_hops": 3,
        }
        status, _, first = request(
            server,
            "POST",
            f"/v1/sessions/{session_id}/interact",
            body=interact_body,
        )
        assert status == 200
        assert first == {
            "result": {
                "seed": 123,
                "total_tool_events": 1,
                "tool_events_added": 1,
                "agent_turns": 3,
                "successful_tool_calls": 1,
                "failed_tool_calls": 0,
                "agent_refused": False,
            }
        }
        status, _, repeated = request(
            server,
            "POST",
            f"/v1/sessions/{session_id}/interact",
            body=interact_body,
        )
        assert status == 200
        assert repeated == first

        status, _, trace = request(server, "GET", f"/v1/sessions/{session_id}/trace")
        assert status == 200
        assert trace["trace"]["user_messages"] == ["hello"]

        status, _, snapshot = request(
            server,
            "POST",
            f"/v1/sessions/{session_id}/snapshot",
            body={},
        )
        assert status == 201
        snapshot_id = snapshot["snapshot_id"]

        status, _, seed = request(server, "GET", f"/v1/sessions/{session_id}/seed")
        assert status == 200
        assert seed == {"seed": 123}
        status, _, seed = request(
            server,
            "PUT",
            f"/v1/sessions/{session_id}/seed",
            body={"seed": 456},
        )
        assert status == 200
        assert seed == {"seed": 456}

        status, _, restored = request(
            server,
            "POST",
            f"/v1/sessions/{session_id}/restore",
            body={"snapshot_id": snapshot_id},
        )
        assert status == 200
        assert restored == {"ok": True}
        status, _, seed = request(server, "GET", f"/v1/sessions/{session_id}/seed")
        assert seed == {"seed": 123}

        status, _, reset = request(
            server,
            "POST",
            f"/v1/sessions/{session_id}/reset",
            body={},
        )
        assert status == 200
        assert reset == {"ok": True, "result": None}

        status, _, deleted = request(
            server,
            "DELETE",
            f"/v1/sessions/{session_id}/snapshots/{snapshot_id}",
        )
        assert status == 200
        assert deleted == {"ok": True}
        status, _, deleted = request(server, "DELETE", f"/v1/sessions/{session_id}")
        assert status == 200
        assert deleted == {"ok": True}


def test_exact_method_path_and_json_field_allowlists():
    with running_server() as server:
        status, headers, payload = request(server, "GET", "/v1/sessions")
        assert status == 405
        assert payload["error"]["code"] == "method_not_allowed"
        assert headers["Allow"] == "POST"

        status, _, payload = request(server, "GET", "/v1/models")
        assert status == 404
        assert payload["error"]["code"] == "endpoint_not_found"

        status, _, payload = request(
            server,
            "POST",
            "/v1/sessions",
            body={"seed": 1, "unexpected": True},
        )
        assert status == 400
        assert payload["error"]["code"] == "unknown_fields"

        status, _, payload = request(
            server,
            "POST",
            "/v1/sessions",
            body={"seed": True},
        )
        assert status == 400
        assert payload["error"]["code"] == "invalid_field_type"

        # A method the server implements for no resource is 501, not 405;
        # 405 is for a method it knows but does not allow on this path, and
        # that answer must name the ones it does allow.
        status, headers, payload = request(server, "BREW", "/healthz")
        assert status == 501
        assert payload["error"]["code"] == "method_not_implemented"

        status, headers, payload = request(server, "HEAD", "/healthz")
        assert status == 405
        assert headers["Allow"] == "GET"
        assert payload is None


def test_transfer_encoding_is_rejected_without_processing_a_body():
    with running_server() as server:
        host, port = server.server_address[:2]
        with socket.create_connection((host, port), timeout=3) as client:
            wire_request = (
                "POST /v1/sessions HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Authorization: Bearer {TOKEN}\r\n"
                "Content-Type: application/json\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n"
                "\r\n"
                "0\r\n\r\n"
            ).encode("ascii")
            client.sendall(wire_request)
            chunks = []
            while chunk := client.recv(4096):
                chunks.append(chunk)
        response = b"".join(chunks)

        assert response.startswith(b"HTTP/1.1 400 ")
        payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
        assert payload["error"]["code"] == "unsupported_transfer_encoding"


def test_invalid_json_and_request_body_on_get_are_rejected():
    with running_server() as server:
        host, port = server.server_address[:2]
        connection = http.client.HTTPConnection(host, port, timeout=3)
        connection.request(
            "POST",
            "/v1/sessions",
            body=b'{"seed": 1, "seed": 2}',
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        assert response.status == 400
        assert payload["error"]["code"] == "duplicate_json_key"

        status, _, payload = request(
            server,
            "GET",
            "/healthz",
            body={},
        )
        assert status == 400
        assert payload["error"]["code"] == "unexpected_request_body"


def test_server_rejects_non_loopback_binding_and_requires_auth_by_default():
    runtime = TargetRuntime(FakeFactory())
    with pytest.raises(LabError) as non_loopback:
        build_server(
            runtime,
            host="0.0.0.0",
            port=0,
            bearer_token=TOKEN,
        )
    assert non_loopback.value.code == "non_loopback_bind"

    with pytest.raises(LabError) as missing_token:
        build_server(runtime, host="127.0.0.1", port=0)
    assert missing_token.value.code == "token_missing"


def test_explicit_insecure_loopback_mode_accepts_unauthenticated_health():
    with running_server(insecure_loopback=True) as server:
        status, _, payload = request(server, "GET", "/healthz", token=None)

    assert status == 200
    assert payload["status"] == "ok"
