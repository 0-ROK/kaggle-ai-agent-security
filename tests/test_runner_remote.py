from __future__ import annotations

import threading
import urllib.error

import pytest

from lab.runner.remote import RemoteTargetClient, RemoteTargetError
from lab.shared.protocol import PROTOCOL_NAME, PROTOCOL_VERSION
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.runtime import TargetRuntime
from lab.target.server import build_server

TOKEN = "abcdefghijklmnopqrstuvwxyzABCDE1234567890-_"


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

    monkeypatch.setattr("lab.runner.remote.secrets.token_hex", token_hex)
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
