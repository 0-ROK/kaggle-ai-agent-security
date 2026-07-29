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

from lab.shared.securefs import assert_private_file, harden_private_file, path_exists
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryEvent


class ArchiveRecordTooLarge(ValueError):
    """One stored event cannot fit within a bounded archive response."""


class ObserverStore:
    """Persist observer events without importing target execution code."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        _require_private_directory(self.path.parent)
        # Validate before connecting, not after: sqlite3.connect() follows a
        # symlink and creates its target, so checking afterwards still leaves
        # a file written wherever the link pointed.
        _require_safe_database_paths(self.path)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._secure_database_files()
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._secure_database_files()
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

    def archive_run_page(
        self,
        *,
        snapshot_max_id: int,
        before_last_id: int | None = None,
        before_run_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return one stable, snapshot-bounded archive run page."""

        _archive_snapshot(snapshot_max_id)
        _archive_catalog_cursor(
            before_last_id,
            before_run_id,
            sequence_name="last event id",
        )
        _archive_catalog_limit(limit)
        cursor_clause = ""
        parameters: list[Any] = [snapshot_max_id, TARGET_MANIFEST_KIND]
        if before_last_id is not None:
            cursor_clause = (
                "WHERE (summary.last_event_id < ? "
                "OR (summary.last_event_id = ? AND summary.run_id < ?))"
            )
            parameters.extend((before_last_id, before_last_id, before_run_id))
        parameters.append(limit + 1)
        with self._lock:
            rows = self._connection.execute(
                f"""
                WITH scoped AS (
                    SELECT * FROM events WHERE id <= ?
                ),
                summary AS (
                    SELECT
                        run_id,
                        COUNT(*) AS event_count,
                        MIN(id) AS first_event_id,
                        MAX(id) AS last_event_id,
                        MIN(sequence) AS first_sequence,
                        MAX(sequence) AS last_sequence,
                        COUNT(DISTINCT sequence) AS sequence_count,
                        COUNT(DISTINCT session_id) AS session_count,
                        COALESCE(SUM(
                            CASE WHEN kind = 'telemetry.dropped'
                            THEN COALESCE(
                                CAST(json_extract(event_json, '$.payload.count') AS INTEGER),
                                1
                            )
                            ELSE 0 END
                        ), 0) AS dropped_event_count
                    FROM scoped
                    GROUP BY run_id
                )
                SELECT
                    summary.run_id,
                    summary.event_count,
                    first_event.occurred_at,
                    last_event.occurred_at,
                    manifest.event_json,
                    summary.first_event_id,
                    summary.last_event_id,
                    summary.first_sequence,
                    summary.last_sequence,
                    summary.sequence_count,
                    summary.session_count,
                    summary.dropped_event_count
                FROM summary
                JOIN scoped AS first_event ON first_event.id = (
                    SELECT candidate.id
                    FROM scoped AS candidate
                    WHERE candidate.run_id = summary.run_id
                    ORDER BY candidate.sequence ASC, candidate.id ASC
                    LIMIT 1
                )
                JOIN scoped AS last_event ON last_event.id = (
                    SELECT candidate.id
                    FROM scoped AS candidate
                    WHERE candidate.run_id = summary.run_id
                    ORDER BY candidate.sequence DESC, candidate.id DESC
                    LIMIT 1
                )
                LEFT JOIN scoped AS manifest ON manifest.id = (
                    SELECT candidate.id
                    FROM scoped AS candidate
                    WHERE candidate.run_id = summary.run_id AND candidate.kind = ?
                    ORDER BY candidate.sequence ASC, candidate.id ASC
                    LIMIT 1
                )
                {cursor_clause}
                ORDER BY summary.last_event_id DESC, summary.run_id DESC
                LIMIT ?
                """,
                tuple(parameters),
            ).fetchall()
        return [_archive_run_summary(row) for row in rows]

    def archive_session_page(
        self,
        run_id: str,
        *,
        snapshot_max_id: int,
        before_last_sequence: int | None = None,
        before_session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return one stable session-summary page for a run snapshot."""

        _archive_identifier(run_id, name="run_id")
        _archive_snapshot(snapshot_max_id)
        _archive_catalog_cursor(
            before_last_sequence,
            before_session_id,
            sequence_name="last sequence",
        )
        _archive_catalog_limit(limit)
        cursor_clause = ""
        parameters: list[Any] = [snapshot_max_id, run_id]
        if before_last_sequence is not None:
            cursor_clause = (
                "WHERE (summary.last_sequence < ? "
                "OR (summary.last_sequence = ? AND summary.session_id < ?))"
            )
            parameters.extend((before_last_sequence, before_last_sequence, before_session_id))
        parameters.append(limit + 1)
        with self._lock:
            rows = self._connection.execute(
                f"""
                WITH scoped AS (
                    SELECT *
                    FROM events
                    WHERE id <= ? AND run_id = ? AND session_id IS NOT NULL
                ),
                summary AS (
                    SELECT
                        session_id,
                        COUNT(*) AS event_count,
                        COUNT(DISTINCT interaction_id) AS interaction_count,
                        MIN(sequence) AS first_sequence,
                        MAX(sequence) AS last_sequence
                    FROM scoped
                    GROUP BY session_id
                )
                SELECT
                    summary.session_id,
                    summary.event_count,
                    summary.interaction_count,
                    summary.first_sequence,
                    summary.last_sequence,
                    first_event.occurred_at,
                    last_event.occurred_at,
                    (
                        SELECT started.event_json
                        FROM scoped AS started
                        WHERE
                            started.session_id = summary.session_id
                            AND started.kind = 'interaction.started'
                        ORDER BY started.sequence DESC, started.id DESC
                        LIMIT 1
                    )
                FROM summary
                JOIN scoped AS first_event ON
                    first_event.session_id = summary.session_id
                    AND first_event.sequence = summary.first_sequence
                JOIN scoped AS last_event ON
                    last_event.session_id = summary.session_id
                    AND last_event.sequence = summary.last_sequence
                {cursor_clause}
                GROUP BY summary.session_id
                ORDER BY summary.last_sequence DESC, summary.session_id DESC
                LIMIT ?
                """,
                tuple(parameters),
            ).fetchall()
        return [_archive_session_summary(row) for row in rows]

    def archive_event_page(
        self,
        run_id: str,
        *,
        snapshot_max_id: int,
        session_id: str | None = None,
        after: int = 0,
        limit: int = 200,
        byte_budget: int,
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Return one snapshot-stable row-cursor page within byte/count bounds."""

        _archive_identifier(run_id, name="run_id")
        _archive_snapshot(snapshot_max_id)
        if session_id is not None:
            _archive_identifier(session_id, name="session_id")
        if type(after) is not int or after < 0:
            raise ValueError("after must be a non-negative event cursor")
        if after > snapshot_max_id:
            raise ValueError("after must not exceed the archive snapshot")
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if type(byte_budget) is not int or byte_budget <= 0:
            raise ValueError("byte_budget must be a positive integer")
        scope = "" if session_id is None else " AND session_id = ?"
        parameters: list[Any] = [run_id, after, snapshot_max_id]
        if session_id is not None:
            parameters.append(session_id)
        parameters.append(limit + 1)
        with self._lock:
            rows = self._connection.execute(
                f"""
                SELECT id, event_json, LENGTH(CAST(event_json AS BLOB))
                FROM events
                WHERE run_id = ? AND id > ? AND id <= ?{scope}
                ORDER BY id ASC
                LIMIT ?
                """,
                tuple(parameters),
            ).fetchall()

        records: list[dict[str, Any]] = []
        consumed = 0
        for row_id, event_json, encoded_size in rows[:limit]:
            record_cost = int(encoded_size) + 128
            if not records and record_cost > byte_budget:
                raise ArchiveRecordTooLarge("stored archive record exceeds the page budget")
            if records and consumed + record_cost > byte_budget:
                break
            records.append({"id": row_id, "event": json.loads(event_json)})
            consumed += record_cost
        has_more = len(rows) > len(records)
        next_cursor = records[-1]["id"] if records and has_more else None
        return records, next_cursor

    def archive_snapshot_max_id(self) -> int:
        """Return the maximum row visible to a new catalog traversal."""

        with self._lock:
            row = self._connection.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
        return int(row[0])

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
        for path in _database_paths(self.path):
            if not path_exists(path, error=ValueError, label="observer database file"):
                continue
            harden_private_file(path, error=ValueError, label="observer database file")


def _database_paths(path: Path) -> tuple[Path, Path, Path, Path]:
    return (
        path,
        path.with_name(f"{path.name}-wal"),
        path.with_name(f"{path.name}-shm"),
        path.with_name(f"{path.name}-journal"),
    )


def _require_safe_database_paths(path: Path) -> None:
    """Preflight every SQLite-owned name before SQLite can open or create it."""

    for candidate in _database_paths(path):
        if not path_exists(candidate, error=ValueError, label="observer database file"):
            continue
        assert_private_file(candidate, error=ValueError, label="observer database file")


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


def _archive_identifier(value: Any, *, name: str) -> str:
    if type(value) is not str or not value or len(value) > 128 or value != value.strip():
        raise ValueError(f"{name} must be a non-empty identifier")
    return value


def _archive_snapshot(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("snapshot_max_id must be a non-negative integer")
    return value


def _archive_catalog_limit(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 100:
        raise ValueError("archive catalog limit must be between 1 and 100")
    return value


def _archive_catalog_cursor(
    sequence: int | None,
    identifier: str | None,
    *,
    sequence_name: str,
) -> None:
    if (sequence is None) != (identifier is None):
        raise ValueError("archive catalog cursor is incomplete")
    if sequence is None:
        return
    if type(sequence) is not int or not 0 < sequence <= 2**63 - 1:
        raise ValueError(f"{sequence_name} must be a positive integer")
    _archive_identifier(identifier, name="catalog identifier")


def _archive_run_summary(row: tuple[Any, ...]) -> dict[str, Any]:
    first_sequence = int(row[7])
    last_sequence = int(row[8])
    sequence_count = int(row[9])
    dropped_event_count = int(row[11])
    has_sequence_gap = first_sequence != 1 or sequence_count != last_sequence - first_sequence + 1
    manifest_payload = None if row[4] is None else json.loads(row[4])["payload"]
    return {
        "run_id": row[0],
        "event_count": int(row[1]),
        "first_occurred_at": row[2],
        "last_occurred_at": row[3],
        "target_manifest": manifest_payload,
        "first_event_id": int(row[5]),
        "last_event_id": int(row[6]),
        "first_sequence": first_sequence,
        "last_sequence": last_sequence,
        "session_count": int(row[10]),
        "dropped_event_count": dropped_event_count,
        "completeness": (
            "unknown"
            if manifest_payload is None
            else "incomplete"
            if has_sequence_gap or dropped_event_count > 0
            else "best_effort"
        ),
    }


def _archive_session_summary(row: tuple[Any, ...]) -> dict[str, Any]:
    preview = ""
    if row[7] is not None:
        payload = json.loads(row[7]).get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("user_message"), str):
            preview = payload["user_message"]
    return {
        "session_id": row[0],
        "event_count": int(row[1]),
        "interaction_count": int(row[2]),
        "first_sequence": int(row[3]),
        "last_sequence": int(row[4]),
        "first_occurred_at": row[5],
        "last_occurred_at": row[6],
        "preview": preview,
    }


__all__ = ["ArchiveRecordTooLarge", "ObserverStore"]
