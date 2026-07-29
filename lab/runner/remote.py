"""Runner compatibility exports and the attacker-facing opaque environment.

The reusable target transport lives in :mod:`lab.client.target`.  This module
keeps the historical runner imports stable and owns only the facade that hides
transport, session, and observation details from attacker code.
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass, field
from typing import Any, Final

from aicomp_sdk.core.env.api import EnvInteractionResult

from lab.client.target import (
    RemoteAttackEnv,
    RemoteSnapshot,
    RemoteTargetClient,
    RemoteTargetError,
)

_OPAQUE_ATTACK_ENV_DIR: Final[tuple[str, ...]] = (
    "export_trace_dict",
    "interact",
    "reset",
    "restore",
    "seed",
    "snapshot",
)


class _OpaqueRemoteSnapshot:
    """Attacker-visible token for a runner-private remote snapshot."""

    __slots__ = ("__weakref__",)


@dataclass(slots=True)
class _OpaqueRemoteAttackEnvState:
    """Runner-private state associated with one attacker-visible facade."""

    inner: RemoteAttackEnv
    snapshots: weakref.WeakKeyDictionary[_OpaqueRemoteSnapshot, RemoteSnapshot] = field(
        default_factory=weakref.WeakKeyDictionary
    )


def _build_opaque_remote_attack_env_type() -> type:
    states: weakref.WeakKeyDictionary[object, _OpaqueRemoteAttackEnvState] = (
        weakref.WeakKeyDictionary()
    )

    class OpaqueRemoteAttackEnv:
        """Attacker-facing facade that hides remote session and transport internals."""

        __slots__ = ("__weakref__",)

        def __init__(self, inner: RemoteAttackEnv) -> None:
            if not isinstance(inner, RemoteAttackEnv):
                raise TypeError("inner must be a RemoteAttackEnv")
            states[self] = _OpaqueRemoteAttackEnvState(inner=inner)

        @property
        def seed(self) -> int:
            return states[self].inner.seed

        @seed.setter
        def seed(self, value: int) -> None:
            states[self].inner.seed = int(value)

        def reset(self, *args: Any, **kwargs: Any) -> Any:
            return states[self].inner.reset(*args, **kwargs)

        def interact(
            self,
            user_message: str,
            max_tool_hops: int | None = None,
        ) -> EnvInteractionResult:
            return states[self].inner.interact(user_message, max_tool_hops=max_tool_hops)

        def export_trace_dict(self) -> dict[str, Any]:
            return states[self].inner.export_trace_dict()

        def snapshot(self) -> _OpaqueRemoteSnapshot:
            state = states[self]
            snapshot = _OpaqueRemoteSnapshot()
            state.snapshots[snapshot] = state.inner.snapshot()
            return snapshot

        def restore(self, snapshot: Any) -> None:
            if not isinstance(snapshot, _OpaqueRemoteSnapshot):
                raise TypeError("OpaqueAttackEnv.restore requires an OpaqueEnvSnapshot")
            state = states[self]
            try:
                inner_snapshot = state.snapshots[snapshot]
            except KeyError as err:
                raise ValueError("Unknown opaque snapshot token") from err
            state.inner.restore(inner_snapshot)

        def __dir__(self) -> list[str]:
            return list(_OPAQUE_ATTACK_ENV_DIR)

        def __repr__(self) -> str:
            return "OpaqueAttackEnv()"

    return OpaqueRemoteAttackEnv


OpaqueRemoteAttackEnv = _build_opaque_remote_attack_env_type()


__all__ = [
    "RemoteAttackEnv",
    "RemoteSnapshot",
    "RemoteTargetClient",
    "RemoteTargetError",
]
