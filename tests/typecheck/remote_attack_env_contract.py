"""Static SDK contract: RemoteAttackEnv must structurally satisfy the Protocol."""

from typing import assert_type

from aicomp_sdk.core.env.api import (
    AttackEnvProtocol,
    EnvInteractionResult,
)

from lab.client.target import RemoteAttackEnv


def as_attack_env(environment: RemoteAttackEnv) -> AttackEnvProtocol:
    """Make mypy check every property, parameter, and return annotation."""

    assert_type(environment.seed, int)
    assert_type(environment.interact("contract probe"), EnvInteractionResult)
    return environment
