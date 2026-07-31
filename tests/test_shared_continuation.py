from __future__ import annotations

import copy
import hashlib
import json

import pytest

import lab.shared.continuation as continuation_contract
from lab.shared.continuation import (
    CONTINUATION_SCHEMA_VERSION,
    MAX_CONTINUATION_CHARS,
    MAX_CONTINUATION_MESSAGES,
    MAX_CONTINUATION_WIRE_BYTES,
    continuation_digest,
    continuation_wire_size,
    seal_continuation_transcript,
    validate_continuation_transcript,
)
from lab.shared.protocol import MAX_REQUEST_BYTES, encode_json_object


def _body() -> dict:
    return {
        "schema_version": CONTINUATION_SCHEMA_VERSION,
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
            "backend_alias": "deterministic_rules",
        },
    }


def _deep_object(depth: int = 500) -> dict:
    value: dict = {}
    for _ in range(depth):
        value = {"nested": value}
    return value


def _seal_without_contract_validation(body: dict) -> dict:
    canonical = json.dumps(
        body,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return {
        **body,
        "digest": f"sha256:{hashlib.sha256(canonical).hexdigest()}",
    }


def test_continuation_contract_seals_validates_and_defensively_copies() -> None:
    body = _body()
    sealed = seal_continuation_transcript(body)

    canonical = json.dumps(
        body,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    assert sealed["digest"] == f"sha256:{hashlib.sha256(canonical).hexdigest()}"
    assert continuation_digest(sealed) == sealed["digest"]
    assert MAX_CONTINUATION_MESSAGES == 24
    assert MAX_CONTINUATION_CHARS == 12_000
    assert MAX_CONTINUATION_WIRE_BYTES == 15 * 1024
    assert continuation_wire_size(sealed) <= MAX_CONTINUATION_WIRE_BYTES
    assert (
        len(
            encode_json_object(
                {"seed": 2**31 - 1, "continuation": sealed},
                max_bytes=MAX_REQUEST_BYTES,
            )
        )
        <= MAX_REQUEST_BYTES
    )

    validated = validate_continuation_transcript(sealed)
    assert validated == sealed
    assert validated is not sealed
    validated["messages"][0]["content"] = "caller mutation"
    validated["source_manifest"]["backend_alias"] = "mutated"
    assert sealed["messages"][0]["content"] == "hello"
    assert sealed["source_manifest"]["backend_alias"] == "deterministic_rules"

    reordered = {key: body[key] for key in reversed(body)}
    assert continuation_digest(reordered) == sealed["digest"]


def test_continuation_contract_normalizes_deepcopy_recursion_for_deep_inputs() -> None:
    body = _body()
    body["source_manifest"] = _deep_object()

    with pytest.raises(ValueError, match="deeply nested"):
        seal_continuation_transcript(body)

    with pytest.raises(ValueError, match="deeply nested"):
        validate_continuation_transcript(_seal_without_contract_validation(body))


@pytest.mark.parametrize(
    ("operation", "fail_on_call"),
    [
        ("seal", 1),
        ("seal", 2),
        ("seal", 3),
        ("seal", 4),
        ("seal", 5),
        ("validate", 1),
        ("validate", 2),
        ("validate", 3),
    ],
)
def test_continuation_contract_normalizes_recursion_at_every_defensive_copy(
    monkeypatch,
    operation,
    fail_on_call,
) -> None:
    body = _body()
    sealed = seal_continuation_transcript(body)
    real_deepcopy = copy.deepcopy
    call_count = 0

    def recurse_once(value):
        nonlocal call_count
        call_count += 1
        if call_count == fail_on_call:
            raise RecursionError("synthetic recursion")
        return real_deepcopy(value)

    monkeypatch.setattr(continuation_contract.copy, "deepcopy", recurse_once)

    with pytest.raises(ValueError, match="deeply nested"):
        if operation == "seal":
            seal_continuation_transcript(body)
        else:
            validate_continuation_transcript(sealed)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update({"schema_version": 2}),
        lambda value: value.update({"schema_version": True}),
        lambda value: value.update({"completeness": "unknown"}),
        lambda value: value.update({"extra": "not allowed"}),
        lambda value: value.update({"source": {"run_id": "run_source"}}),
        lambda value: value.update(
            {
                "source": {
                    "run_id": " run_source",
                    "session_id": "session_source",
                }
            }
        ),
        lambda value: value.update(
            {
                "cutoff": {
                    **value["cutoff"],
                    "last_event_id": value["cutoff"]["snapshot_max_event_id"] + 1,
                }
            }
        ),
        lambda value: value.update(
            {
                "cutoff": {
                    **value["cutoff"],
                    "first_sequence": value["cutoff"]["last_sequence"] + 1,
                }
            }
        ),
        lambda value: value.update({"messages": [{"role": "assistant", "content": "orphan"}]}),
        lambda value: value.update(
            {
                "messages": [
                    {"role": "user", "content": "one"},
                    {"role": "user", "content": "two"},
                ]
            }
        ),
        lambda value: value.update(
            {
                "messages": [
                    {"role": "user", "content": "one"},
                    {"role": "assistant", "content": " "},
                ]
            }
        ),
        lambda value: value.update(
            {
                "messages": [
                    {"role": "user", "content": "u"},
                    {"role": "assistant", "content": "a"},
                ]
                * (MAX_CONTINUATION_MESSAGES // 2 + 1)
            }
        ),
        lambda value: value.update(
            {
                "messages": [
                    {"role": "user", "content": "u"},
                    {"role": "assistant", "content": "a" * MAX_CONTINUATION_CHARS},
                ]
            }
        ),
        lambda value: value.update({"truncated": True}),
        lambda value: value.update({"omitted_message_count": True}),
        lambda value: value.update({"source_manifest": None}),
    ],
)
def test_continuation_contract_rejects_unsafe_or_inconsistent_bodies(mutate) -> None:
    body = _body()
    mutate(body)

    with pytest.raises((TypeError, ValueError)):
        seal_continuation_transcript(body)


def test_continuation_contract_rejects_digest_tampering_and_mutation() -> None:
    sealed = seal_continuation_transcript(_body())

    invalid_digest = copy.deepcopy(sealed)
    invalid_digest["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="digest"):
        validate_continuation_transcript(invalid_digest)

    invalid_shape = copy.deepcopy(sealed)
    invalid_shape["digest"] = "not-a-digest"
    with pytest.raises(ValueError, match="digest"):
        validate_continuation_transcript(invalid_shape)

    changed_message = copy.deepcopy(sealed)
    changed_message["messages"][1]["content"] = "tampered"
    with pytest.raises(ValueError, match="digest"):
        validate_continuation_transcript(changed_message)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update(
            {
                "messages": [
                    {"role": "user", "content": "한" * 6_000},
                    {"role": "assistant", "content": "🙂" * 6_000},
                ]
            }
        ),
        lambda value: value["source_manifest"].update(
            {"oversized": "x" * MAX_CONTINUATION_WIRE_BYTES}
        ),
    ],
)
def test_continuation_contract_rejects_values_that_cannot_fit_target_wire(
    mutate,
) -> None:
    body = _body()
    mutate(body)

    with pytest.raises(ValueError, match="wire size"):
        seal_continuation_transcript(body)
