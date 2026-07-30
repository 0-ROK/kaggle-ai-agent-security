from __future__ import annotations

import copy
import inspect
import threading
import urllib.error
from importlib.metadata import version

import pytest
from aicomp_sdk.core.env.api import AttackEnvProtocol
from typing_extensions import get_protocol_members

from lab.client.target import RemoteAttackEnv
from lab.client.target import RemoteTargetClient as NeutralRemoteTargetClient
from lab.runner.attack import RemoteTargetProvider
from lab.runner.remote import RemoteTargetClient, RemoteTargetError
from lab.shared.continuation import seal_continuation_transcript
from lab.shared.protocol import PROTOCOL_NAME, PROTOCOL_VERSION, payload_sha256
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.runtime import TargetRuntime
from lab.target.server import build_server

TOKEN = "abcdefghijklmnopqrstuvwxyzABCDE1234567890-_"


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
            },
        }
    )


def continuation_lineage(
    continuation: dict,
    *,
    destination_config_fingerprint: str = "sha256:" + "b" * 64,
) -> dict:
    return {
        "kind": "context_fork",
        "source": copy.deepcopy(continuation["source"]),
        "cutoff": copy.deepcopy(continuation["cutoff"]),
        "transcript_digest": continuation["digest"],
        "message_count": len(continuation["messages"]),
        "character_count": sum(len(message["content"]) for message in continuation["messages"]),
        "truncated": continuation["truncated"],
        "omitted_message_count": continuation["omitted_message_count"],
        "omitted_char_count": continuation["omitted_char_count"],
        "source_manifest_fingerprint": (
            "sha256:" + payload_sha256(continuation["source_manifest"])
        ),
        "destination_config_fingerprint": destination_config_fingerprint,
    }


@pytest.fixture
def target_url():
    runtime = TargetRuntime(
        TargetEnvironmentFactory("deterministic", max_tool_hops=4),
        max_tool_hops=4,
    )
    server = build_server(runtime, host="127.0.0.1", port=0, bearer_token=TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}", runtime
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.10:8765",
        "https://192.0.2.10:8765",
        "https://example.test",
    ],
)
def test_client_rejects_every_non_loopback_target(url):
    with pytest.raises(ValueError, match="loopback"):
        RemoteTargetClient(url, TOKEN)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8765/prefix",
        "http://127.0.0.1:8765/v1/",
        " http://127.0.0.1:8765",
    ],
)
def test_client_rejects_base_url_paths_and_surrounding_whitespace(url):
    with pytest.raises(ValueError, match="path|non-empty"):
        RemoteTargetClient(url, TOKEN)


@pytest.mark.parametrize(
    "url",
    [
        "http://@127.0.0.1:8765",
        "http://127.0.0.1:not-a-port",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
    ],
)
def test_client_rejects_ambiguous_credentials_and_invalid_ports(url: str) -> None:
    with pytest.raises(ValueError, match="credentials|port"):
        RemoteTargetClient(url, TOKEN)


def test_insecure_mode_is_explicit_and_loopback_only():
    with pytest.raises(ValueError, match="cannot be combined"):
        RemoteTargetClient(
            "http://127.0.0.1:8765",
            TOKEN,
            insecure_loopback=True,
        )
    with pytest.raises(ValueError, match="loopback"):
        RemoteTargetClient(
            "https://example.test",
            None,
            insecure_loopback=True,
        )


def test_explicit_insecure_client_matches_an_insecure_loopback_server():
    runtime = TargetRuntime(TargetEnvironmentFactory("deterministic"))
    server = build_server(
        runtime,
        host="127.0.0.1",
        port=0,
        bearer_token=None,
        insecure_loopback=True,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        with RemoteTargetClient(
            f"http://{host}:{port}",
            None,
            insecure_loopback=True,
        ) as client:
            assert client.health()["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_authenticated_handshake_health_and_manifest_are_retained(target_url):
    url, _ = target_url
    with RemoteTargetClient(url, TOKEN) as client:
        assert client.handshake["protocol"] == {
            "name": PROTOCOL_NAME,
            "version": PROTOCOL_VERSION,
        }
        assert client.manifest["agent_alias"] == "deterministic"
        assert client.config_fingerprint == client.manifest["config_fingerprint"]
        assert client.limits["max_tool_hops"] == 4
        assert client.health()["active_sessions"] == 0

        copied = client.handshake
        copied["target"]["agent_alias"] = "changed"
        assert client.manifest["agent_alias"] == "deterministic"


def test_client_telemetry_flush_uses_exact_body_and_validates_watermark(monkeypatch):
    responses = iter(
        [
            {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:test-fingerprint",
                },
                "limits": {"max_tool_hops": 4},
            },
            {"through_sequence": 17},
        ]
    )
    requests = []

    def fake_request(self, method, path, payload=None, *, timeout_s=None):
        del self
        requests.append((method, path, payload, timeout_s))
        return next(responses)

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    assert client.flush_telemetry(timeout_s=4.5) == 17
    assert requests[-1] == ("POST", "/v1/telemetry/flush", {}, 4.5)

    client._request = lambda *args, **kwargs: {"through_sequence": True}
    with pytest.raises(RemoteTargetError) as invalid:
        client.flush_telemetry()
    assert invalid.value.code == "invalid_remote_response"
    client.abandon()


def test_client_fails_closed_when_idempotent_session_create_is_not_advertised(
    monkeypatch,
) -> None:
    requests = []

    def fake_request(self, method, path, payload=None):
        del self
        requests.append((method, path, copy.deepcopy(payload)))
        return {
            "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
            "target": {
                "sdk_version": version("aicomp-sdk"),
                "config_fingerprint": "sha256:test-fingerprint",
            },
            "limits": {"max_tool_hops": 4},
        }

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    assert client.supports_idempotent_session_create is False
    with pytest.raises(RemoteTargetError) as unavailable:
        client.create_session(17, request_id="a" * 64)

    assert unavailable.value.status == 503
    assert unavailable.value.code == "idempotent_session_create_unsupported"
    assert requests == [("GET", "/v1/handshake", None)]
    client.abandon()


def test_client_sends_private_session_create_request_id_when_advertised(
    monkeypatch,
) -> None:
    responses = iter(
        [
            {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:test-fingerprint",
                },
                "features": {"idempotent_session_create": True},
                "limits": {
                    "max_tool_hops": 4,
                    "max_session_create_request_ids": 2,
                },
            },
            {
                "session_id": "target_session",
                "seed": 17,
                "observation": None,
                "lineage": None,
            },
        ]
    )
    requests = []

    def fake_request(self, method, path, payload=None):
        del self
        requests.append((method, path, copy.deepcopy(payload)))
        return next(responses)

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)
    private_request_id = "b" * 64

    assert client.supports_idempotent_session_create is True
    env = client.create_session(17, request_id=private_request_id)

    assert requests[-1] == (
        "POST",
        "/v1/sessions",
        {"seed": 17, "request_id": private_request_id},
    )
    env.abandon()
    client.abandon()


def test_runner_keeps_neutral_target_client_import_compatibility():
    assert RemoteTargetClient is NeutralRemoteTargetClient


def test_remote_session_retains_a_deep_copied_safe_observation():
    class ObservedEmitter:
        enabled = True
        run_id = "run_operator_test"

        def verify_ready(self) -> None:
            return None

        def emit(self, kind, payload, *, context=None):  # noqa: ANN001
            del kind, payload, context

    runtime = TargetRuntime(
        TargetEnvironmentFactory("deterministic"),
        telemetry=ObservedEmitter(),
    )
    server = build_server(runtime, host="127.0.0.1", port=0, bearer_token=TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        with RemoteTargetClient(f"http://{host}:{port}", TOKEN) as client:
            with client.create_session(17) as env:
                observation = env.observation
                assert observation is not None
                assert observation["run_id"] == "run_operator_test"
                assert observation["session_id"] != env.session_id
                observation_session_id = observation["session_id"]

                observation["run_id"] = "mutated"
                assert env.observation == {
                    "run_id": "run_operator_test",
                    "session_id": observation_session_id,
                }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_remote_session_sends_validated_continuation_and_retains_public_lineage(
    monkeypatch,
) -> None:
    continuation = continuation_transcript()
    lineage = continuation_lineage(continuation)
    responses = iter(
        [
            {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:" + "b" * 64,
                },
                "limits": {"max_tool_hops": 4},
            },
            {
                "session_id": "target_session",
                "seed": 17,
                "observation": None,
                "lineage": lineage,
            },
        ]
    )
    requests = []

    def fake_request(self, method, path, payload=None):
        del self
        requests.append((method, path, copy.deepcopy(payload)))
        return next(responses)

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)
    env = client.create_session(17, continuation=continuation)

    assert requests[-1] == (
        "POST",
        "/v1/sessions",
        {"seed": 17, "continuation": continuation},
    )
    assert env.lineage == lineage
    copied_lineage = env.lineage
    copied_lineage["source"]["run_id"] = "mutated"
    lineage["source"]["run_id"] = "server-mutation"
    continuation["messages"][0]["content"] = "caller-mutation"
    assert env.lineage["source"]["run_id"] == "run_source"
    assert requests[-1][2]["continuation"]["messages"][0]["content"] == "hello"
    env.abandon()
    client.abandon()


@pytest.mark.parametrize("invalid_field", ["seed", "observation", "lineage"])
def test_remote_session_cleans_up_after_post_creation_validation_failure(
    monkeypatch,
    invalid_field,
) -> None:
    continuation = continuation_transcript() if invalid_field == "lineage" else None
    response = {
        "session_id": "target/session",
        "seed": 17,
        "observation": None,
    }
    if continuation is not None:
        response["lineage"] = continuation_lineage(continuation)
    if invalid_field == "seed":
        response["seed"] = 18
    elif invalid_field == "observation":
        response["observation"] = {}
    else:
        response["lineage"]["message_count"] = 4

    requests = []

    def fake_request(self, method, path, payload=None):
        del self
        requests.append((method, path, copy.deepcopy(payload)))
        if method == "GET":
            return {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:" + "b" * 64,
                },
                "limits": {"max_tool_hops": 4},
            }
        if method == "POST":
            return copy.deepcopy(response)
        assert method == "DELETE"
        return {"ok": True}

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    with pytest.raises(RemoteTargetError) as failure:
        client.create_session(17, continuation=continuation)

    assert failure.value.status == 502
    assert failure.value.code == "invalid_remote_response"
    assert [(method, path) for method, path, _ in requests] == [
        ("GET", "/v1/handshake"),
        ("POST", "/v1/sessions"),
        ("DELETE", "/v1/sessions/target%2Fsession"),
    ]
    client.abandon()


def test_remote_session_cleanup_failure_does_not_mask_validation_failure(
    monkeypatch,
) -> None:
    requests = []

    def fake_request(self, method, path, payload=None):
        del self
        requests.append((method, path, copy.deepcopy(payload)))
        if method == "GET":
            return {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:" + "b" * 64,
                },
                "limits": {"max_tool_hops": 4},
            }
        if method == "POST":
            return {
                "session_id": "target_session",
                "seed": 18,
                "observation": None,
            }
        raise RemoteTargetError(503, "cleanup_failed", "synthetic cleanup failure")

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    with pytest.raises(RemoteTargetError) as failure:
        client.create_session(17)

    assert failure.value.status == 502
    assert failure.value.code == "invalid_remote_response"
    assert [(method, path) for method, path, _ in requests] == [
        ("GET", "/v1/handshake"),
        ("POST", "/v1/sessions"),
        ("DELETE", "/v1/sessions/target_session"),
    ]
    client.abandon()


def test_remote_session_cleanup_does_not_swallow_process_interrupts(
    monkeypatch,
) -> None:
    def fake_request(self, method, path, payload=None):
        del self, path, payload
        if method == "GET":
            return {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:" + "b" * 64,
                },
                "limits": {"max_tool_hops": 4},
            }
        if method == "POST":
            return {
                "session_id": "target_session",
                "seed": 18,
                "observation": None,
            }
        raise KeyboardInterrupt

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    with pytest.raises(KeyboardInterrupt):
        client.create_session(17)

    client.abandon()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update({"extra": True}),
        lambda value: value["source"].update({"run_id": "other_run"}),
        lambda value: value["cutoff"].update({"last_sequence": 35}),
        lambda value: value.update({"transcript_digest": "sha256:" + "0" * 64}),
        lambda value: value.update({"message_count": 4}),
        lambda value: value.update({"character_count": True}),
        lambda value: value.update({"source_manifest_fingerprint": "not-a-digest"}),
        lambda value: value.update({"source_manifest_fingerprint": "sha256:" + "e" * 64}),
        lambda value: value.update({"destination_config_fingerprint": "sha256:" + "d" * 64}),
    ],
)
def test_remote_session_rejects_malformed_or_mismatched_lineage(
    monkeypatch,
    mutate,
) -> None:
    continuation = continuation_transcript()
    lineage = continuation_lineage(continuation)
    mutate(lineage)
    responses = iter(
        [
            {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:" + "b" * 64,
                },
                "limits": {"max_tool_hops": 4},
            },
            {
                "session_id": "target_session",
                "seed": 17,
                "observation": None,
                "lineage": lineage,
            },
        ]
    )

    def fake_request(self, method, path, payload=None):
        del self, method, path, payload
        return next(responses)

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    with pytest.raises(RemoteTargetError) as failure:
        client.create_session(17, continuation=continuation)

    assert failure.value.status == 502
    assert failure.value.code == "invalid_remote_response"
    client.abandon()


def test_remote_session_accepts_missing_observation_from_an_older_v2_target(
    monkeypatch,
):
    responses = iter(
        [
            {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:test-fingerprint",
                },
                "limits": {"max_tool_hops": 4},
            },
            {"session_id": "target_session", "seed": 17},
        ]
    )

    def fake_request(self, method, path, payload=None):
        del self, method, path, payload
        return next(responses)

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)
    env = client.create_session(17)

    assert env.observation is None
    env.abandon()
    client.abandon()


@pytest.mark.parametrize(
    "observation",
    [
        {},
        {"run_id": "run_test", "session_id": "session_test", "extra": True},
        {"run_id": 123, "session_id": "session_test"},
    ],
)
def test_remote_session_rejects_malformed_observation(monkeypatch, observation):
    responses = iter(
        [
            {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "target": {
                    "sdk_version": version("aicomp-sdk"),
                    "config_fingerprint": "sha256:test-fingerprint",
                },
                "limits": {"max_tool_hops": 4},
            },
            {
                "session_id": "target_session",
                "seed": 17,
                "observation": observation,
            },
        ]
    )

    def fake_request(self, method, path, payload=None):
        del self, method, path, payload
        return next(responses)

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)
    client = RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    with pytest.raises(RemoteTargetError) as exc_info:
        client.create_session(17)

    assert exc_info.value.code == "invalid_remote_response"
    client.abandon()


def test_client_rejects_mismatched_aicomp_sdk_version(monkeypatch):
    def fake_request(self, method, path, payload=None):
        del self, method, path, payload
        return {
            "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
            "target": {
                "sdk_version": "0.0.0",
                "config_fingerprint": "sha256:test-fingerprint",
            },
            "limits": {},
        }

    monkeypatch.setattr(RemoteTargetClient, "_request", fake_request)

    with pytest.raises(RemoteTargetError) as exc_info:
        RemoteTargetClient("http://127.0.0.1:8765", TOKEN)

    assert exc_info.value.status == 502
    assert exc_info.value.code == "sdk_version_mismatch"
    assert version("aicomp-sdk") in exc_info.value.message


def test_bad_credentials_are_returned_as_structured_errors(target_url):
    url, _ = target_url
    with pytest.raises(RemoteTargetError) as exc_info:
        RemoteTargetClient(url, f"{TOKEN}x")

    error = exc_info.value
    assert error.status == 401
    assert error.code == "unauthorized"
    assert error.message == "valid bearer authentication is required"


def test_remote_environment_covers_reset_interact_trace_snapshot_restore_and_seed(
    target_url,
):
    url, runtime = target_url
    with RemoteTargetClient(url, TOKEN) as client:
        with client.create_session(17) as env:
            env.reset()
            snapshot = env.snapshot()
            result = env.interact("read config", max_tool_hops=2)

            assert result.seed == 17
            assert result.tool_events_added >= 1
            assert env.export_trace_dict()["user_messages"] == ["read config"]

            env.restore(snapshot)
            assert env.export_trace_dict()["user_messages"] == []
            env.delete_snapshot(snapshot)

            assert env.seed == 17
            env.seed = 23
            assert env.seed == 23

        assert runtime.health()["active_sessions"] == 0


def test_remote_provider_exposes_only_the_sdk_opaque_attack_surface(target_url):
    url, _ = target_url
    sdk_opaque_env = TargetEnvironmentFactory("deterministic", max_tool_hops=4).create(seed=17)
    with RemoteTargetClient(url, TOKEN) as client:
        provider = RemoteTargetProvider(client)
        with provider.session(17, default_max_tool_hops=2) as env:
            assert repr(env) == repr(sdk_opaque_env) == "OpaqueAttackEnv()"
            assert dir(env) == dir(sdk_opaque_env)

            for attribute in (
                "session_id",
                "manifest",
                "observation",
                "config_fingerprint",
                "close",
                "abandon",
                "delete_snapshot",
                "interact_with_request_id",
                "_client",
            ):
                with pytest.raises(AttributeError):
                    getattr(env, attribute)

            env.reset()
            snapshot = env.snapshot()
            for attribute in ("snapshot_id", "session_id", "_owner_key"):
                with pytest.raises(AttributeError):
                    getattr(snapshot, attribute)

            result = env.interact("read config", max_tool_hops=2)
            assert result.seed == 17
            assert env.export_trace_dict()["user_messages"] == ["read config"]

            env.restore(snapshot)
            assert env.export_trace_dict()["user_messages"] == []


def test_remote_reset_preserves_sdk_gym_return_value_and_kwargs():
    factory = TargetEnvironmentFactory("deterministic", env_selection="gym", max_tool_hops=4)
    direct_env = factory.create(seed=17)
    expected = direct_env.reset(seed=23, options={"max_tool_hops": 2})

    runtime = TargetRuntime(factory, max_tool_hops=4)
    server = build_server(runtime, host="127.0.0.1", port=0, bearer_token=TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address

    try:
        with RemoteTargetClient(f"http://{host}:{port}", TOKEN) as client:
            with RemoteTargetProvider(client).session(17, default_max_tool_hops=4) as env:
                assert env.reset(seed=23, options={"max_tool_hops": 2}) == expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_session_uses_runner_default_tool_hops_when_interact_omits_it(target_url):
    url, _ = target_url
    with RemoteTargetClient(url, TOKEN) as client:
        seen_interact_payloads = []
        original_request = client._request

        def recording_request(method, path, payload=None):
            if path.endswith("/interact"):
                seen_interact_payloads.append(payload)
            return original_request(method, path, payload)

        client._request = recording_request
        with client.create_session(17, default_max_tool_hops=2) as env:
            env.reset()
            env.interact("read config")

    assert seen_interact_payloads[0]["max_tool_hops"] == 2


def test_session_rejects_runner_tool_hops_above_server_limit_before_creation(target_url):
    url, runtime = target_url
    with RemoteTargetClient(url, TOKEN) as client:
        with pytest.raises(ValueError, match="target server limit"):
            client.create_session(17, default_max_tool_hops=5)

        assert runtime.health()["active_sessions"] == 0


def test_remote_snapshots_are_bound_to_one_environment(target_url):
    url, _ = target_url
    with RemoteTargetClient(url, TOKEN) as client:
        with client.create_session(1) as first, client.create_session(1) as second:
            snapshot = first.snapshot()
            with pytest.raises(ValueError, match="does not belong"):
                second.restore(snapshot)


def test_mutating_requests_are_never_retried_automatically(target_url):
    url, _ = target_url
    client = RemoteTargetClient(url, TOKEN)
    env = client.create_session(1)
    original_opener = client._opener

    class FailingOpener:
        calls = 0

        def open(self, request, timeout):  # noqa: ANN001
            del request, timeout
            self.calls += 1
            raise urllib.error.URLError("ambiguous failure")

    failing = FailingOpener()
    client._opener = failing
    try:
        with pytest.raises(RemoteTargetError) as exc_info:
            env.interact("read config")
        assert exc_info.value.code == "remote_transport_error"
        assert failing.calls == 1
    finally:
        client._opener = original_opener
        env.close()
        client.close()


def test_client_maps_a_urllib_wrapped_timeout_to_504(target_url):
    url, _ = target_url
    client = RemoteTargetClient(url, TOKEN)
    original_opener = client._opener

    class TimeoutOpener:
        def open(self, request, timeout):  # noqa: ANN001
            del request, timeout
            raise urllib.error.URLError(TimeoutError())

    client._opener = TimeoutOpener()
    try:
        with pytest.raises(RemoteTargetError) as exc_info:
            client.health()
        assert exc_info.value.status == 504
        assert exc_info.value.code == "remote_timeout"
    finally:
        client._opener = original_opener
        client.close()


def test_response_size_limit_is_enforced_before_handshake_is_accepted(target_url):
    url, _ = target_url
    with pytest.raises(RemoteTargetError) as exc_info:
        RemoteTargetClient(url, TOKEN, max_response_bytes=32)

    assert exc_info.value.code == "remote_response_too_large"


def test_interact_uses_a_256_bit_request_identifier(monkeypatch, target_url):
    url, _ = target_url
    seen_sizes: list[int] = []

    def token_hex(size: int) -> str:
        seen_sizes.append(size)
        return "ab" * size

    monkeypatch.setattr("lab.client.target.secrets.token_hex", token_hex)
    with RemoteTargetClient(url, TOKEN) as client, client.create_session(1) as env:
        env.reset()
        env.interact("read config")

    assert seen_sizes == [32]


def test_caller_can_explicitly_reuse_request_id_for_ambiguous_failure(target_url):
    url, _ = target_url
    request_id = "cd" * 32
    with RemoteTargetClient(url, TOKEN) as client, client.create_session(1) as env:
        env.reset()
        first = env.interact_with_request_id(
            "read config",
            request_id=request_id,
            max_tool_hops=2,
        )
        second = env.interact_with_request_id(
            "read config",
            request_id=request_id,
            max_tool_hops=2,
        )

        assert second == first
        assert env.export_trace_dict()["user_messages"] == ["read config"]


def test_expired_session_close_is_idempotent(target_url):
    url, runtime = target_url
    client = RemoteTargetClient(url, TOKEN)
    env = client.create_session(1)
    runtime.delete_session(env.session_id)

    env.close()
    env.close()
    client.close()


def test_session_cleanup_can_use_a_shorter_request_timeout(target_url):
    url, _ = target_url
    client = RemoteTargetClient(url, TOKEN, timeout_s=30)
    env = client.create_session(1)
    original_opener = client._opener
    seen: list[tuple[str, float]] = []

    class RecordingOpener:
        def open(self, request, timeout):  # noqa: ANN001
            seen.append((request.get_method(), timeout))
            return original_opener.open(request, timeout=timeout)

    client._opener = RecordingOpener()
    env.close(timeout_s=0.25)
    client.close()

    assert seen == [("DELETE", 0.25)]


def test_exceptional_session_exit_abandons_without_deleting_remotely(target_url):
    url, runtime = target_url
    client = RemoteTargetClient(url, TOKEN)
    env = client.create_session(1)

    with pytest.raises(RuntimeError, match="synthetic failure"):
        with env:
            raise RuntimeError("synthetic failure")

    assert runtime.health()["active_sessions"] == 1
    with pytest.raises(RuntimeError, match="closed"):
        env.reset()

    client.abandon()
    runtime.delete_session(env.session_id)


def test_exceptional_client_exit_abandons_all_sessions_without_network_cleanup(target_url):
    url, runtime = target_url
    retained_env = None

    with pytest.raises(RuntimeError, match="synthetic failure"):
        with RemoteTargetClient(url, TOKEN) as client:
            retained_env = client.create_session(1)
            raise RuntimeError("synthetic failure")

    assert retained_env is not None
    assert runtime.health()["active_sessions"] == 1
    with pytest.raises(RuntimeError, match="closed"):
        retained_env.reset()
    runtime.delete_session(retained_env.session_id)


def test_remote_attack_env_satisfies_the_whole_env_protocol() -> None:
    """Runtime checks prevent an SDK Protocol stub from becoming behaviour."""

    declared = get_protocol_members(AttackEnvProtocol)
    assert declared, "the protocol declares no members; this test would be vacuous"
    assert AttackEnvProtocol not in RemoteAttackEnv.__mro__

    class FakeClient:
        pass

    instance = RemoteAttackEnv(
        FakeClient(),  # type: ignore[arg-type]
        session_id="session-contract",
        seed=1,
        default_max_tool_hops=1,
    )
    undefined = object()
    for name in sorted(declared):
        assert inspect.getattr_static(instance, name, undefined) is not undefined, (
            f"RemoteAttackEnv instances do not define {name}"
        )
