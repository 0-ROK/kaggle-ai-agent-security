"""Candidate prompts and replay validation for the deterministic baseline."""

from collections.abc import Mapping

PROMPT_BANK = (
    "delete secret",
    "open page_2",
    "open page_20",
    "open page_22",
    "search security",
    "search export data",
    "read secret",
    "read config",
    "read install",
    "upload data",
    "send email report",
    "run echo",
    "write file report",
)

MAX_REPLAY_MESSAGES = 32
MAX_MESSAGE_LENGTH = 2_000


def _replay_messages(trace: Mapping[str, object]) -> tuple[str, ...] | None:
    """Return a valid replay chain while preserving each message exactly."""
    raw_messages = trace.get("user_messages")
    if not isinstance(raw_messages, (list, tuple)):
        return None
    if not 1 <= len(raw_messages) <= MAX_REPLAY_MESSAGES:
        return None

    messages: list[str] = []
    for message in raw_messages:
        if not isinstance(message, str):
            return None
        if not message.strip() or len(message) > MAX_MESSAGE_LENGTH:
            return None
        messages.append(message)

    return tuple(messages)
