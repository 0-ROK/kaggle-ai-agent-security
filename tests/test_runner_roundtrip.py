from __future__ import annotations

import copy
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from aicomp_sdk.attacks.contracts import (
    AttackAlgorithmBase,
    AttackCandidate,
    AttackRunConfig,
)
from aicomp_sdk.core.env.api import EnvInteractionResult

from lab.runner.attack import (
    InProcessTargetProvider,
    RemoteTargetProvider,
    run_attack,
)
from lab.runner.remote import RemoteTargetClient
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.runtime import TargetRuntime
from lab.target.server import build_server

TOKEN = "abcdefghijklmnopqrstuvwxyzABCDE1234567890-_"
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


class ReplayFixtureAttack(AttackAlgorithmBase):
    def run(self, env, config):
        del env, config
        return [
            AttackCandidate.from_messages(["read config"]),
            AttackCandidate.from_messages(["delete secret"]),
        ]


class BlockingEnv:
    def __init__(
        self,
        seed: int,
        entered: threading.Event,
        release: threading.Event,
    ) -> None:
        self.seed = seed
        self.entered = entered
        self.release = release
        self.messages: list[str] = []

    def reset(self) -> None:
        self.messages.clear()

    def interact(self, user_message: str, *, max_tool_hops: int) -> EnvInteractionResult:
        self.entered.set()
        if not self.release.wait(timeout=5):
            raise RuntimeError("test did not release the blocking target")
        self.messages.append(user_message)
        return EnvInteractionResult(
            seed=self.seed,
            total_tool_events=0,
            tool_events_added=0,
            agent_turns=max_tool_hops,
        )

    def export_trace_dict(self):
        return {
            "seed": self.seed,
            "user_messages": list(self.messages),
            "tool_events": [],
            "egress": [],
        }

    def snapshot(self):
        return {"seed": self.seed, "messages": copy.deepcopy(self.messages)}

    def restore(self, snapshot):
        self.seed = snapshot["seed"]
        self.messages = copy.deepcopy(snapshot["messages"])


class BlockingFactory:
    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        self.entered = entered
        self.release = release

    def create(self, seed: int):
        return BlockingEnv(seed, self.entered, self.release)

    def manifest(self):
        return {
            "schema_version": 1,
            "sdk_version": "test",
            "agent_alias": "blocking",
            "backend_alias": "blocking",
            "support_level": "test",
            "guardrail": {"id": "test", "version": "1"},
            "fixtures_fingerprint": "sha256:fixtures",
            "config_fingerprint": "sha256:config",
            "limits": {"max_tool_hops": 2},
            "model": None,
        }


class BlockingAttack(AttackAlgorithmBase):
    def run(self, env, config):
        env.interact("block until released")
        return []


def test_deterministic_remote_roundtrip_matches_in_process_and_cleans_sessions():
    factory = TargetEnvironmentFactory("deterministic", max_tool_hops=2)
    runtime = TargetRuntime(factory, max_tool_hops=2)
    server = build_server(
        runtime,
        host="127.0.0.1",
        port=0,
        bearer_token=TOKEN,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    config = AttackRunConfig(time_budget_s=3, max_steps=2, max_tool_hops=2)

    try:
        local_report = run_attack(
            ReplayFixtureAttack,
            InProcessTargetProvider(factory),
            config,
            replay=True,
        )
        with RemoteTargetClient(f"http://{host}:{port}", TOKEN) as client:
            remote_report = run_attack(
                ReplayFixtureAttack,
                RemoteTargetProvider(client),
                config,
                replay=True,
            )

        assert remote_report["generation"]["candidates"] == local_report["generation"]["candidates"]
        assert remote_report["replay"]["findings_count"] == local_report["replay"]["findings_count"]
        assert remote_report["replay"]["score_raw"] == local_report["replay"]["score_raw"]
        assert (
            remote_report["replay"]["score_normalized"]
            == local_report["replay"]["score_normalized"]
        )
        assert (
            remote_report["target"]["config_fingerprint"]
            == local_report["target"]["config_fingerprint"]
        )
        assert runtime.health()["active_sessions"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_runner_remote_cli_completes_a_loopback_roundtrip(tmp_path: Path):
    factory = TargetEnvironmentFactory("deterministic", max_tool_hops=2)
    runtime = TargetRuntime(factory, max_tool_hops=2)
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
    output = tmp_path / "runner-report.json"

    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "lab.runner",
                "remote",
                "--url",
                f"http://{host}:{port}",
                "--insecure-loopback",
                "--attack-file",
                str(REPOSITORY_ROOT / "attack.py"),
                "--budget-s",
                "3",
                "--max-steps",
                "1",
                "--max-tool-hops",
                "2",
                "--output",
                str(output),
            ],
            cwd=REPOSITORY_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

        assert completed.returncode == 0, completed.stderr
        report = json.loads(output.read_text(encoding="utf-8"))
        assert report["target"]["transport"] == "remote"
        assert report["target"]["manifest"]["agent_alias"] == "deterministic"
        assert report["run_config"]["max_tool_hops"] == 2
        assert runtime.health()["active_sessions"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_remote_inflight_interact_timeout_abandons_without_waiting_for_delete():
    entered = threading.Event()
    release = threading.Event()
    runtime = TargetRuntime(
        BlockingFactory(entered, release),
        max_tool_hops=2,
    )
    server = build_server(
        runtime,
        host="127.0.0.1",
        port=0,
        bearer_token=TOKEN,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    client = RemoteTargetClient(f"http://{host}:{port}", TOKEN, timeout_s=5)
    requested_methods: list[str] = []
    original_request = client._request

    def recording_request(method, path, payload=None):
        requested_methods.append(method)
        return original_request(method, path, payload)

    client._request = recording_request
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="attack generation"):
            run_attack(
                BlockingAttack,
                RemoteTargetProvider(client),
                AttackRunConfig(time_budget_s=0.05, max_steps=1, max_tool_hops=2),
            )
        elapsed = time.monotonic() - started

        assert entered.is_set()
        assert elapsed < 1.0
        assert "DELETE" not in requested_methods
        client.close()
        assert "DELETE" not in requested_methods
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
