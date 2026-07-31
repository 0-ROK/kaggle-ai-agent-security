"""HTTP boundary tests for the loopback target service."""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest
from aicomp_sdk.core.env.api import EnvInteractionResult

from lab.shared.continuation import seal_continuation_transcript
from lab.shared.protocol import LabError, payload_sha256
from lab.target.inference import VllmBackendError
from lab.target.runtime import TargetRuntime
from lab.target.server import _build_parser, build_server, main
from lab.telemetry import TelemetryContext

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
        if user_message == "context-overflow":
            raise VllmBackendError(
                "private worker detail",
                code="context_length_exceeded",
            )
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
    def create(self, seed: int, *, continuation: dict | None = None) -> FakeEnv:
        del continuation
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
            "config_fingerprint": "sha256:" + "c" * 64,
            "limits": {"max_tool_hops": 8},
            "model": None,
        }


def continuation_transcript() -> dict:
    return seal_continuation_transcript(
        {
            "schema_version": 1,
            "source": {
                "run_id": "run_source",
                "session_id": "session_source",
            },
            "cutoff": {
                "snapshot_max_event_id": 41,
                "first_event_id": 3,
                "last_event_id": 37,
                "first_sequence": 2,
                "last_sequence": 36,
            },
            "completeness": "best_effort",
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "world"},
            ],
            "truncated": False,
            "omitted_message_count": 0,
            "omitted_char_count": 0,
            "source_manifest": {
                "schema_version": 3,
                "config_fingerprint": "sha256:" + "a" * 64,
                "display_name": "이전 모델",
                "private_path": "/must/not/leak",
            },
        }
    )


def deeply_nested_continuation_transcript() -> dict:
    continuation = continuation_transcript()
    continuation.pop("digest")
    manifest: dict = {}
    for _ in range(500):
        manifest = {"nested": manifest}
    continuation["source_manifest"] = manifest
    canonical = json.dumps(
        continuation,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    continuation["digest"] = f"sha256:{hashlib.sha256(canonical).hexdigest()}"
    return continuation


class AcknowledgingTelemetryEmitter:
    enabled = True
    run_id = "run_server_test"

    def __init__(self, *, receipt: int = 1, through_sequence: int = 1) -> None:
        self.receipt = receipt
        self.through_sequence = through_sequence
        self.flush_calls: list[float] = []
        self.flush_error: Exception | None = None

    def verify_ready(self) -> None:
        return None

    def emit_required(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        context: TelemetryContext | None = None,
    ) -> int:
        del kind, payload, context
        return self.receipt

    def emit(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        context: TelemetryContext | None = None,
    ) -> None:
        del kind, payload, context

    def flush(self, *, timeout_s: float) -> int:
        self.flush_calls.append(timeout_s)
        if self.flush_error is not None:
            raise self.flush_error
        return self.through_sequence


@contextmanager
def running_server(
    *,
    insecure_loopback: bool = False,
    client_io_timeout_s: float = 30.0,
    telemetry: object | None = None,
    runtime_kwargs: dict[str, object] | None = None,
):
    runtime = TargetRuntime(
        FakeFactory(),
        telemetry=telemetry,
        **(runtime_kwargs or {}),
    )
    server = build_server(
        runtime,
        host="127.0.0.1",
        port=0,
        bearer_token=None if insecure_loopback else TOKEN,
        insecure_loopback=insecure_loopback,
        client_io_timeout_s=client_io_timeout_s,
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


def raw_exchange_until_close(server, payload: bytes) -> bytes:
    """Read a raw response through EOF so an unread body cannot hide reuse."""

    host, port = server.server_address[:2]
    with socket.create_connection((host, port), timeout=3) as client:
        client.sendall(payload)
        chunks = []
        while True:
            try:
                chunk = client.recv(4096)
            except TimeoutError:
                pytest.fail("Target did not close the completed request connection")
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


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
        assert payload["features"] == {"idempotent_session_create": True}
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


def test_context_admission_error_survives_the_target_http_boundary() -> None:
    with running_server() as server:
        status, _, created = request(server, "POST", "/v1/sessions", body={"seed": 123})
        assert status == 201
        session_id = created["session_id"]
        status, _, failure = request(
            server,
            "POST",
            f"/v1/sessions/{session_id}/interact",
            body={
                "request_id": "too-long",
                "user_message": "context-overflow",
                "max_tool_hops": 3,
            },
        )
        trace_status, _, trace = request(
            server,
            "GET",
            f"/v1/sessions/{session_id}/trace",
        )

    assert status == 400
    assert failure == {
        "error": {
            "code": "context_length_exceeded",
            "message": "target context length was exceeded",
        }
    }
    assert "private worker detail" not in repr(failure)
    assert trace_status == 200
    assert trace["trace"]["user_messages"] == []


def test_session_creation_accepts_continuation_and_returns_only_public_lineage() -> None:
    continuation = continuation_transcript()
    with running_server() as server:
        status, _, created = request(
            server,
            "POST",
            "/v1/sessions",
            body={"seed": 123, "continuation": continuation},
        )

    assert status == 201
    assert created["lineage"] == {
        "kind": "context_fork",
        "source": continuation["source"],
        "cutoff": continuation["cutoff"],
        "transcript_digest": continuation["digest"],
        "message_count": 2,
        "character_count": 10,
        "truncated": False,
        "omitted_message_count": 0,
        "omitted_char_count": 0,
        "source_manifest_fingerprint": (
            "sha256:" + payload_sha256(continuation["source_manifest"])
        ),
        "destination_config_fingerprint": "sha256:" + "c" * 64,
    }
    assert "hello" not in repr(created)
    assert "world" not in repr(created)
    assert "/must/not/leak" not in repr(created)


def test_session_creation_request_id_replays_over_http_before_session_quota() -> None:
    private_request_id = "a" * 64
    body = {"seed": 123, "request_id": private_request_id}
    with running_server(runtime_kwargs={"max_sessions": 1}) as server:
        first_status, _, first = request(server, "POST", "/v1/sessions", body=body)
        replay_status, _, replay = request(server, "POST", "/v1/sessions", body=body)
        health_status, _, health = request(server, "GET", "/healthz")

    assert first_status == replay_status == 201
    assert replay == first
    assert private_request_id not in repr(first)
    assert health_status == 200
    assert health["active_sessions"] == 1


def test_deep_continuation_returns_400_without_allocating_a_session() -> None:
    with running_server() as server:
        status, _, payload = request(
            server,
            "POST",
            "/v1/sessions",
            body={
                "seed": 123,
                "continuation": deeply_nested_continuation_transcript(),
            },
        )
        health_status, _, health = request(server, "GET", "/healthz")

    assert status == 400
    assert payload["error"]["code"] == "invalid_continuation"
    assert health_status == 200
    assert health["active_sessions"] == 0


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


def test_authenticated_telemetry_flush_accepts_only_an_exact_empty_object() -> None:
    telemetry = AcknowledgingTelemetryEmitter()
    with running_server(telemetry=telemetry) as server:
        status, _, payload = request(
            server,
            "POST",
            "/v1/telemetry/flush",
            body={},
            token=None,
        )
        assert status == 401
        assert payload["error"]["code"] == "unauthorized"

        status, headers, payload = request(server, "GET", "/v1/telemetry/flush")
        assert status == 405
        assert headers["Allow"] == "POST"
        assert payload["error"]["code"] == "method_not_allowed"

        status, _, payload = request(
            server,
            "POST",
            "/v1/telemetry/flush",
            body={"timeout_s": 30},
        )
        assert status == 400
        assert payload["error"]["code"] == "unknown_fields"

        status, _, payload = request(
            server,
            "POST",
            "/v1/telemetry/flush",
            body={},
        )
        assert status == 200
        assert payload == {"through_sequence": 1}

    assert len(telemetry.flush_calls) == 2


def test_telemetry_flush_failure_is_a_safe_503() -> None:
    telemetry = AcknowledgingTelemetryEmitter()
    with running_server(telemetry=telemetry) as server:
        telemetry.flush_error = RuntimeError("private collector detail")

        status, _, payload = request(
            server,
            "POST",
            "/v1/telemetry/flush",
            body={},
        )

    assert status == 503
    assert payload["error"] == {
        "code": "telemetry_flush_failed",
        "message": "target telemetry could not be acknowledged",
    }
    assert "private collector detail" not in repr(payload)


def test_server_refuses_to_bind_before_the_manifest_receipt_is_settled() -> None:
    telemetry = AcknowledgingTelemetryEmitter(receipt=2, through_sequence=1)
    runtime = TargetRuntime(FakeFactory(), telemetry=telemetry)

    with pytest.raises(LabError) as failure:
        build_server(
            runtime,
            host="127.0.0.1",
            port=0,
            bearer_token=TOKEN,
        )

    assert failure.value.status == 503
    assert failure.value.code == "telemetry_manifest_failed"


@pytest.mark.parametrize(
    ("path", "method", "allow"),
    [
        ("/healthz", "POST", "GET"),
        ("/v1/handshake", "POST", "GET"),
        ("/v1/telemetry/flush", "GET", "POST"),
        ("/v1/sessions", "GET", "POST"),
        ("/v1/sessions/session-one", "GET", "DELETE"),
        ("/v1/sessions/session-one/reset", "GET", "POST"),
        ("/v1/sessions/session-one/interact", "GET", "POST"),
        ("/v1/sessions/session-one/trace", "POST", "GET"),
        ("/v1/sessions/session-one/snapshot", "GET", "POST"),
        ("/v1/sessions/session-one/restore", "GET", "POST"),
        ("/v1/sessions/session-one/seed", "POST", "GET, PUT"),
        ("/v1/sessions/session-one/snapshots/snapshot-one", "GET", "DELETE"),
    ],
)
def test_every_known_target_path_reports_its_exact_method_set(
    path: str,
    method: str,
    allow: str,
) -> None:
    with running_server() as server:
        status, headers, payload = request(server, method, path)

    assert status == 405
    assert headers["Allow"] == allow
    assert payload["error"]["code"] == "method_not_allowed"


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


def test_target_bodyless_methods_reject_smuggling_and_head_keeps_its_405_policy():
    with running_server() as server:
        status, _, created = request(server, "POST", "/v1/sessions", body={"seed": 123})
        assert status == 201
        session_id = created["session_id"]
        host, port = server.server_address[:2]
        authority = f"{host}:{port}".encode("ascii")
        smuggled = (
            b"GET /healthz HTTP/1.1\r\nHost: "
            + authority
            + b"\r\nAuthorization: Bearer "
            + TOKEN.encode("ascii")
            + b"\r\n\r\n"
        )

        for method, path, expected_status in (
            ("GET", "/healthz", 400),
            ("HEAD", "/healthz", 405),
            ("DELETE", f"/v1/sessions/{session_id}", 400),
        ):
            response = raw_exchange_until_close(
                server,
                method.encode("ascii")
                + b" "
                + path.encode("ascii")
                + b" HTTP/1.1\r\nHost: "
                + authority
                + b"\r\nAuthorization: Bearer "
                + TOKEN.encode("ascii")
                + b"\r\nContent-Length: "
                + str(len(smuggled)).encode("ascii")
                + b"\r\n\r\n"
                + smuggled,
            )

            assert response.count(b"HTTP/1.1") == 1
            assert response.startswith(f"HTTP/1.1 {expected_status} ".encode("ascii"))
            assert b"Connection: close" in response
            if method == "HEAD":
                assert b"Allow: GET\r\n" in response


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
def test_malformed_parsed_headers_cannot_smuggle_a_second_target_request(
    malformed_header: bytes,
) -> None:
    with running_server() as server:
        host, port = server.server_address[:2]
        authority = f"{host}:{port}".encode("ascii")
        authorization = b"Authorization: Bearer " + TOKEN.encode("ascii")
        smuggled = (
            b"GET /healthz HTTP/1.1\r\nHost: "
            + authority
            + b"\r\n"
            + authorization
            + b"\r\nConnection: close\r\n\r\n"
        )
        response = raw_exchange_until_close(
            server,
            b"GET /healthz HTTP/1.1\r\nHost: "
            + authority
            + b"\r\n"
            + authorization
            + b"\r\n"
            + malformed_header
            + b"\r\n"
            + smuggled,
        )

    assert response.count(b"HTTP/1.1") == 1
    assert response.startswith(b"HTTP/1.1 400 ")
    assert b'"code":"invalid_request_headers"' in response
    assert b"Connection: close" in response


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


def test_target_exposes_a_validated_client_io_timeout():
    with running_server(client_io_timeout_s=0.25) as server:
        assert server.client_io_timeout_s == 0.25

    with pytest.raises(ValueError, match="finite and positive"):
        with running_server(client_io_timeout_s=0):
            pass


def test_target_closes_an_incomplete_request_after_the_io_timeout():
    with running_server(client_io_timeout_s=0.05) as server:
        host, port = server.server_address[:2]
        for payload in (
            b"GET /healthz HTTP/1.1\r\nHost: x\r\nX-Partial:",
            (
                b"POST /v1/sessions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
                + TOKEN.encode("ascii")
                + b"\r\nContent-Type: application/json\r\nContent-Length: 10\r\n\r\n{"
            ),
        ):
            client = socket.create_connection((host, port), timeout=2)
            try:
                client.sendall(payload)
                client.settimeout(1)
                assert client.recv(4096) == b""
            finally:
                client.close()
