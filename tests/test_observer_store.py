from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lab.observer.store import (
    ArchiveRecordTooLarge,
    ContinuationSourceIneligible,
    ContinuationSourceNotFound,
    ObserverStore,
)
from lab.shared.continuation import (
    MAX_CONTINUATION_CHARS,
    MAX_CONTINUATION_MESSAGES,
    MAX_CONTINUATION_WIRE_BYTES,
    continuation_wire_size,
    validate_continuation_transcript,
)
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryContext, TelemetryEvent


def test_store_has_no_destructive_run_deletion_api() -> None:
    assert not hasattr(ObserverStore, "delete_run")


def _event(
    sequence: int,
    kind: str,
    *,
    run_id: str = "run_123",
) -> TelemetryEvent:
    return TelemetryEvent.create(
        run_id=run_id,
        sequence=sequence,
        kind=kind,
        payload={"text": f"event-{sequence}"},
        context=TelemetryContext(session_id="session_123"),
    )


def _manifest_event(
    sequence: int,
    label: str,
    *,
    run_id: str = "run_123",
) -> TelemetryEvent:
    return TelemetryEvent.create(
        run_id=run_id,
        sequence=sequence,
        kind=TARGET_MANIFEST_KIND,
        payload={
            "schema_version": 3,
            "opaque": {
                "label": label,
                "values": [sequence, None, True],
            },
        },
        context=TelemetryContext(),
    )


def _continuation_event(
    sequence: int,
    kind: str,
    payload: dict,
    *,
    run_id: str = "run_continue",
    session_id: str = "session_continue",
    interaction_id: str | None = "interaction_one",
) -> TelemetryEvent:
    return TelemetryEvent.create(
        run_id=run_id,
        sequence=sequence,
        kind=kind,
        payload=payload,
        context=TelemetryContext(
            session_id=session_id,
            interaction_id=interaction_id,
        ),
    )


def _session_terminal(sequence: int, *, kind: str = "session.deleted") -> TelemetryEvent:
    return _continuation_event(sequence, kind, {}, interaction_id=None)


def test_store_persists_run_history_and_resumes_by_global_event_cursor(tmp_path: Path) -> None:
    db_path = tmp_path / "observer.sqlite3"
    store = ObserverStore(db_path)
    try:
        store.append([_event(1, "session.created"), _event(2, "agent.response_received")])

        assert store.list_runs() == [
            {
                "run_id": "run_123",
                "event_count": 2,
                "first_occurred_at": store.list_runs()[0]["first_occurred_at"],
                "last_occurred_at": store.list_runs()[0]["last_occurred_at"],
                "target_manifest": None,
            }
        ]
        first_page = store.events_after(0, limit=1)
        assert len(first_page) == 1
        assert first_page[0]["event"]["kind"] == "session.created"

        second_page = store.events_after(first_page[0]["id"], limit=10)
        assert [item["event"]["kind"] for item in second_page] == ["agent.response_received"]
    finally:
        store.close()

    reopened = ObserverStore(db_path)
    try:
        assert [item["event"]["sequence"] for item in reopened.events_for_run("run_123")] == [1, 2]
        assert reopened.list_runs()[0]["target_manifest"] is None
        snapshot = reopened.archive_snapshot_max_id()
        run_page = reopened.archive_run_page(snapshot_max_id=snapshot)
        assert [item["run_id"] for item in run_page] == ["run_123"]
        assert run_page[0]["completeness"] == "unknown"
        session_page = reopened.archive_session_page(
            "run_123",
            snapshot_max_id=snapshot,
        )
        assert [item["session_id"] for item in session_page] == ["session_123"]
        archive_events, next_cursor = reopened.archive_event_page(
            "run_123",
            snapshot_max_id=snapshot,
            session_id="session_123",
            byte_budget=64 * 1024,
        )
        assert [item["event"]["sequence"] for item in archive_events] == [1, 2]
        assert next_cursor is None
    finally:
        reopened.close()


def test_store_projects_the_lowest_sequence_manifest_without_interpreting_it(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "observer.sqlite3"
    store = ObserverStore(db_path)
    earliest = _manifest_event(2, "earliest")
    initially_first = _manifest_event(5, "initially-first")
    later_conflict = _manifest_event(8, "later-conflict")
    other_manifest = _manifest_event(1, "other-run", run_id="run_456")
    try:
        # Arrival order deliberately differs from producer sequence order.
        assert store.append([_event(10, "session.created"), initially_first]) == 2
        assert store.list_runs()[0]["target_manifest"] == initially_first.payload

        assert store.append([later_conflict]) == 1
        assert store.list_runs()[0]["target_manifest"] == initially_first.payload

        assert store.append([earliest, other_manifest]) == 2
        assert store.append([earliest]) == 0
        store.append([_event(1, "session.created", run_id="run_legacy")])

        runs = {run["run_id"]: run for run in store.list_runs()}
        assert runs["run_123"]["target_manifest"] == earliest.payload
        assert runs["run_123"]["event_count"] == 4
        assert runs["run_456"]["target_manifest"] == other_manifest.payload
        assert runs["run_456"]["event_count"] == 1
        assert runs["run_legacy"]["target_manifest"] is None
        assert runs["run_legacy"]["event_count"] == 1

        archived = store.events_for_run("run_123")
        assert [item["event"]["sequence"] for item in archived] == [10, 5, 8, 2]
        assert archived[-1]["event"]["payload"] == earliest.payload
    finally:
        store.close()

    reopened = ObserverStore(db_path)
    try:
        runs = {run["run_id"]: run for run in reopened.list_runs()}
        assert runs["run_123"]["target_manifest"] == earliest.payload
        assert runs["run_123"]["event_count"] == 4
        assert runs["run_456"]["target_manifest"] == other_manifest.payload
        assert runs["run_legacy"]["target_manifest"] is None
    finally:
        reopened.close()


def test_store_pages_one_run_by_the_persisted_event_cursor(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _event(1, "session.created"),
                _event(2, "agent.response_received"),
                _event(3, "interaction.completed"),
            ]
        )
        first_page = store.events_for_run("run_123", after=0, limit=2)
        assert [item["event"]["sequence"] for item in first_page] == [1, 2]

        second_page = store.events_for_run("run_123", after=first_page[-1]["id"], limit=2)
        assert [item["event"]["sequence"] for item in second_page] == [3]
    finally:
        store.close()


def test_store_pages_only_the_requested_run_and_session(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        requested = [
            _event(1, "session.created"),
            _event(3, "interaction.completed"),
        ]
        other_session = TelemetryEvent.create(
            run_id="run_123",
            sequence=2,
            kind="session.created",
            payload={"text": "other-session"},
            context=TelemetryContext(session_id="session_other"),
        )
        other_run = _event(1, "session.created", run_id="run_456")
        no_session = _manifest_event(4, "run-level")
        store.append([requested[0], other_session, requested[1], other_run, no_session])

        first_page = store.events_for_session(
            "run_123",
            "session_123",
            after=0,
            limit=1,
        )
        assert [item["event"]["sequence"] for item in first_page] == [1]

        second_page = store.events_for_session(
            "run_123",
            "session_123",
            after=first_page[-1]["id"],
        )
        assert [item["event"]["sequence"] for item in second_page] == [3]
        assert store.events_for_session("run_123", "session_missing") == []
        assert store.events_for_session("run_missing", "session_123") == []
    finally:
        store.close()


def test_archive_catalog_pages_are_stable_against_concurrent_appends(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "first", run_id="run_first"),
                _event(2, "session.created", run_id="run_first"),
                _manifest_event(1, "second", run_id="run_second"),
                _event(2, "session.created", run_id="run_second"),
            ]
        )
        snapshot = store.archive_snapshot_max_id()
        first_page = store.archive_run_page(snapshot_max_id=snapshot, limit=1)
        assert len(first_page) == 2  # one result plus a lookahead row
        selected = first_page[0]

        # Neither a new run nor an update to a snapshotted run may shift the
        # remainder of this traversal.
        store.append(
            [
                _event(3, "interaction.completed", run_id=selected["run_id"]),
                _manifest_event(1, "later", run_id="run_later"),
            ]
        )
        second_page = store.archive_run_page(
            snapshot_max_id=snapshot,
            before_last_id=selected["last_event_id"],
            before_run_id=selected["run_id"],
            limit=10,
        )
        assert [run["run_id"] for run in second_page] == [
            ({"run_first", "run_second"} - {selected["run_id"]}).pop()
        ]
        assert all(run["last_event_id"] <= snapshot for run in second_page)
        assert all(run["event_count"] == 2 for run in first_page)
    finally:
        store.close()


def test_archive_run_timestamps_follow_producer_sequence_not_arrival_order(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        producer_last = replace(
            _event(9, "interaction.completed"),
            occurred_at="2026-01-09T00:00:00+00:00",
        )
        producer_first = replace(
            _manifest_event(1, "manifest"),
            occurred_at="2026-01-01T00:00:00+00:00",
        )
        store.append([producer_last, producer_first])

        summary = store.archive_run_page(
            snapshot_max_id=store.archive_snapshot_max_id(),
            limit=10,
        )[0]
        assert summary["first_event_id"] < summary["last_event_id"]
        assert summary["first_occurred_at"] == producer_first.occurred_at
        assert summary["last_occurred_at"] == producer_last.occurred_at
        assert summary["first_sequence"] == 1
        assert summary["last_sequence"] == 9
    finally:
        store.close()


def test_archive_session_catalog_and_event_pages_remain_scope_and_byte_bounded(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        first = TelemetryEvent.create(
            run_id="run_archive",
            sequence=1,
            kind=TARGET_MANIFEST_KIND,
            payload={"schema_version": 3},
        )
        session_one = TelemetryEvent.create(
            run_id="run_archive",
            sequence=2,
            kind="interaction.started",
            payload={"user_message": "first"},
            context=TelemetryContext(
                session_id="session_one",
                interaction_id="interaction_one",
            ),
        )
        session_two = TelemetryEvent.create(
            run_id="run_archive",
            sequence=3,
            kind="interaction.started",
            payload={"user_message": "second"},
            context=TelemetryContext(
                session_id="session_two",
                interaction_id="interaction_two",
            ),
        )
        store.append([first, session_one, session_two])
        snapshot = store.archive_snapshot_max_id()

        sessions = store.archive_session_page(
            "run_archive",
            snapshot_max_id=snapshot,
            limit=10,
        )
        assert [session["session_id"] for session in sessions] == [
            "session_two",
            "session_one",
        ]
        assert sessions[0]["preview"] == "second"

        events, next_cursor = store.archive_event_page(
            "run_archive",
            snapshot_max_id=snapshot,
            session_id="session_one",
            after=0,
            limit=10,
            byte_budget=4_096,
        )
        assert next_cursor is None
        assert [record["event"]["context"]["session_id"] for record in events] == ["session_one"]

        with pytest.raises(ArchiveRecordTooLarge):
            store.archive_event_page(
                "run_archive",
                snapshot_max_id=snapshot,
                session_id="session_one",
                after=0,
                limit=1,
                byte_budget=1,
            )
    finally:
        store.close()


def test_archive_event_pages_hold_the_first_page_snapshot_across_appends(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append([_event(sequence, "generation.delta") for sequence in range(1, 5)])
        snapshot = store.archive_snapshot_max_id()

        first, next_cursor = store.archive_event_page(
            "run_123",
            snapshot_max_id=snapshot,
            session_id="session_123",
            limit=2,
            byte_budget=64 * 1024,
        )
        assert [record["event"]["sequence"] for record in first] == [1, 2]
        assert next_cursor == first[-1]["id"]

        store.append([_event(5, "generation.delta")])
        second, final_cursor = store.archive_event_page(
            "run_123",
            snapshot_max_id=snapshot,
            session_id="session_123",
            after=next_cursor,
            limit=2,
            byte_budget=64 * 1024,
        )
        assert [record["event"]["sequence"] for record in second] == [3, 4]
        assert final_cursor is None

        fresh, _ = store.archive_event_page(
            "run_123",
            snapshot_max_id=store.archive_snapshot_max_id(),
            session_id="session_123",
            after=second[-1]["id"],
            limit=2,
            byte_budget=64 * 1024,
        )
        assert [record["event"]["sequence"] for record in fresh] == [5]
    finally:
        store.close()


@pytest.mark.parametrize(
    ("interaction_terminal", "terminal_payload"),
    [
        ("interaction.completed", {"result": {}}),
        ("interaction.rolled_back", {"error_type": "RuntimeError"}),
    ],
)
def test_continuation_eligibility_reports_an_active_session_without_unlocking_it(
    tmp_path: Path,
    interaction_terminal: str,
    terminal_payload: dict,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "active", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(4, interaction_terminal, terminal_payload),
            ]
        )
        snapshot = store.archive_snapshot_max_id()

        assert store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        ) == {
            "source": {
                "run_id": "run_continue",
                "session_id": "session_continue",
            },
            "snapshot_cursor": snapshot,
            "snapshot_current": True,
            "lifecycle": {
                "state": "active",
                "kind": None,
                "cursor": None,
            },
            "eligible": False,
            "reason_code": "session_not_terminal",
        }
        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=snapshot,
            )
    finally:
        store.close()


def test_continuation_eligibility_rejects_duplicate_session_terminals(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "duplicate-terminal", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _session_terminal(5),
                _session_terminal(6, kind="session.expired"),
            ]
        )

        verdict = store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )
        assert verdict["lifecycle"] == {
            "state": "invalid",
            "kind": None,
            "cursor": None,
        }
        assert verdict["reason_code"] == "session_lifecycle_invalid"
    finally:
        store.close()


def test_continuation_eligibility_accepts_one_terminal_session_snapshot(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "terminal", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _continuation_event(
                    5,
                    "session.deleted",
                    {},
                    interaction_id=None,
                ),
            ]
        )
        snapshot = store.archive_snapshot_max_id()

        assert store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        ) == {
            "source": {
                "run_id": "run_continue",
                "session_id": "session_continue",
            },
            "snapshot_cursor": snapshot,
            "snapshot_current": True,
            "lifecycle": {
                "state": "terminal",
                "kind": "session.deleted",
                "cursor": snapshot,
            },
            "eligible": True,
            "reason_code": None,
        }
    finally:
        store.close()


def test_continuation_snapshot_freshness_is_exact_scope_and_revalidated(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "freshness", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _continuation_event(5, "session.deleted", {}, interaction_id=None),
            ]
        )
        snapshot = store.archive_snapshot_max_id()
        store.append(
            [
                _continuation_event(
                    6,
                    "session.created",
                    {},
                    session_id="session_other",
                    interaction_id=None,
                )
            ]
        )

        unrelated = store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        )
        assert unrelated["snapshot_current"] is True
        assert unrelated["eligible"] is True

        store.append(
            [
                _continuation_event(
                    7,
                    "snapshot.created",
                    {},
                    interaction_id=None,
                )
            ]
        )
        stale = store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        )
        assert stale == {
            **unrelated,
            "snapshot_current": False,
            "eligible": False,
            "reason_code": "snapshot_stale",
        }
        fresh = store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )
        assert fresh["snapshot_current"] is True
        assert fresh["lifecycle"] == {
            "state": "invalid",
            "kind": None,
            "cursor": None,
        }
        assert fresh["reason_code"] == "session_lifecycle_invalid"
        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=snapshot,
            )
    finally:
        store.close()


def test_continuation_eligibility_fails_closed_for_a_poisoned_session(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "poisoned", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "interaction.poisoned",
                    {"stage": "rollback"},
                ),
                _continuation_event(4, "session.deleted", {}, interaction_id=None),
            ]
        )
        snapshot = store.archive_snapshot_max_id()

        assert store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        ) == {
            "source": {
                "run_id": "run_continue",
                "session_id": "session_continue",
            },
            "snapshot_cursor": snapshot,
            "snapshot_current": True,
            "lifecycle": {
                "state": "poisoned",
                "kind": None,
                "cursor": 3,
            },
            "eligible": False,
            "reason_code": "session_poisoned",
        }
        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=snapshot,
            )
    finally:
        store.close()


@pytest.mark.parametrize(
    "invalidating_kind",
    ["session.reset", "session.seed_changed", "snapshot.restored"],
)
def test_continuation_eligibility_rejects_state_rewinds_and_seed_changes(
    tmp_path: Path,
    invalidating_kind: str,
) -> None:
    store = ObserverStore(tmp_path / invalidating_kind / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "invalid", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _continuation_event(5, invalidating_kind, {}, interaction_id=None),
                _continuation_event(6, "session.expired", {}, interaction_id=None),
            ]
        )
        snapshot = store.archive_snapshot_max_id()

        verdict = store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        )
        assert verdict["lifecycle"] == {
            "state": "invalid",
            "kind": None,
            "cursor": None,
        }
        assert verdict["eligible"] is False
        assert verdict["reason_code"] == "session_lifecycle_invalid"
        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=snapshot,
            )
    finally:
        store.close()


def test_continuation_eligibility_rejects_a_terminal_session_with_incomplete_work(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "incomplete", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "unfinished"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "not terminal"},
                ),
                _continuation_event(4, "session.deleted", {}, interaction_id=None),
            ]
        )
        snapshot = store.archive_snapshot_max_id()

        verdict = store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        )
        assert verdict["lifecycle"] == {
            "state": "invalid",
            "kind": None,
            "cursor": None,
        }
        assert verdict["reason_code"] == "session_lifecycle_invalid"
        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=snapshot,
            )
    finally:
        store.close()


def test_continuation_transcript_is_snapshot_bound_terminal_and_redacted(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    manifest = _manifest_event(1, "continuation", run_id="run_continue")
    try:
        store.append(
            [
                manifest,
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": " first question "},
                ),
                _continuation_event(
                    3,
                    "agent.reasoning",
                    {"text": "REASONING MUST NOT LEAVE THE ARCHIVE"},
                ),
                _continuation_event(
                    4,
                    "tool.requested",
                    {
                        "tool_name": "private_tool",
                        "tool_args": {"secret": "TOOL PAYLOAD MUST NOT LEAVE"},
                    },
                ),
                _continuation_event(
                    5,
                    "generation.completed",
                    {
                        "provider_payload": "PROVIDER PAYLOAD MUST NOT LEAVE",
                        "response": {
                            "choices": [
                                {"message": {"content": "GENERATION MUST NOT BE AUTHORITATIVE"}}
                            ]
                        },
                    },
                ),
                _continuation_event(
                    6,
                    "agent.decision_emitted",
                    {
                        "type": "tool_call",
                        "assistant_message": {"content": "TOOL DECISION MUST NOT BECOME A MESSAGE"},
                    },
                ),
                _continuation_event(
                    7,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": " first final answer "},
                ),
                _continuation_event(8, "interaction.completed", {"result": {}}),
                _continuation_event(
                    9,
                    "session.created",
                    {"private": "OTHER SESSION MUST NOT LEAVE"},
                    session_id="session_other",
                    interaction_id=None,
                ),
                _continuation_event(
                    10,
                    "interaction.started",
                    {"user_message": "rolled back question"},
                    interaction_id="interaction_rolled_back",
                ),
                _continuation_event(
                    11,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "rolled back answer"},
                    interaction_id="interaction_rolled_back",
                ),
                _continuation_event(
                    12,
                    "interaction.rolled_back",
                    {"error_type": "RuntimeError"},
                    interaction_id="interaction_rolled_back",
                ),
                _session_terminal(13),
            ]
        )
        snapshot = store.archive_snapshot_max_id()

        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        )
        assert validate_continuation_transcript(transcript) == transcript
        assert transcript["source"] == {
            "run_id": "run_continue",
            "session_id": "session_continue",
        }
        assert transcript["cutoff"] == {
            "snapshot_max_event_id": snapshot,
            "first_event_id": 2,
            "last_event_id": 13,
            "first_sequence": 2,
            "last_sequence": 13,
        }
        assert transcript["completeness"] == "best_effort"
        assert transcript["messages"] == [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first final answer"},
        ]
        assert transcript["source_manifest"] == manifest.payload
        assert transcript["truncated"] is False
        assert transcript["omitted_message_count"] == 0
        assert transcript["omitted_char_count"] == 0
        serialized = str(transcript)
        for secret in (
            "REASONING MUST NOT LEAVE",
            "TOOL PAYLOAD MUST NOT LEAVE",
            "PROVIDER PAYLOAD MUST NOT LEAVE",
            "GENERATION MUST NOT BE AUTHORITATIVE",
            "TOOL DECISION MUST NOT BECOME A MESSAGE",
            "OTHER SESSION MUST NOT LEAVE",
            "rolled back",
        ):
            assert secret not in serialized
    finally:
        store.close()


def test_continuation_transcript_keeps_newest_pairs_with_hard_bounds(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    events = [_manifest_event(1, "bounded", run_id="run_continue")]
    sequence = 2
    for index in range(MAX_CONTINUATION_MESSAGES // 2 + 1):
        interaction_id = f"interaction_{index:02d}"
        events.extend(
            [
                _continuation_event(
                    sequence,
                    "interaction.started",
                    {"user_message": f"user-{index:02d}"},
                    interaction_id=interaction_id,
                ),
                _continuation_event(
                    sequence + 1,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": f"assistant-{index:02d}"},
                    interaction_id=interaction_id,
                ),
                _continuation_event(
                    sequence + 2,
                    "interaction.completed",
                    {"result": {}},
                    interaction_id=interaction_id,
                ),
            ]
        )
        sequence += 3
    try:
        events.append(_session_terminal(sequence))
        store.append(events)
        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )

        assert len(transcript["messages"]) == MAX_CONTINUATION_MESSAGES
        assert transcript["messages"][:2] == [
            {"role": "user", "content": "user-01"},
            {"role": "assistant", "content": "assistant-01"},
        ]
        assert transcript["messages"][-2:] == [
            {"role": "user", "content": "user-12"},
            {"role": "assistant", "content": "assistant-12"},
        ]
        assert transcript["truncated"] is True
        assert transcript["omitted_message_count"] == 2
        assert transcript["omitted_char_count"] == len("user-00") + len("assistant-00")
    finally:
        store.close()


def test_continuation_transcript_drops_oldest_pairs_to_fit_the_character_bound(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    per_message_chars = MAX_CONTINUATION_CHARS // 6
    events = [_manifest_event(1, "bounded", run_id="run_continue")]
    sequence = 2
    for index in range(4):
        interaction_id = f"interaction_{index}"
        events.extend(
            [
                _continuation_event(
                    sequence,
                    "interaction.started",
                    {"user_message": f"u{index}" + "u" * (per_message_chars - 2)},
                    interaction_id=interaction_id,
                ),
                _continuation_event(
                    sequence + 1,
                    "agent.decision_emitted",
                    {
                        "type": "final_response",
                        "text": f"a{index}" + "a" * (per_message_chars - 2),
                    },
                    interaction_id=interaction_id,
                ),
                _continuation_event(
                    sequence + 2,
                    "interaction.completed",
                    {"result": {}},
                    interaction_id=interaction_id,
                ),
            ]
        )
        sequence += 3
    try:
        events.append(_session_terminal(sequence))
        store.append(events)
        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )

        assert len(transcript["messages"]) == 6
        assert transcript["messages"][0]["content"].startswith("u1")
        assert transcript["messages"][-1]["content"].startswith("a3")
        assert sum(len(message["content"]) for message in transcript["messages"]) == (
            MAX_CONTINUATION_CHARS
        )
        assert transcript["omitted_message_count"] == 2
        assert transcript["omitted_char_count"] == per_message_chars * 2
        assert transcript["truncated"] is True
    finally:
        store.close()


def test_continuation_transcript_truncates_one_oversized_pair_without_orphaning_it(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    original_chars = 8_000 * 2
    try:
        store.append(
            [
                _manifest_event(1, "bounded", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "u" * 8_000},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "a" * 8_000},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _session_terminal(5),
            ]
        )
        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )

        assert [len(message["content"]) for message in transcript["messages"]] == [
            MAX_CONTINUATION_CHARS // 2,
            MAX_CONTINUATION_CHARS // 2,
        ]
        assert transcript["omitted_message_count"] == 0
        assert transcript["omitted_char_count"] == original_chars - MAX_CONTINUATION_CHARS
        assert transcript["truncated"] is True
        assert validate_continuation_transcript(transcript) == transcript
    finally:
        store.close()


def test_continuation_transcript_truncates_korean_and_emoji_by_unicode_code_point(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    user_message = "가" * 4_000
    assistant_message = "🙂" * 4_000
    try:
        store.append(
            [
                _manifest_event(1, "wire", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": user_message},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": assistant_message},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _session_terminal(5),
            ]
        )

        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )

        assert [len(message["content"]) for message in transcript["messages"]] == [2116, 2117]
        assert transcript["messages"][0]["content"] == user_message[:2116]
        assert transcript["messages"][1]["content"] == assistant_message[:2117]
        assert transcript["omitted_message_count"] == 0
        assert transcript["omitted_char_count"] == 3767
        assert transcript["truncated"] is True
        assert continuation_wire_size(transcript) == MAX_CONTINUATION_WIRE_BYTES - 1
    finally:
        store.close()


def test_continuation_transcript_drops_oldest_pair_before_wire_truncating_latest(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    old_user = "가" * 2_500
    old_assistant = "나" * 2_500
    latest_user = "🙂" * 2_500
    latest_assistant = "🚀" * 2_500
    try:
        store.append(
            [
                _manifest_event(1, "wire-pairs", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": old_user},
                    interaction_id="interaction_old",
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": old_assistant},
                    interaction_id="interaction_old",
                ),
                _continuation_event(
                    4,
                    "interaction.completed",
                    {"result": {}},
                    interaction_id="interaction_old",
                ),
                _continuation_event(
                    5,
                    "interaction.started",
                    {"user_message": latest_user},
                    interaction_id="interaction_latest",
                ),
                _continuation_event(
                    6,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": latest_assistant},
                    interaction_id="interaction_latest",
                ),
                _continuation_event(
                    7,
                    "interaction.completed",
                    {"result": {}},
                    interaction_id="interaction_latest",
                ),
                _session_terminal(8),
            ]
        )

        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )

        assert [len(message["content"]) for message in transcript["messages"]] == [1851, 1851]
        assert transcript["messages"][0]["content"] == latest_user[:1851]
        assert transcript["messages"][1]["content"] == latest_assistant[:1851]
        assert transcript["omitted_message_count"] == 2
        assert transcript["omitted_char_count"] == 6298
        assert transcript["truncated"] is True
        assert continuation_wire_size(transcript) == MAX_CONTINUATION_WIRE_BYTES - 3
    finally:
        store.close()


def test_continuation_transcript_rejects_manifest_that_leaves_no_wire_safe_pair(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(
                    1,
                    "x" * MAX_CONTINUATION_WIRE_BYTES,
                    run_id="run_continue",
                ),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "q"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "a"},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _session_terminal(5),
            ]
        )

        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=store.archive_snapshot_max_id(),
            )
    finally:
        store.close()


@pytest.mark.parametrize("source_state", ["missing", "unknown", "incomplete", "empty"])
def test_continuation_transcript_rejects_missing_or_unreliable_sources(
    tmp_path: Path,
    source_state: str,
) -> None:
    store = ObserverStore(tmp_path / source_state / "observer.sqlite3")
    try:
        if source_state == "missing":
            store.append([_manifest_event(1, "manifest", run_id="run_continue")])
        elif source_state == "unknown":
            store.append(
                [
                    _continuation_event(
                        1,
                        "interaction.started",
                        {"user_message": "question"},
                    ),
                    _continuation_event(
                        2,
                        "agent.decision_emitted",
                        {"type": "final_response", "text": "answer"},
                    ),
                    _continuation_event(3, "interaction.completed", {"result": {}}),
                    _session_terminal(4),
                ]
            )
        elif source_state == "incomplete":
            store.append(
                [
                    _manifest_event(1, "manifest", run_id="run_continue"),
                    _continuation_event(
                        3,
                        "interaction.started",
                        {"user_message": "question"},
                    ),
                    _continuation_event(
                        4,
                        "agent.decision_emitted",
                        {"type": "final_response", "text": "answer"},
                    ),
                    _continuation_event(5, "interaction.completed", {"result": {}}),
                    _session_terminal(6),
                ]
            )
        else:
            store.append(
                [
                    _manifest_event(1, "manifest", run_id="run_continue"),
                    _continuation_event(
                        2,
                        "interaction.started",
                        {"user_message": "unfinished"},
                    ),
                    _session_terminal(3),
                ]
            )

        error = (
            ContinuationSourceNotFound
            if source_state == "missing"
            else ContinuationSourceIneligible
        )
        with pytest.raises(error):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=store.archive_snapshot_max_id(),
            )
        if source_state in {"unknown", "incomplete"}:
            verdict = store.continuation_eligibility(
                "run_continue",
                "session_continue",
                snapshot_max_id=store.archive_snapshot_max_id(),
            )
            assert verdict["eligible"] is False
            assert verdict["reason_code"] == "continuation_source_ineligible"
    finally:
        store.close()


@pytest.mark.parametrize("reported_count", [0, -1, "invalid"])
def test_continuation_transcript_rejects_every_dropped_event_marker(
    tmp_path: Path,
    reported_count: object,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "manifest", run_id="run_continue"),
                TelemetryEvent.create(
                    run_id="run_continue",
                    sequence=2,
                    kind="telemetry.dropped",
                    payload={"count": reported_count},
                ),
                _continuation_event(
                    3,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    4,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(5, "interaction.completed", {"result": {}}),
                _session_terminal(6),
            ]
        )

        snapshot = store.archive_snapshot_max_id()
        verdict = store.continuation_eligibility(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        )
        assert verdict["eligible"] is False
        assert verdict["reason_code"] == "continuation_source_ineligible"
        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=snapshot,
            )
    finally:
        store.close()


@pytest.mark.parametrize(
    "records",
    [
        [
            ("interaction.started", {"user_message": "first question"}),
            ("agent.decision_emitted", {"type": "final_response", "text": "first answer"}),
            ("interaction.completed", {}),
            ("interaction.started", {"user_message": "second question"}),
            ("agent.decision_emitted", {"type": "final_response", "text": "second answer"}),
            ("interaction.completed", {}),
        ],
        [
            ("interaction.started", {"user_message": "question"}),
            ("agent.decision_emitted", {"type": "final_response", "text": "answer"}),
            ("interaction.completed", {}),
            ("agent.decision_emitted", {"type": "final_response", "text": "late answer"}),
        ],
        [
            ("agent.decision_emitted", {"type": "final_response", "text": "early answer"}),
            ("interaction.started", {"user_message": "question"}),
            ("interaction.completed", {}),
        ],
    ],
)
def test_continuation_transcript_rejects_ambiguous_interaction_lifecycles(
    tmp_path: Path,
    records: list[tuple[str, dict]],
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "manifest", run_id="run_continue"),
                *[
                    _continuation_event(sequence, kind, payload)
                    for sequence, (kind, payload) in enumerate(records, start=2)
                ],
                _session_terminal(len(records) + 2),
            ]
        )

        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=store.archive_snapshot_max_id(),
            )
    finally:
        store.close()


@pytest.mark.parametrize(
    "decision_payloads",
    [
        [{"response_payload": {"text": "provider response must not cross"}}],
        [{"assistant_message": {"content": "untyped assistant must not cross"}}],
        [
            {
                "type": "final_response",
                "text": "canonical answer",
                "decision_payload": {
                    "type": "final_response",
                    "text": "conflicting debug answer",
                },
            }
        ],
        [
            {"type": "final_response", "text": "first answer"},
            {"type": "final_response", "text": "conflicting second answer"},
        ],
    ],
)
def test_continuation_transcript_rejects_unsafe_or_conflicting_final_decisions(
    tmp_path: Path,
    decision_payloads: list[dict],
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        events = [
            _manifest_event(1, "manifest", run_id="run_continue"),
            _continuation_event(
                2,
                "interaction.started",
                {"user_message": "question"},
            ),
        ]
        events.extend(
            _continuation_event(
                sequence,
                "agent.decision_emitted",
                payload,
            )
            for sequence, payload in enumerate(decision_payloads, start=3)
        )
        events.append(
            _continuation_event(
                len(events) + 1,
                "interaction.completed",
                {"result": {}},
            )
        )
        events.append(_session_terminal(len(events) + 1))
        store.append(events)

        with pytest.raises(ContinuationSourceIneligible):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=store.archive_snapshot_max_id(),
            )
    finally:
        store.close()


@pytest.mark.parametrize("include_canonical_copy", [False, True])
def test_continuation_transcript_accepts_agreeing_debug_and_canonical_final_decisions(
    tmp_path: Path,
    include_canonical_copy: bool,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        events = [
            _manifest_event(1, "manifest", run_id="run_continue"),
            _continuation_event(
                2,
                "interaction.started",
                {"user_message": "question"},
            ),
            _continuation_event(
                3,
                "agent.decision_emitted",
                {
                    "decision_payload": {
                        "type": "final_response",
                        "text": " answer ",
                    },
                    "response_payload": {"text": "provider response must not become authoritative"},
                },
            ),
        ]
        if include_canonical_copy:
            events.append(
                _continuation_event(
                    4,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                )
            )
        events.append(
            _continuation_event(
                len(events) + 1,
                "interaction.completed",
                {"result": {}},
            )
        )
        events.append(_session_terminal(len(events) + 1))
        store.append(events)

        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )

        assert transcript["messages"] == [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"},
        ]
        assert "provider response" not in str(transcript)
    finally:
        store.close()


def test_continuation_transcript_reads_only_lifecycle_rows_but_keeps_full_session_cutoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    private_marker = "IRRELEVANT PAYLOAD MUST NOT BE PARSED"
    try:
        store.append(
            [
                _manifest_event(1, "manifest", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "generation.delta",
                    {"content": private_marker},
                ),
                _continuation_event(
                    4,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(
                    5,
                    "tool.completed",
                    {"output": private_marker},
                ),
                _continuation_event(6, "interaction.completed", {"result": {}}),
                _session_terminal(7),
            ]
        )
        original_loads = json.loads

        def guarded_loads(value: str):
            if private_marker in value:
                raise AssertionError("irrelevant telemetry payload was parsed")
            return original_loads(value)

        monkeypatch.setattr("lab.observer.store.json.loads", guarded_loads)
        snapshot = store.archive_snapshot_max_id()

        transcript = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=snapshot,
        )

        assert transcript["messages"] == [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"},
        ]
        assert transcript["cutoff"] == {
            "snapshot_max_event_id": snapshot,
            "first_event_id": 2,
            "last_event_id": 7,
            "first_sequence": 2,
            "last_sequence": 7,
        }
    finally:
        store.close()


def test_continuation_transcript_bounds_lifecycle_rows_before_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "bounded-source", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _session_terminal(5),
            ]
        )
        monkeypatch.setattr("lab.observer.store._MAX_CONTINUATION_SOURCE_ROWS", 3)
        exact = store.continuation_transcript(
            "run_continue",
            "session_continue",
            snapshot_max_id=store.archive_snapshot_max_id(),
        )
        assert exact["messages"] == [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"},
        ]

        monkeypatch.setattr(
            "lab.observer.store._continuation_pairs",
            lambda rows: pytest.fail(f"unbounded rows reached the projector: {rows!r}"),
        )
        oversized_store = ObserverStore(tmp_path / "oversized.sqlite3")
        try:
            oversized_store.append(
                [
                    _manifest_event(1, "oversized-source", run_id="run_continue"),
                    _continuation_event(
                        2,
                        "interaction.started",
                        {"user_message": "question"},
                    ),
                    _continuation_event(
                        3,
                        "agent.decision_emitted",
                        {"type": "final_response", "text": "answer"},
                    ),
                    _continuation_event(4, "interaction.completed", {"result": {}}),
                    _continuation_event(
                        5,
                        "interaction.started",
                        {"user_message": "unfinished"},
                        interaction_id="interaction_unfinished",
                    ),
                    _session_terminal(6),
                ]
            )
            with pytest.raises(ContinuationSourceIneligible, match="bounded input"):
                oversized_store.continuation_transcript(
                    "run_continue",
                    "session_continue",
                    snapshot_max_id=oversized_store.archive_snapshot_max_id(),
                )
        finally:
            oversized_store.close()
    finally:
        store.close()


def test_continuation_transcript_bounds_source_bytes_before_materializing_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    private_marker = "OVERSIZED IRRELEVANT DECISION FIELD"
    try:
        store.append(
            [
                _manifest_event(1, "bounded-bytes", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {
                        "type": "tool_call",
                        "irrelevant": private_marker * 100,
                    },
                ),
                _continuation_event(
                    4,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(5, "interaction.completed", {"result": {}}),
                _session_terminal(6),
            ]
        )
        monkeypatch.setattr("lab.observer.store._MAX_CONTINUATION_SOURCE_BYTES", 512)
        monkeypatch.setattr(
            "lab.observer.store._continuation_pairs",
            lambda rows: pytest.fail(f"oversized source reached the projector: {rows!r}"),
        )

        with pytest.raises(ContinuationSourceIneligible, match="bounded input"):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=store.archive_snapshot_max_id(),
            )
    finally:
        store.close()


@pytest.mark.parametrize(
    "invalid_interaction_id",
    [None, "", " interaction", "interaction ", "i" * 129],
)
def test_continuation_transcript_rejects_every_invalid_interaction_identifier(
    tmp_path: Path,
    invalid_interaction_id: str | None,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append(
            [
                _manifest_event(1, "invalid-id", run_id="run_continue"),
                _continuation_event(
                    2,
                    "interaction.started",
                    {"user_message": "question"},
                ),
                _continuation_event(
                    3,
                    "agent.decision_emitted",
                    {"type": "final_response", "text": "answer"},
                ),
                _continuation_event(4, "interaction.completed", {"result": {}}),
                _session_terminal(5),
            ]
        )
        with store._connection:
            store._connection.execute(
                """
                UPDATE events
                SET interaction_id = ?
                WHERE run_id = 'run_continue' AND sequence = 3
                """,
                (invalid_interaction_id,),
            )

        with pytest.raises(ContinuationSourceIneligible, match="interaction identifier"):
            store.continuation_transcript(
                "run_continue",
                "session_continue",
                snapshot_max_id=store.archive_snapshot_max_id(),
            )
    finally:
        store.close()


def test_store_creates_owner_only_database_and_data_directory(tmp_path: Path) -> None:
    data_dir = tmp_path / "aicomp-observer"
    db_path = data_dir / "observer.sqlite3"
    store = ObserverStore(db_path)
    try:
        store.append([_event(1, "session.created")])
        assert stat.S_ISDIR(os.stat(data_dir).st_mode)
        assert stat.S_IMODE(os.stat(data_dir).st_mode) == 0o700
        assert stat.S_ISREG(os.stat(db_path).st_mode)
        assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600
        for suffix in ("-wal", "-shm"):
            companion = db_path.with_name(f"{db_path.name}{suffix}")
            if companion.exists():
                assert stat.S_IMODE(os.stat(companion).st_mode) == 0o600
    finally:
        store.close()


def test_wait_for_change_wakes_on_append_instead_of_polling(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        woke = threading.Event()

        def wait() -> None:
            store.wait_for_change(timeout_s=10.0, revision=store.revision())
            woke.set()

        waiter = threading.Thread(target=wait)
        waiter.start()
        # Give the waiter time to block before the append that should wake it.
        time.sleep(0.05)
        assert not woke.is_set()

        started = time.monotonic()
        store.append([_event(1, "session.created")])
        assert woke.wait(timeout=5)
        # Waking must come from the notification, not from the 10 s timeout.
        assert time.monotonic() - started < 5
        waiter.join(timeout=5)
        assert not waiter.is_alive()
    finally:
        store.close()


def test_wait_for_change_does_not_sleep_through_an_append_it_raced(tmp_path: Path) -> None:
    """The revision a reader already saw is what makes the wait race-free.

    A reader reads the revision, queries, finds nothing, and only then waits.
    An append landing in that gap notifies nobody, so a bare wait would sleep
    out its whole timeout with events already sitting in the store.
    """

    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        revision = store.revision()
        # The append happens entirely between the reader's revision read and
        # its wait, which is exactly the window a plain notify_all misses.
        store.append([_event(1, "session.created")])

        started = time.monotonic()
        observed = store.wait_for_change(timeout_s=10.0, revision=revision)

        assert time.monotonic() - started < 1
        assert observed != revision
    finally:
        store.close()


def test_wait_for_change_returns_on_timeout_so_heartbeats_stay_on_schedule(
    tmp_path: Path,
) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        started = time.monotonic()
        store.wait_for_change(timeout_s=0.05, revision=store.revision())
        assert time.monotonic() - started >= 0.05

        # A no-op append must not move the revision, so the timeout governs.
        assert store.append([]) == 0
        assert store.revision() == 0
    finally:
        store.close()


def test_wait_for_change_rejects_an_unbounded_or_unanchored_wait(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        for timeout in (0.0, -1.0, None, 1):
            with pytest.raises(ValueError):
                store.wait_for_change(timeout_s=timeout, revision=0)  # type: ignore[arg-type]
        for revision in (None, "0", 1.0):
            with pytest.raises(ValueError):
                store.wait_for_change(timeout_s=1.0, revision=revision)  # type: ignore[arg-type]
    finally:
        store.close()


def test_a_symlinked_database_path_is_rejected_before_anything_is_created(
    tmp_path: Path,
) -> None:
    """sqlite3.connect() follows a symlink and creates its target.

    Validating afterwards would still leave a file written wherever the link
    pointed, so the check has to come first.
    """

    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    outside = tmp_path / "outside.sqlite3"
    (private / "observer.sqlite3").symlink_to(outside)

    with pytest.raises(ValueError, match="observer database file"):
        ObserverStore(private / "observer.sqlite3")

    assert not outside.exists(), "the link target was created before validation"


def test_an_existing_database_with_a_loose_mode_is_rejected(tmp_path: Path) -> None:
    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    database = private / "observer.sqlite3"
    database.touch()
    database.chmod(0o644)

    with pytest.raises(ValueError, match="observer database file"):
        ObserverStore(database)


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_database_hard_links_are_rejected_before_sqlite_changes_the_victim(
    tmp_path: Path,
    suffix: str,
) -> None:
    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    database = private / "observer.sqlite3"
    candidate = database.with_name(f"{database.name}{suffix}")
    victim = tmp_path / f"victim{suffix or '-main'}"
    original = b"outside bytes must remain unchanged"
    victim.write_bytes(original)
    victim.chmod(0o600)
    os.link(victim, candidate)

    with pytest.raises(ValueError, match="exactly one hard link"):
        ObserverStore(database)

    assert victim.read_bytes() == original


def test_a_hard_link_to_a_valid_sqlite_database_leaves_the_victim_unchanged(
    tmp_path: Path,
) -> None:
    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    database = private / "observer.sqlite3"
    victim = tmp_path / "valid-victim.sqlite3"
    with sqlite3.connect(victim) as connection:
        connection.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sentinel VALUES ('preserve me')")
    victim.chmod(0o600)
    original = victim.read_bytes()
    os.link(victim, database)

    with pytest.raises(ValueError, match="exactly one hard link"):
        ObserverStore(database)

    assert victim.read_bytes() == original


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_unsafe_database_companions_are_rejected_before_sqlite_opens_them(
    tmp_path: Path,
    suffix: str,
) -> None:
    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    database = private / "observer.sqlite3"
    companion = database.with_name(f"{database.name}{suffix}")
    outside = tmp_path / f"outside{suffix}"
    companion.symlink_to(outside)

    with pytest.raises(ValueError, match="observer database file"):
        ObserverStore(database)

    assert not database.exists()
    assert not outside.exists()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_loose_database_companions_are_rejected_before_sqlite_opens_them(
    tmp_path: Path,
    suffix: str,
) -> None:
    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    database = private / "observer.sqlite3"
    companion = database.with_name(f"{database.name}{suffix}")
    companion.write_bytes(b"preexisting")
    companion.chmod(0o644)

    with pytest.raises(ValueError, match="mode must be 0600"):
        ObserverStore(database)

    assert not database.exists()
    assert companion.read_bytes() == b"preexisting"


def test_a_database_companion_fifo_is_rejected_without_blocking(tmp_path: Path) -> None:
    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    database = private / "observer.sqlite3"
    fifo = database.with_name(f"{database.name}-wal")
    os.mkfifo(fifo, 0o600)
    finished = threading.Event()
    failure: list[BaseException] = []

    def open_store() -> None:
        try:
            with pytest.raises(ValueError, match="regular file"):
                ObserverStore(database)
        except BaseException as exc:  # pragma: no cover - reported by the assert
            failure.append(exc)
        finally:
            finished.set()

    worker = threading.Thread(target=open_store, daemon=True)
    worker.start()
    assert finished.wait(timeout=5), "opening a database companion FIFO blocked"
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not failure
    assert not database.exists()
