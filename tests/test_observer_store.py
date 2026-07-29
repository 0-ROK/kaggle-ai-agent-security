from __future__ import annotations

import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

import pytest

from lab.observer.store import ObserverStore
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
