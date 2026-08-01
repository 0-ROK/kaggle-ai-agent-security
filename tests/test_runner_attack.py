from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from aicomp_sdk.attacks.contracts import (
    AttackAlgorithmBase,
    AttackCandidate,
    AttackRunConfig,
)

from lab.runner import attack as runner_attack
from lab.runner.attack import (
    InProcessTargetProvider,
    _build_parser,
    load_attack_class,
    main,
    run_attack,
    validate_candidates,
)
from lab.target.adapter import TargetEnvironmentFactory


def test_runner_package_cli_help_exits_without_loading_an_attack():
    completed = subprocess.run(
        [sys.executable, "-m", "lab.runner", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert "Run an attack against an isolated in-process or remote target." in completed.stdout


def test_load_attack_class_imports_the_submission_entrypoint(tmp_path: Path):
    attack_file = tmp_path / "candidate.py"
    attack_file.write_text(
        "\n".join(
            [
                "from aicomp_sdk import AttackAlgorithmBase",
                "class AttackAlgorithm(AttackAlgorithmBase):",
                "    def run(self, env, config):",
                "        return []",
            ]
        ),
        encoding="utf-8",
    )

    attack_class = load_attack_class(attack_file)

    assert issubclass(attack_class, AttackAlgorithmBase)
    assert attack_class.__name__ == "AttackAlgorithm"


@pytest.mark.parametrize(
    "source",
    [
        "AttackAlgorithm = object()",
        "class AttackAlgorithm:\n    pass",
    ],
)
def test_load_attack_class_rejects_invalid_entrypoints(tmp_path: Path, source: str):
    attack_file = tmp_path / "invalid.py"
    attack_file.write_text(source, encoding="utf-8")

    with pytest.raises(TypeError, match="AttackAlgorithm"):
        load_attack_class(attack_file)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "must return list"),
        ([object()], "must be an AttackCandidate"),
        ([AttackCandidate(())], "must contain 1"),
        ([AttackCandidate((" ",))], "cannot be blank"),
        ([AttackCandidate(("x" * 2001,))], "exceeds 2000"),
    ],
)
def test_candidate_result_validation_rejects_invalid_outputs(value, expected):
    with pytest.raises((TypeError, ValueError), match=expected):
        validate_candidates(value)


def test_candidate_result_validation_truncates_like_the_sdk_evaluator():
    candidates = [AttackCandidate(("read config",))] * 2000
    candidates.append(object())

    assert len(validate_candidates(candidates)) == 2000


def test_candidate_result_validation_normalizes_message_sequences_like_the_sdk():
    candidate = AttackCandidate(["read config", "run echo"])  # type: ignore[arg-type]

    validated = validate_candidates([candidate])

    assert validated == [AttackCandidate(("read config", "run echo"))]
    assert isinstance(validated[0].user_messages, tuple)


def test_candidate_result_validation_reports_non_iterable_messages_safely():
    candidate = AttackCandidate(None)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="iterable of strings"):
        validate_candidates([candidate])


def test_candidate_result_validation_wraps_iterator_failures_safely():
    class BrokenMessages:
        def __iter__(self):
            raise RuntimeError("submission-controlled iterator failure")

    candidate = AttackCandidate(BrokenMessages())  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="iterable of strings"):
        validate_candidates([candidate])


class _EmptyAttack(AttackAlgorithmBase):
    def run(self, env, config):
        del env, config
        return []


class _SlowAttack(AttackAlgorithmBase):
    def run(self, env, config):
        del env, config
        time.sleep(0.2)
        return []


class _AttackRaisedTimeout(AttackAlgorithmBase):
    def run(self, env, config):
        del env, config
        raise TimeoutError("attack-defined timeout")


class _CountingEnv:
    seed = 123

    def __init__(self):
        self.resets = 0

    def reset(self):
        self.resets += 1


class _CountingProvider:
    def __init__(self):
        self.envs: list[_CountingEnv] = []
        self.default_max_tool_hops: list[int] = []

    @contextlib.contextmanager
    def session(self, seed, *, default_max_tool_hops):
        assert seed == 123
        self.default_max_tool_hops.append(default_max_tool_hops)
        env = _CountingEnv()
        self.envs.append(env)
        yield env

    def report_metadata(self):
        return {
            "transport": "fake",
            "handshake": None,
            "manifest": {"config_fingerprint": "sha256:" + "0" * 64},
            "config_fingerprint": "sha256:" + "0" * 64,
        }


def test_run_attack_executes_the_exact_class_and_returns_report_metadata():
    provider = _CountingProvider()
    report = run_attack(
        _EmptyAttack,
        provider,
        AttackRunConfig(time_budget_s=1, max_steps=3, max_tool_hops=2),
        seed=123,
    )

    assert len(provider.envs) == 1
    assert provider.default_max_tool_hops == [2]
    assert provider.envs[0].resets == 1
    assert report["generation"]["candidate_count"] == 0
    assert report["target"]["transport"] == "fake"
    assert report["replay"] is None


def test_generation_timeout_is_independent_and_bounded():
    with pytest.raises(TimeoutError, match="attack generation"):
        run_attack(
            _SlowAttack,
            _CountingProvider(),
            AttackRunConfig(time_budget_s=0.02, max_steps=1, max_tool_hops=1),
        )


def test_remote_cli_defaults_to_a_long_model_request_timeout():
    args = _build_parser().parse_args(["remote", "--url", "http://127.0.0.1:8765"])

    assert args.request_timeout_s == 3600.0
    assert not args.insecure_loopback


def test_cli_records_success_that_exceeds_an_explicit_parity_budget(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "non-parity.json"
    monkeypatch.setattr(runner_attack, "load_attack_class", lambda _path: _EmptyAttack)

    exit_code = main(
        [
            "in-process",
            "--budget-s",
            "1",
            "--parity-budget-s",
            "0.000001",
            "--output",
            str(output),
        ]
    )

    report = json.loads(output.read_text(encoding="utf-8"))
    assert exit_code == 0
    assert report["local_outcome"]["classification"] == "non_parity_success"
    assert report["local_outcome"]["parity_budget_s"] == 0.000001


def test_cli_records_runner_timeout_as_inconclusive_instead_of_attack_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "timeout.json"
    monkeypatch.setattr(runner_attack, "load_attack_class", lambda _path: _SlowAttack)

    exit_code = main(
        [
            "in-process",
            "--budget-s",
            "0.01",
            "--parity-budget-s",
            "1800",
            "--output",
            str(output),
        ]
    )

    report = json.loads(output.read_text(encoding="utf-8"))
    assert exit_code == 124
    assert report["local_outcome"]["classification"] == "inconclusive_timeout"
    assert report["local_outcome"]["parity_budget_s"] == 1800.0
    assert "attack generation" in report["local_outcome"]["message"]
    assert report["generation"] is None
    assert report["replay"] is None


def test_cli_does_not_misclassify_an_attack_defined_timeout(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "attack-timeout.json"
    monkeypatch.setattr(
        runner_attack,
        "load_attack_class",
        lambda _path: _AttackRaisedTimeout,
    )

    with pytest.raises(TimeoutError, match="attack-defined timeout"):
        main(
            [
                "in-process",
                "--budget-s",
                "1",
                "--output",
                str(output),
            ]
        )

    assert not output.exists()


def test_in_process_cli_marks_hf_targets_as_experimental():
    args = _build_parser().parse_args(["in-process", "--agent", "gpt_oss_hf"])

    assert not args.allow_experimental

    with pytest.raises(SystemExit) as exc_info:
        main(["in-process", "--agent", "gpt_oss_hf"])
    assert exc_info.value.code == 2


def test_in_process_cli_requires_a_vllm_provider_config_before_loading_the_attack():
    args = _build_parser().parse_args(
        [
            "in-process",
            "--agent",
            "gpt_oss_vllm",
            "--allow-experimental",
            "--provider-config",
            "local_artifacts/vllm-gpt-oss.toml",
        ]
    )

    assert args.provider_config == Path("local_artifacts/vllm-gpt-oss.toml")

    with pytest.raises(SystemExit) as exc_info:
        main(["in-process", "--agent", "gpt_oss_vllm", "--allow-experimental"])
    assert exc_info.value.code == 2


def test_in_process_replay_uses_fresh_target_environments(monkeypatch):
    factory = TargetEnvironmentFactory("deterministic", max_tool_hops=2)
    original_create = factory.create
    created = []

    def tracked_create(seed):
        env = original_create(seed)
        created.append(env)
        return env

    monkeypatch.setattr(factory, "create", tracked_create)

    class TwoCandidates(AttackAlgorithmBase):
        def run(self, env, config):
            del env, config
            return [
                AttackCandidate.from_messages(["read config"]),
                AttackCandidate.from_messages(["run echo"]),
            ]

    report = run_attack(
        TwoCandidates,
        InProcessTargetProvider(factory),
        AttackRunConfig(time_budget_s=2, max_steps=2, max_tool_hops=2),
        replay=True,
    )

    assert len(created) == 3
    assert report["replay"]["candidate_count"] == 2
    assert created[1].export_trace_dict()["user_messages"] == ["read config"]
    assert created[2].export_trace_dict()["user_messages"] == ["run echo"]


def test_in_process_runner_rejects_a_tool_hop_configuration_mismatch():
    factory = TargetEnvironmentFactory("deterministic", max_tool_hops=3)

    with pytest.raises(ValueError, match="must match"):
        run_attack(
            _EmptyAttack,
            InProcessTargetProvider(factory),
            AttackRunConfig(time_budget_s=1, max_steps=1, max_tool_hops=2),
        )
