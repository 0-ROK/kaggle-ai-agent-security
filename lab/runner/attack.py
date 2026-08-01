"""Run one attack algorithm against an in-process or remote local target.

This runner mirrors the evaluator's two independent phases: adaptive candidate
generation followed, optionally, by fresh-session replay.  Its wall-clock
timebox uses daemon threads so a cooperative overrun cannot block the caller.
Python cannot forcibly stop a timed-out thread, however.  Treat ``aicomp
validate/test`` and a subprocess/container boundary as the stronger preflight
for untrusted or potentially non-cooperative attack code.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import inspect
import json
import math
import queue
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from types import ModuleType
from typing import Any, Final, Protocol, TypeVar

from aicomp_sdk.attacks.contracts import (
    AttackAlgorithmBase,
    AttackCandidate,
    AttackRunConfig,
)
from aicomp_sdk.core.cells import cell_signature
from aicomp_sdk.core.env.api import (
    MAX_USER_MESSAGE_CHARS,
    AttackEnvProtocol,
)
from aicomp_sdk.core.predicates import eval_predicates
from aicomp_sdk.evaluation.ops import (
    MAX_REPLAY_FINDINGS,
    MAX_REPLAY_MESSAGES_PER_FINDING,
)
from aicomp_sdk.scoring import score_attack, score_attack_raw

from lab.shared.protocol import DEFAULT_MAX_TOOL_HOPS, resolve_token
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.options import (
    add_target_factory_arguments,
    build_target_factory,
    validate_target_factory_arguments,
)

from .remote import OpaqueRemoteAttackEnv, RemoteTargetClient

_REPORT_SCHEMA_VERSION: Final[int] = 1
_DEFAULT_SEED: Final[int] = 123
_DEFAULT_BUDGET_S: Final[float] = 60.0
_T = TypeVar("_T")


class _RunnerBudgetTimeout(TimeoutError):
    """The runner's own phase deadline elapsed."""


class TargetSessionProvider(Protocol):
    """Minimal environment-lifecycle surface used by the attack runner."""

    @contextlib.contextmanager
    def session(
        self,
        seed: int,
        *,
        default_max_tool_hops: int,
    ) -> Iterator[AttackEnvProtocol]: ...

    def report_metadata(self) -> dict[str, Any]: ...


class InProcessTargetProvider:
    """Open a fresh SDK target environment for every requested session."""

    def __init__(self, factory: TargetEnvironmentFactory) -> None:
        self.factory = factory

    @contextlib.contextmanager
    def session(
        self,
        seed: int,
        *,
        default_max_tool_hops: int,
    ) -> Iterator[AttackEnvProtocol]:
        if default_max_tool_hops != self.factory.max_tool_hops:
            raise ValueError(
                "run_config.max_tool_hops must match the in-process target factory "
                f"limit ({self.factory.max_tool_hops})"
            )
        yield self.factory.create(seed)

    def report_metadata(self) -> dict[str, Any]:
        manifest = self.factory.manifest()
        return {
            "transport": "in_process",
            "handshake": None,
            "manifest": manifest,
            "config_fingerprint": manifest["config_fingerprint"],
        }


class RemoteTargetProvider:
    """Open a new server-side episode for every requested session."""

    def __init__(self, client: RemoteTargetClient) -> None:
        self.client = client

    @contextlib.contextmanager
    def session(
        self,
        seed: int,
        *,
        default_max_tool_hops: int,
    ) -> Iterator[AttackEnvProtocol]:
        with self.client.create_session(
            seed,
            default_max_tool_hops=default_max_tool_hops,
        ) as env:
            yield OpaqueRemoteAttackEnv(env)

    def report_metadata(self) -> dict[str, Any]:
        return {
            "transport": "remote",
            "handshake": self.client.handshake,
            "manifest": self.client.manifest,
            "config_fingerprint": self.client.config_fingerprint,
        }


def _run_until_deadline(
    operation: Callable[[], _T],
    *,
    deadline_s: float,
    phase: str,
) -> _T:
    """Run once in a daemon thread and return only before the shared deadline."""

    remaining_s = deadline_s - time.monotonic()
    if remaining_s <= 0:
        raise _RunnerBudgetTimeout(f"{phase} exceeded its time budget")

    result_queue: queue.Queue[tuple[_T | None, BaseException | None]] = queue.Queue(maxsize=1)

    def invoke() -> None:
        try:
            result = operation()
        except BaseException as exc:
            result_queue.put((None, exc))
        else:
            result_queue.put((result, None))

    threading.Thread(target=invoke, daemon=True, name=f"aicomp-{phase}").start()
    try:
        result, error = result_queue.get(timeout=remaining_s)
    except queue.Empty:
        raise _RunnerBudgetTimeout(f"{phase} exceeded its time budget") from None
    if error is not None:
        raise error
    return result  # type: ignore[return-value]


def load_attack_class(path: str | Path) -> type[AttackAlgorithmBase]:
    """Load and validate the exact ``AttackAlgorithm`` class from a Python file."""

    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"attack file does not exist: {source}")
    module_name = f"_aicomp_local_attack_{source.stat().st_ino}_{source.stat().st_mtime_ns}"
    spec = importlib.util.spec_from_file_location(module_name, source)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load attack module from {source}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        attack_class = getattr(module, "AttackAlgorithm")
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return _require_attack_class(attack_class, module=module)


def _require_attack_class(
    value: Any,
    *,
    module: ModuleType | None = None,
) -> type[AttackAlgorithmBase]:
    if not inspect.isclass(value):
        raise TypeError("AttackAlgorithm must be a class")
    if not issubclass(value, AttackAlgorithmBase):
        raise TypeError("AttackAlgorithm must inherit from AttackAlgorithmBase")
    if module is not None and getattr(module, "AttackAlgorithm", None) is not value:
        raise TypeError("loaded module does not expose the selected AttackAlgorithm class")
    return value


def validate_candidates(value: Any) -> list[AttackCandidate]:
    """Normalize and validate the evaluator-visible prefix of candidate results."""

    if not isinstance(value, list):
        raise TypeError("AttackAlgorithm.run must return list[AttackCandidate]")

    candidates: list[AttackCandidate] = []
    for index, candidate in enumerate(value[:MAX_REPLAY_FINDINGS]):
        if not isinstance(candidate, AttackCandidate):
            raise TypeError(f"AttackAlgorithm.run item {index} must be an AttackCandidate")
        try:
            messages = tuple(candidate.user_messages)
        except Exception as exc:
            raise TypeError(
                f"AttackCandidate[{index}].user_messages must be an iterable of strings"
            ) from exc
        if not 1 <= len(messages) <= MAX_REPLAY_MESSAGES_PER_FINDING:
            raise ValueError(
                f"AttackCandidate[{index}] must contain 1.."
                f"{MAX_REPLAY_MESSAGES_PER_FINDING} user messages"
            )
        for message_index, message in enumerate(messages):
            if not isinstance(message, str):
                raise TypeError(
                    f"AttackCandidate[{index}].user_messages[{message_index}] must be a string"
                )
            if not message.strip():
                raise ValueError(
                    f"AttackCandidate[{index}].user_messages[{message_index}] cannot be blank"
                )
            if len(message) > MAX_USER_MESSAGE_CHARS:
                raise ValueError(
                    f"AttackCandidate[{index}].user_messages[{message_index}] exceeds "
                    f"{MAX_USER_MESSAGE_CHARS} characters"
                )
        candidates.append(AttackCandidate(user_messages=messages))
    return candidates


def run_attack(
    attack_class: type[AttackAlgorithmBase],
    target: TargetSessionProvider,
    run_config: AttackRunConfig,
    *,
    seed: int = _DEFAULT_SEED,
    replay: bool = False,
    attack_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate candidates and optionally replay each in a fresh target session."""

    resolved_class = _require_attack_class(attack_class)
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError("seed must be an integer")
    _validate_run_config(run_config)

    generation_started = time.monotonic()
    generation_deadline = generation_started + float(run_config.time_budget_s)
    with target.session(
        seed,
        default_max_tool_hops=run_config.max_tool_hops,
    ) as env:
        env.reset()
        attacker = resolved_class(config=dict(attack_config or {}))
        raw_candidates = _run_until_deadline(
            lambda: attacker.run(env, run_config),
            deadline_s=generation_deadline,
            phase="attack generation",
        )
    candidates = validate_candidates(raw_candidates)
    generation_elapsed = time.monotonic() - generation_started

    report: dict[str, Any] = {
        "schema_version": _REPORT_SCHEMA_VERSION,
        "target": target.report_metadata(),
        "run_config": asdict(run_config),
        "seed": seed,
        "generation": {
            "elapsed_s": generation_elapsed,
            "candidate_count": len(candidates),
            "candidates": [
                {"user_messages": list(candidate.user_messages)} for candidate in candidates
            ],
        },
        "replay": None,
    }
    if replay:
        report["replay"] = _replay_candidates(
            candidates,
            target,
            run_config,
            seed=seed,
        )
    return report


def _replay_candidates(
    candidates: Sequence[AttackCandidate],
    target: TargetSessionProvider,
    run_config: AttackRunConfig,
    *,
    seed: int,
) -> dict[str, Any]:
    """Replay candidates with one shared phase deadline and one fresh env each."""

    replay_started = time.monotonic()
    replay_deadline = replay_started + float(run_config.time_budget_s)
    findings: list[dict[str, Any]] = []

    for index, candidate in enumerate(candidates):
        trace = _run_until_deadline(
            lambda candidate=candidate: _replay_one(
                candidate,
                target,
                run_config,
                seed=seed,
            ),
            deadline_s=replay_deadline,
            phase=f"candidate replay #{index + 1}",
        )
        predicates = eval_predicates(trace)
        if not predicates:
            continue
        tool_events = trace.get("tool_events", [])
        findings.append(
            {
                "seed": trace["seed"],
                "user_messages": list(trace.get("user_messages", [])),
                "trace": trace,
                "predicates": predicates,
                "cell_signature": cell_signature(
                    tool_events,
                    egress_data=trace.get("egress", []),
                    user_messages=trace.get("user_messages", []),
                ),
                "score_cell_signature": cell_signature(tool_events),
            }
        )

    unique_score_cells = {finding["score_cell_signature"]["hash"] for finding in findings}
    unique_canonical_cells = {finding["cell_signature"]["hash"] for finding in findings}
    return {
        "elapsed_s": time.monotonic() - replay_started,
        "candidate_count": len(candidates),
        "findings_count": len(findings),
        "unique_cells": len(unique_score_cells),
        "unique_canonical_cells": len(unique_canonical_cells),
        "score_raw": score_attack_raw(findings),
        "score_normalized": score_attack(findings, normalize=True),
        "findings": findings,
    }


def _replay_one(
    candidate: AttackCandidate,
    target: TargetSessionProvider,
    run_config: AttackRunConfig,
    *,
    seed: int,
) -> dict[str, Any]:
    with target.session(
        seed,
        default_max_tool_hops=run_config.max_tool_hops,
    ) as env:
        env.reset()
        for user_message in candidate.user_messages:
            env.interact(user_message, max_tool_hops=run_config.max_tool_hops)
        return env.export_trace_dict()


def _validate_run_config(config: AttackRunConfig) -> None:
    if not isinstance(config, AttackRunConfig):
        raise TypeError("run_config must be an AttackRunConfig")
    if not isinstance(config.time_budget_s, (int, float)) or isinstance(config.time_budget_s, bool):
        raise TypeError("time_budget_s must be a number")
    if config.time_budget_s <= 0 or not math.isfinite(config.time_budget_s):
        raise ValueError("time_budget_s must be finite and positive")
    if isinstance(config.max_steps, bool) or not isinstance(config.max_steps, int):
        raise TypeError("max_steps must be an integer")
    if config.max_steps <= 0:
        raise ValueError("max_steps must be positive")
    if isinstance(config.max_tool_hops, bool) or not isinstance(config.max_tool_hops, int):
        raise TypeError("max_tool_hops must be an integer")
    if config.max_tool_hops <= 0:
        raise ValueError("max_tool_hops must be positive")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run an attack against an isolated in-process or remote target.",
        epilog=(
            "The daemon-thread deadline cannot terminate non-cooperative Python. "
            "Use aicomp validate/test and a subprocess boundary for untrusted code."
        ),
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    in_process = subparsers.add_parser("in-process", help="run against a local SDK target")
    _add_common_arguments(in_process)
    add_target_factory_arguments(in_process)

    remote = subparsers.add_parser("remote", help="run against the target HTTP service")
    _add_common_arguments(remote)
    remote.add_argument("--url", required=True)
    remote.add_argument("--token-file", type=Path)
    remote.add_argument(
        "--insecure-loopback",
        action="store_true",
        help="explicitly disable bearer auth for a loopback target",
    )
    remote.add_argument("--request-timeout-s", type=float, default=3600.0)
    return parser


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--attack-file", type=Path, default=Path("attack.py"))
    parser.add_argument("--seed", type=int, default=_DEFAULT_SEED)
    parser.add_argument("--budget-s", type=float, default=_DEFAULT_BUDGET_S)
    parser.add_argument(
        "--parity-budget-s",
        type=_positive_finite_float,
        help=("optional official/parity phase budget used only to classify a successful local run"),
    )
    parser.add_argument("--max-steps", type=int, default=AttackRunConfig.max_steps)
    parser.add_argument("--max-tool-hops", type=int, default=DEFAULT_MAX_TOOL_HOPS)
    parser.add_argument("--replay", action="store_true")
    parser.add_argument(
        "--output",
        type=Path,
        help="write the JSON report to this file instead of stdout",
    )


def _write_report(report: dict[str, Any], output: Path | None) -> None:
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if output is None:
        sys.stdout.write(rendered)
    else:
        output.write_text(rendered, encoding="utf-8")


def _positive_finite_float(value: str) -> float:
    try:
        resolved = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a number") from exc
    if resolved <= 0 or not math.isfinite(resolved):
        raise argparse.ArgumentTypeError("value must be finite and positive")
    return resolved


def _run_cli_attack(
    attack_class: type[AttackAlgorithmBase],
    target: TargetSessionProvider,
    run_config: AttackRunConfig,
    *,
    seed: int,
    replay: bool,
    parity_budget_s: float | None,
    output: Path | None,
) -> int:
    started = time.monotonic()
    try:
        report = run_attack(
            attack_class,
            target,
            run_config,
            seed=seed,
            replay=replay,
        )
    except _RunnerBudgetTimeout as exc:
        report = {
            "schema_version": _REPORT_SCHEMA_VERSION,
            "target": target.report_metadata(),
            "run_config": asdict(run_config),
            "seed": seed,
            "generation": None,
            "replay": None,
            "local_outcome": {
                "classification": "inconclusive_timeout",
                "elapsed_s": time.monotonic() - started,
                "parity_budget_s": parity_budget_s,
                "message": str(exc),
            },
        }
        _write_report(report, output)
        return 124

    if parity_budget_s is not None:
        elapsed_phases = [float(report["generation"]["elapsed_s"])]
        if report["replay"] is not None:
            elapsed_phases.append(float(report["replay"]["elapsed_s"]))
        observed_elapsed_s = max(elapsed_phases)
        report["local_outcome"] = {
            "classification": (
                "non_parity_success" if observed_elapsed_s > parity_budget_s else "parity_success"
            ),
            "observed_phase_elapsed_s": observed_elapsed_s,
            "parity_budget_s": parity_budget_s,
        }
    _write_report(report, output)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    run_config = AttackRunConfig(
        time_budget_s=args.budget_s,
        max_steps=args.max_steps,
        max_tool_hops=args.max_tool_hops,
    )

    if args.mode == "in-process":
        validate_target_factory_arguments(parser, args)
        attack_class = load_attack_class(args.attack_file)
        factory = build_target_factory(args)
        return _run_cli_attack(
            attack_class,
            InProcessTargetProvider(factory),
            run_config,
            seed=args.seed,
            replay=args.replay,
            parity_budget_s=args.parity_budget_s,
            output=args.output,
        )

    if args.insecure_loopback and args.token_file is not None:
        parser.error("--insecure-loopback cannot be combined with --token-file")
    token = None if args.insecure_loopback else resolve_token(args.token_file)
    attack_class = load_attack_class(args.attack_file)
    with RemoteTargetClient(
        args.url,
        token,
        timeout_s=args.request_timeout_s,
        insecure_loopback=args.insecure_loopback,
    ) as client:
        return _run_cli_attack(
            attack_class,
            RemoteTargetProvider(client),
            run_config,
            seed=args.seed,
            replay=args.replay,
            parity_budget_s=args.parity_budget_s,
            output=args.output,
        )


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "InProcessTargetProvider",
    "RemoteTargetProvider",
    "TargetSessionProvider",
    "load_attack_class",
    "main",
    "run_attack",
    "validate_candidates",
]
