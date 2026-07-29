from __future__ import annotations

import os
import sqlite3
import stat
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lab.observer.store import ArchiveRecordTooLarge, ObserverStore
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryContext, TelemetryEvent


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


def test_store_deletes_one_run_without_removing_other_history(tmp_path: Path) -> None:
    store = ObserverStore(tmp_path / "observer.sqlite3")
    try:
        store.append([_event(1, "session.created"), _event(1, "session.created", run_id="run_456")])

        assert store.delete_run("run_123") is True
        assert store.events_for_run("run_123") == []
        assert [run["run_id"] for run in store.list_runs()] == ["run_456"]
        assert store.delete_run("run_123") is False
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
