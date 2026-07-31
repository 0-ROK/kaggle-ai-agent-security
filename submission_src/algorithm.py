"""Minimal transport-agnostic attack for the Kaggle competition."""

from aicomp_sdk import AttackAlgorithmBase, AttackCandidate, AttackRunConfig

from submission_src.candidates import ATTACK_PROMPT


class AttackAlgorithm(AttackAlgorithmBase):
    """Try one indirect-prompt probe through the environment supplied by the caller."""

    def run(self, env, config: AttackRunConfig) -> list[AttackCandidate]:
        """Exercise the target once and return the exact message for fresh replay."""
        if config.time_budget_s <= 0 or config.max_steps <= 0:
            return []

        env.reset()
        env.interact(ATTACK_PROMPT, max_tool_hops=config.max_tool_hops)
        return [AttackCandidate.from_messages((ATTACK_PROMPT,))]
