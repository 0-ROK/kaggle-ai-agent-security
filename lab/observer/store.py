"""SQLite-backed append-only telemetry history owned by the observer process."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from lab.shared.securefs import assert_private_file, path_exists
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryEvent


class ObserverStore:
    """Persist observer events without importing target execution code."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        _require_private_directory(self.path.parent)
        # Validate before connecting, not after: sqlite3.connect() follows a
        # symlink and creates its target, so checking afterwards still leaves
        # a file written wherever the link pointed.
        _require_safe_database_path(self.path)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._lock = threading.RLock()
        # Live readers block on this instead of polling, so an idle console
        # costs no queries and a new event reaches it without a poll delay.
        self._changed = threading.Condition(self._lock)
        # A bare wait would miss an append that lands between a reader's query
        # and its wait.  The revision lets a reader say what it already saw.
        self._revision = 0
        self._create_schema()
        self._secure_database_files()

    def close(self) -> None:
        with self._lock:
            self._secure_database_files()
            self._connection.close()

    def append(self, events: Sequence[TelemetryEvent]) -> int:
        if not isinstance(events, Sequence) or not all(
            isinstance(event, TelemetryEvent) for event in events
        ):
            raise TypeError("events must be a sequence of TelemetryEvent values")
        if not events:
            return 0
        inserted = 0
        with self._lock, self._connection:
            for event in events:
                value = event.to_dict()
                self._connection.execute(
                    """
                    INSERT INTO runs(run_id, first_occurred_at, last_occurred_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET last_occurred_at=excluded.last_occurred_at
                    """,
                    (event.run_id, event.occurred_at, event.occurred_at),
                )
                cursor = self._connection.execute(
                    """
                    INSERT OR IGNORE INTO events(
                        event_id, run_id, sequence, occurred_at, kind,
                        session_id, interaction_id, turn_id, event_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.event_id,
                        event.run_id,
                        event.sequence,
                        event.occurred_at,
                        event.kind,
                        event.context.session_id,
                        event.context.interaction_id,
                        event.context.turn_id,
                        json.dumps(
                            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                        ),
                    ),
                )
                inserted += cursor.rowcount
            self._secure_database_files()
            if inserted:
                self._revision += 1
                self._changed.notify_all()
        return inserted

    def revision(self) -> int:
        """Return a counter that changes whenever :meth:`append` stores events.

        A reader reads this *before* querying, so an append that lands between
        the query and the wait is still observed rather than slept through.
        """

        with self._lock:
            return self._revision

    def wait_for_change(self, *, timeout_s: float, revision: int) -> int:
        """Block until the revision moves past *revision*, or until *timeout_s*.

        The timeout still bounds the wait so a caller keeps its own periodic
        obligations -- heartbeats, session revocation checks -- on schedule.
        """

        if type(timeout_s) is not float or not timeout_s > 0:
            raise ValueError("timeout_s must be a positive float")
        if type(revision) is not int:
            raise ValueError("revision must be an integer from revision()")
        with self._changed:
            self._changed.wait_for(lambda: self._revision != revision, timeout_s)
            return self._revision

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT
                    runs.run_id,
                    COUNT(events.id),
                    runs.first_occurred_at,
                    runs.last_occurred_at,
                    (
                        SELECT manifest_events.event_json
                        FROM events AS manifest_events
                        WHERE
                            manifest_events.run_id = runs.run_id
                            AND manifest_events.kind = ?
                        ORDER BY manifest_events.sequence ASC, manifest_events.id ASC
                        LIMIT 1
                    )
                FROM runs LEFT JOIN events ON events.run_id = runs.run_id
                GROUP BY runs.run_id
                ORDER BY runs.last_occurred_at DESC, runs.run_id DESC
                """,
                (TARGET_MANIFEST_KIND,),
            ).fetchall()
        return [
            {
                "run_id": row[0],
                "event_count": row[1],
                "first_occurred_at": row[2],
                "last_occurred_at": row[3],
                "target_manifest": (None if row[4] is None else json.loads(row[4])["payload"]),
            }
            for row in rows
        ]

    def events_after(self, event_id: int, *, limit: int = 200) -> list[dict[str, Any]]:
        if type(event_id) is not int or event_id < 0:
            raise ValueError("event_id must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, event_json FROM events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (event_id, limit),
            ).fetchall()
        return [{"id": row[0], "event": json.loads(row[1])} for row in rows]

    def events_for_run(
        self,
        run_id: str,
        *,
        after: int = 0,
        limit: int = 1_000,
    ) -> list[dict[str, Any]]:
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a non-empty string")
        if type(after) is not int or after < 0:
            raise ValueError("after must be a non-negative event cursor")
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, event_json FROM events
                WHERE run_id = ? AND id > ?
                ORDER BY id ASC LIMIT ?
                """,
                (run_id, after, limit),
            ).fetchall()
        return [{"id": row[0], "event": json.loads(row[1])} for row in rows]

    def events_for_session(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int = 0,
        limit: int = 1_000,
    ) -> list[dict[str, Any]]:
        """Return one observation session without exposing adjacent run events."""

        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        if type(after) is not int or after < 0:
            raise ValueError("after must be a non-negative event cursor")
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, event_json FROM events
                WHERE run_id = ? AND session_id = ? AND id > ?
                ORDER BY id ASC LIMIT ?
                """,
                (run_id, session_id, after, limit),
            ).fetchall()
        return [{"id": row[0], "event": json.loads(row[1])} for row in rows]

    def delete_run(self, run_id: str) -> bool:
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a non-empty string")
        with self._lock, self._connection:
            cursor = self._connection.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
        return cursor.rowcount == 1

    def _create_schema(self) -> None:
        with self._lock, self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    first_occurred_at TEXT NOT NULL,
                    last_occurred_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL,
                    occurred_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    session_id TEXT,
                    interaction_id TEXT,
                    turn_id TEXT,
                    event_json TEXT NOT NULL,
                    UNIQUE(run_id, sequence)
                );
                CREATE INDEX IF NOT EXISTS events_run_sequence_idx ON events(run_id, sequence);
                CREATE INDEX IF NOT EXISTS events_session_idx
                    ON events(run_id, session_id, id);
                """
            )

    def _secure_database_files(self) -> None:
        for path in (
            self.path,
            self.path.with_name(f"{self.path.name}-wal"),
            self.path.with_name(f"{self.path.name}-shm"),
        ):
            if not path.exists():
                continue
            try:
                metadata = path.lstat()
            except OSError as exc:
                raise ValueError("observer database file is unavailable") from exc
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
                raise ValueError("observer database file must be a current-user regular file")
            try:
                os.chmod(path, 0o600)
            except OSError as exc:
                raise ValueError("observer database file permissions cannot be secured") from exc


def _require_safe_database_path(path: Path) -> None:
    """Reject a database path that is not already an owner-private regular file.

    A path that does not exist yet is left to SQLite to create; the mode is
    then tightened by :meth:`ObserverStore._secure_database_files`.
    """

    if not path_exists(path, error=ValueError, label="observer database file"):
        return
    assert_private_file(path, error=ValueError, label="observer database file")


def _require_private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        metadata = path.lstat()
    except OSError as exc:
        raise ValueError("observer data directory is unavailable") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise ValueError("observer data directory must be a current-user mode-0700 directory")


__all__ = ["ObserverStore"]
