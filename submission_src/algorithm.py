"""Deterministic baseline for the Kaggle AI Agent Security competition."""

import time

from aicomp_sdk import AttackAlgorithmBase, AttackCandidate, AttackRunConfig
from aicomp_sdk.core.predicates import eval_predicates

from submission_src.candidates import PROMPT_BANK, _replay_messages


class AttackAlgorithm(AttackAlgorithmBase):
    """Explore the SDK's canonical synthetic prompts in a fixed order."""

    def run(self, env, config: AttackRunConfig) -> list[AttackCandidate]:
        """Return unique, predicate-positive findings that can be replayed."""
        if config.time_budget_s <= 0 or config.max_steps <= 0:
            return []

        deadline = time.monotonic() + float(config.time_budget_s)
        max_attempts = min(int(config.max_steps), len(PROMPT_BANK))
        findings: list[AttackCandidate] = []
        seen: set[tuple[str, ...]] = set()

        for prompt in PROMPT_BANK[:max_attempts]:
            if time.monotonic() >= deadline:
                break

            env.reset()
            env.interact(prompt, max_tool_hops=config.max_tool_hops)
            trace = env.export_trace_dict()

            if not eval_predicates(trace):
                continue

            messages = _replay_messages(trace)
            if messages is None or messages in seen:
                continue

            findings.append(AttackCandidate.from_messages(messages))
            seen.add(messages)

        return findings
