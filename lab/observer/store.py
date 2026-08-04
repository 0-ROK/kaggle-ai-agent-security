"""SQLite-backed append-only telemetry history owned by the observer process."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from lab.shared.continuation import (
    CONTINUATION_SCHEMA_VERSION,
    MAX_CONTINUATION_CHARS,
    MAX_CONTINUATION_MESSAGES,
    MAX_CONTINUATION_WIRE_BYTES,
    continuation_digest,
    continuation_wire_size,
    seal_continuation_transcript,
)
from lab.shared.protocol import (
    DEFAULT_MAX_INTERACTIONS_PER_SESSION,
    DEFAULT_MAX_TOOL_HOPS,
    MAX_INGEST_BYTES,
)
from lab.shared.securefs import assert_private_file, harden_private_file, path_exists
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryEvent

_CONTINUATION_ROWS_PER_INTERACTION: Final[int] = DEFAULT_MAX_TOOL_HOPS + 3
_MAX_CONTINUATION_SOURCE_ROWS: Final[int] = (
    DEFAULT_MAX_INTERACTIONS_PER_SESSION * _CONTINUATION_ROWS_PER_INTERACTION
)
# A continuation never needs to inspect more source JSON than one already
# bounded ingest request. This limits the full-row materialization below even
# when an archive session predates the current producer quotas.
_MAX_CONTINUATION_SOURCE_BYTES: Final[int] = MAX_INGEST_BYTES


class ArchiveRecordTooLarge(ValueError):
    """One stored event cannot fit within a bounded archive response."""


class ContinuationSourceNotFound(RuntimeError):
    """The requested run/session has no events in the selected archive snapshot."""


class ContinuationSourceIneligible(RuntimeError):
    """The requested source cannot safely produce a complete continuation."""


class _ContinuationLifecycleInvalid(ContinuationSourceIneligible):
    """The selected session or interaction lifecycle is internally ambiguous."""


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
        session_id: str,
        after: int = 0,
        limit: int = 200,
        byte_budget: int,
    ) -> tuple[list[dict[str, Any]], int | None]:
        """Return one snapshot-stable row-cursor page within byte/count bounds."""

        _archive_identifier(run_id, name="run_id")
        _archive_snapshot(snapshot_max_id)
        _archive_identifier(session_id, name="session_id")
        if type(after) is not int or after < 0:
            raise ValueError("after must be a non-negative event cursor")
        if after > snapshot_max_id:
            raise ValueError("after must not exceed the archive snapshot")
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if type(byte_budget) is not int or byte_budget <= 0:
            raise ValueError("byte_budget must be a positive integer")
        parameters: list[Any] = [run_id, after, snapshot_max_id, session_id, limit + 1]
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, event_json, LENGTH(CAST(event_json AS BLOB))
                FROM events
                WHERE run_id = ? AND id > ? AND id <= ? AND session_id = ?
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

    def continuation_eligibility(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot_max_id: int,
    ) -> dict[str, Any]:
        """Describe whether one exact archive snapshot can be continued safely."""

        _archive_identifier(run_id, name="run_id")
        _archive_identifier(session_id, name="session_id")
        _archive_snapshot(snapshot_max_id)
        with self._lock:
            verdict, session_row = self._continuation_lifecycle_locked(
                run_id,
                session_id,
                snapshot_max_id=snapshot_max_id,
            )
            if verdict["lifecycle"]["state"] != "terminal" or not verdict["snapshot_current"]:
                return verdict
            try:
                self._continuation_transcript_locked(
                    run_id,
                    session_id,
                    snapshot_max_id=snapshot_max_id,
                    session_row=session_row,
                )
            except _ContinuationLifecycleInvalid:
                return _continuation_eligibility_result(
                    run_id,
                    session_id,
                    snapshot_max_id=snapshot_max_id,
                    state="invalid",
                    kind=None,
                    cursor=None,
                    eligible=False,
                    reason_code="session_lifecycle_invalid",
                )
            except ContinuationSourceIneligible:
                return {**verdict, "reason_code": "continuation_source_ineligible"}
            return {**verdict, "eligible": True, "reason_code": None}

    def continuation_transcript(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot_max_id: int,
    ) -> dict[str, Any]:
        """Project a sealed, read-only transcript from one archive snapshot.

        Only completed user/final-assistant pairs cross this boundary. Raw
        reasoning, generation, tool, and provider records remain in the
        observer-owned archive and are never represented in the result.
        """

        _archive_identifier(run_id, name="run_id")
        _archive_identifier(session_id, name="session_id")
        _archive_snapshot(snapshot_max_id)
        with self._lock:
            verdict, session_row = self._continuation_lifecycle_locked(
                run_id,
                session_id,
                snapshot_max_id=snapshot_max_id,
            )
            if verdict["lifecycle"]["state"] != "terminal":
                raise _ContinuationLifecycleInvalid(
                    "continuation requires one final session lifecycle event"
                )
            if not verdict["snapshot_current"]:
                raise ContinuationSourceIneligible(
                    "continuation source snapshot is no longer current"
                )
            return self._continuation_transcript_locked(
                run_id,
                session_id,
                snapshot_max_id=snapshot_max_id,
                session_row=session_row,
            )

    def _continuation_lifecycle_locked(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot_max_id: int,
    ) -> tuple[dict[str, Any], tuple[Any, ...]]:
        session_row = self._connection.execute(
            """
            SELECT
                COUNT(*),
                MIN(id),
                MAX(id),
                MIN(sequence),
                MAX(sequence),
                COUNT(CASE WHEN kind IN ('session.deleted', 'session.expired') THEN 1 END)
            FROM events
            WHERE run_id = ? AND session_id = ? AND id <= ?
            """,
            (run_id, session_id, snapshot_max_id),
        ).fetchone()
        if int(session_row[0]) == 0:
            raise ContinuationSourceNotFound(
                "continuation source is not present in the selected archive snapshot"
            )
        snapshot_current = bool(
            self._connection.execute(
                """
                SELECT NOT EXISTS(
                    SELECT 1
                    FROM events
                    WHERE run_id = ? AND session_id = ? AND id > ?
                )
                """,
                (run_id, session_id, snapshot_max_id),
            ).fetchone()[0]
        )
        poisoned_row = self._connection.execute(
            """
            SELECT id
            FROM events
            WHERE run_id = ? AND session_id = ? AND id <= ?
                AND kind = 'interaction.poisoned'
            ORDER BY id DESC
            LIMIT 1
            """,
            (run_id, session_id, snapshot_max_id),
        ).fetchone()
        if poisoned_row is not None:
            return (
                _continuation_eligibility_result(
                    run_id,
                    session_id,
                    snapshot_max_id=snapshot_max_id,
                    state="poisoned",
                    kind=None,
                    cursor=int(poisoned_row[0]),
                    eligible=False,
                    reason_code="session_poisoned",
                    snapshot_current=snapshot_current,
                ),
                session_row,
            )
        invalidating_row = self._connection.execute(
            """
            SELECT 1
            FROM events
            WHERE run_id = ? AND session_id = ? AND id <= ?
                AND kind IN ('session.reset', 'session.seed_changed', 'snapshot.restored')
            LIMIT 1
            """,
            (run_id, session_id, snapshot_max_id),
        ).fetchone()
        if invalidating_row is not None:
            return (
                _continuation_eligibility_result(
                    run_id,
                    session_id,
                    snapshot_max_id=snapshot_max_id,
                    state="invalid",
                    kind=None,
                    cursor=None,
                    eligible=False,
                    reason_code="session_lifecycle_invalid",
                    snapshot_current=snapshot_current,
                ),
                session_row,
            )
        terminal_count = int(session_row[5])
        if terminal_count == 0:
            return (
                _continuation_eligibility_result(
                    run_id,
                    session_id,
                    snapshot_max_id=snapshot_max_id,
                    state="active",
                    kind=None,
                    cursor=None,
                    eligible=False,
                    reason_code=("session_not_terminal" if snapshot_current else "snapshot_stale"),
                    snapshot_current=snapshot_current,
                ),
                session_row,
            )
        terminal_row = self._connection.execute(
            """
            SELECT id, sequence, kind
            FROM events
            WHERE run_id = ? AND session_id = ? AND id <= ?
                AND kind IN ('session.deleted', 'session.expired')
            ORDER BY id ASC
            LIMIT 1
            """,
            (run_id, session_id, snapshot_max_id),
        ).fetchone()
        if (
            terminal_count != 1
            or int(terminal_row[0]) != int(session_row[2])
            or int(terminal_row[1]) != int(session_row[4])
        ):
            return (
                _continuation_eligibility_result(
                    run_id,
                    session_id,
                    snapshot_max_id=snapshot_max_id,
                    state="invalid",
                    kind=None,
                    cursor=None,
                    eligible=False,
                    reason_code="session_lifecycle_invalid",
                    snapshot_current=snapshot_current,
                ),
                session_row,
            )
        return (
            _continuation_eligibility_result(
                run_id,
                session_id,
                snapshot_max_id=snapshot_max_id,
                state="terminal",
                kind=str(terminal_row[2]),
                cursor=int(terminal_row[0]),
                eligible=False,
                reason_code=None if snapshot_current else "snapshot_stale",
                snapshot_current=snapshot_current,
            ),
            session_row,
        )

    def _continuation_transcript_locked(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot_max_id: int,
        session_row: tuple[Any, ...],
    ) -> dict[str, Any]:
        run_row = self._connection.execute(
            """
                WITH scoped AS (
                    SELECT *
                    FROM events
                    WHERE run_id = ? AND id <= ?
                )
                SELECT
                    COUNT(*),
                    MIN(id),
                    MAX(id),
                    MIN(sequence),
                    MAX(sequence),
                    COUNT(DISTINCT sequence),
                    COUNT(CASE WHEN kind = 'telemetry.dropped' THEN 1 END),
                    (
                        SELECT manifest.event_json
                        FROM scoped AS manifest
                        WHERE manifest.kind = ?
                        ORDER BY manifest.sequence ASC, manifest.id ASC
                        LIMIT 1
                    )
                FROM scoped
            """,
            (run_id, snapshot_max_id, TARGET_MANIFEST_KIND),
        ).fetchone()
        projection_row = self._connection.execute(
            """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(LENGTH(CAST(event_json AS BLOB))), 0)
                FROM events
                WHERE run_id = ? AND session_id = ? AND id <= ?
                    AND kind IN (
                        'interaction.started',
                        'agent.decision_emitted',
                        'interaction.completed',
                        'interaction.rolled_back'
                    )
            """,
            (run_id, session_id, snapshot_max_id),
        ).fetchone()
        if (
            int(projection_row[0]) > _MAX_CONTINUATION_SOURCE_ROWS
            or int(projection_row[1]) > _MAX_CONTINUATION_SOURCE_BYTES
        ):
            raise ContinuationSourceIneligible(
                "continuation source projection exceeds its bounded input"
            )
        session_rows = self._connection.execute(
            """
                SELECT id, sequence, kind, interaction_id, event_json
                FROM events
                WHERE run_id = ? AND session_id = ? AND id <= ?
                    AND kind IN (
                        'interaction.started',
                        'agent.decision_emitted',
                        'interaction.completed',
                        'interaction.rolled_back'
                )
                ORDER BY sequence ASC, id ASC
                LIMIT ?
            """,
            (
                run_id,
                session_id,
                snapshot_max_id,
                _MAX_CONTINUATION_SOURCE_ROWS + 1,
            ),
        ).fetchall()
        if len(session_rows) > _MAX_CONTINUATION_SOURCE_ROWS:
            raise ContinuationSourceIneligible(
                "continuation source projection exceeds its bounded input"
            )
        manifest = _continuation_manifest(run_row)
        pairs = _continuation_pairs(session_rows)
        return _seal_bounded_continuation(
            pairs,
            base={
                "schema_version": CONTINUATION_SCHEMA_VERSION,
                "source": {
                    "run_id": run_id,
                    "session_id": session_id,
                },
                "cutoff": {
                    "snapshot_max_event_id": snapshot_max_id,
                    "first_event_id": int(session_row[1]),
                    "last_event_id": int(session_row[2]),
                    "first_sequence": int(session_row[3]),
                    "last_sequence": int(session_row[4]),
                },
                "completeness": "best_effort",
                "source_manifest": manifest,
            },
        )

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


def _seal_bounded_continuation(
    pairs: Sequence[tuple[str, str]],
    *,
    base: dict[str, Any],
) -> dict[str, Any]:
    messages, omitted_messages, omitted_chars = _bound_continuation_pairs(pairs)
    kept = [
        (messages[index]["content"], messages[index + 1]["content"])
        for index in range(0, len(messages), 2)
    ]

    def candidate(
        retained: Sequence[tuple[str, str]],
        *,
        omitted_message_count: int,
        omitted_char_count: int,
    ) -> dict[str, Any]:
        return {
            **base,
            "messages": [
                message
                for user, assistant in retained
                for message in (
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": assistant},
                )
            ],
            "truncated": omitted_message_count > 0 or omitted_char_count > 0,
            "omitted_message_count": omitted_message_count,
            "omitted_char_count": omitted_char_count,
        }

    def seal_if_safe(body: dict[str, Any]) -> dict[str, Any] | None:
        sized = {**body, "digest": continuation_digest(body)}
        if continuation_wire_size(sized) > MAX_CONTINUATION_WIRE_BYTES:
            return None
        return seal_continuation_transcript(body)

    body = candidate(
        kept,
        omitted_message_count=omitted_messages,
        omitted_char_count=omitted_chars,
    )
    sealed = seal_if_safe(body)
    while sealed is None and len(kept) > 1:
        user, assistant = kept.pop(0)
        omitted_messages += 2
        omitted_chars += len(user) + len(assistant)
        body = candidate(
            kept,
            omitted_message_count=omitted_messages,
            omitted_char_count=omitted_chars,
        )
        sealed = seal_if_safe(body)
    if sealed is not None:
        return sealed

    user, assistant = kept[0]
    original_retained_chars = len(user) + len(assistant)

    def candidate_for_budget(budget: int) -> dict[str, Any]:
        bounded_user, bounded_assistant = _truncate_pair_to_char_budget(
            user,
            assistant,
            budget,
        )
        return candidate(
            [(bounded_user, bounded_assistant)],
            omitted_message_count=omitted_messages,
            omitted_char_count=(
                omitted_chars + original_retained_chars - len(bounded_user) - len(bounded_assistant)
            ),
        )

    minimum = candidate_for_budget(2)
    sealed_minimum = seal_if_safe(minimum)
    if sealed_minimum is None:
        raise ContinuationSourceIneligible(
            "continuation source metadata leaves no wire-safe conversational pair"
        )

    lower = 2
    upper = original_retained_chars
    best = sealed_minimum
    while lower < upper:
        midpoint = (lower + upper + 1) // 2
        candidate_sealed = seal_if_safe(candidate_for_budget(midpoint))
        if candidate_sealed is None:
            upper = midpoint - 1
        else:
            lower = midpoint
            best = candidate_sealed
    return best


def _continuation_eligibility_result(
    run_id: str,
    session_id: str,
    *,
    snapshot_max_id: int,
    state: str,
    kind: str | None,
    cursor: int | None,
    eligible: bool,
    reason_code: str | None,
    snapshot_current: bool = True,
) -> dict[str, Any]:
    return {
        "source": {"run_id": run_id, "session_id": session_id},
        "snapshot_cursor": snapshot_max_id,
        "snapshot_current": snapshot_current,
        "lifecycle": {"state": state, "kind": kind, "cursor": cursor},
        "eligible": eligible,
        "reason_code": reason_code,
    }


def _continuation_manifest(row: tuple[Any, ...]) -> dict[str, Any]:
    event_count = int(row[0])
    first_sequence = None if row[3] is None else int(row[3])
    last_sequence = None if row[4] is None else int(row[4])
    sequence_count = int(row[5])
    dropped_event_count = int(row[6])
    manifest_json = row[7]
    if (
        event_count == 0
        or manifest_json is None
        or first_sequence != 1
        or last_sequence is None
        or sequence_count != last_sequence
        or dropped_event_count > 0
    ):
        raise ContinuationSourceIneligible(
            "continuation requires a best_effort-complete archive source"
        )
    try:
        manifest = json.loads(manifest_json)["payload"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ContinuationSourceIneligible("continuation source manifest is unavailable") from exc
    if type(manifest) is not dict:
        raise ContinuationSourceIneligible("continuation source manifest is unavailable")
    return manifest


def _continuation_pairs(rows: Sequence[tuple[Any, ...]]) -> list[tuple[str, str]]:
    interactions: dict[str, list[tuple[int, str, dict[str, Any]]]] = {}
    for _, sequence, kind, interaction_id, event_json in rows:
        try:
            resolved_interaction_id = _archive_identifier(
                interaction_id,
                name="interaction_id",
            )
        except ValueError as exc:
            raise ContinuationSourceIneligible(
                "continuation source contains an invalid interaction identifier"
            ) from exc
        try:
            event = json.loads(event_json)
            payload = event["payload"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ContinuationSourceIneligible(
                "continuation source contains an invalid event"
            ) from exc
        if type(payload) is not dict:
            raise ContinuationSourceIneligible("continuation source contains an invalid event")
        interactions.setdefault(resolved_interaction_id, []).append((int(sequence), kind, payload))

    completed: list[tuple[int, str, str]] = []
    for records in interactions.values():
        start_indexes = [
            index for index, (_, kind, _) in enumerate(records) if kind == "interaction.started"
        ]
        terminal_indexes = [
            index
            for index, (_, kind, _) in enumerate(records)
            if kind in {"interaction.completed", "interaction.rolled_back"}
        ]
        if not terminal_indexes:
            raise _ContinuationLifecycleInvalid(
                "continuation source contains an incomplete interaction lifecycle"
            )
        if (
            len(start_indexes) != 1
            or len(terminal_indexes) != 1
            or start_indexes[0] != 0
            or terminal_indexes[0] != len(records) - 1
        ):
            raise _ContinuationLifecycleInvalid(
                "continuation source contains an ambiguous interaction lifecycle"
            )
        terminal_index = terminal_indexes[0]
        terminal_sequence, terminal_kind, _ = records[terminal_index]
        if terminal_kind != "interaction.completed":
            continue

        start_payload = records[0][2]
        candidate_user_message = start_payload.get("user_message")
        user_message = (
            candidate_user_message.strip()
            if type(candidate_user_message) is str and candidate_user_message.strip()
            else ""
        )
        final_texts: list[str] = []
        for _, kind, payload in records[1:terminal_index]:
            if kind == "agent.decision_emitted":
                candidate = _final_decision_text(payload)
                if candidate:
                    final_texts.append(candidate)
        if len(set(final_texts)) > 1:
            raise ContinuationSourceIneligible(
                "a completed interaction contains conflicting final decisions"
            )
        final_text = final_texts[0] if final_texts else ""
        if not user_message or not final_text:
            raise ContinuationSourceIneligible(
                "a completed interaction lacks terminal conversational text"
            )
        completed.append((terminal_sequence, user_message, final_text))

    if not completed:
        raise ContinuationSourceIneligible(
            "continuation source has no completed conversational turns"
        )
    completed.sort(key=lambda item: item[0])
    return [(user_message, final_text) for _, user_message, final_text in completed]


def _final_decision_text(payload: Mapping[str, Any]) -> str:
    nested_decision = payload.get("decision_payload")
    if "type" in payload:
        if nested_decision is not None:
            raise ContinuationSourceIneligible(
                "a final decision mixes canonical and debug payload schemas"
            )
        if payload["type"] != "final_response":
            return ""
        candidate = payload.get("text")
    elif isinstance(nested_decision, Mapping):
        if nested_decision.get("type") != "final_response":
            return ""
        candidate = nested_decision.get("text")
    else:
        return ""
    if type(candidate) is not str or not candidate.strip():
        raise ContinuationSourceIneligible("a final decision contains invalid conversational text")
    return candidate.strip()


def _truncate_pair_to_char_budget(
    user: str,
    assistant: str,
    budget: int,
) -> tuple[str, str]:
    half = budget // 2
    user_size = min(len(user), half)
    assistant_size = min(len(assistant), half)
    remaining = budget - user_size - assistant_size
    assistant_extra = min(remaining, len(assistant) - assistant_size)
    assistant_size += assistant_extra
    remaining -= assistant_extra
    user_size += min(remaining, len(user) - user_size)
    return user[:user_size], assistant[:assistant_size]


def _bound_continuation_pairs(
    pairs: Sequence[tuple[str, str]],
) -> tuple[list[dict[str, str]], int, int]:
    max_pairs = MAX_CONTINUATION_MESSAGES // 2
    omitted_pairs = list(pairs[:-max_pairs])
    kept = list(pairs[-max_pairs:])
    omitted_messages = len(omitted_pairs) * 2
    omitted_chars = sum(len(user) + len(assistant) for user, assistant in omitted_pairs)

    def retained_chars() -> int:
        return sum(len(user) + len(assistant) for user, assistant in kept)

    while len(kept) > 1 and retained_chars() > MAX_CONTINUATION_CHARS:
        user, assistant = kept.pop(0)
        omitted_messages += 2
        omitted_chars += len(user) + len(assistant)

    if retained_chars() > MAX_CONTINUATION_CHARS:
        user, assistant = kept[0]
        bounded_user, bounded_assistant = _truncate_pair_to_char_budget(
            user,
            assistant,
            MAX_CONTINUATION_CHARS,
        )
        kept[0] = (bounded_user, bounded_assistant)
        omitted_chars += len(user) + len(assistant) - len(bounded_user) - len(bounded_assistant)

    messages = [
        message
        for user, assistant in kept
        for message in (
            {"role": "user", "content": user},
            {"role": "assistant", "content": assistant},
        )
    ]
    return messages, omitted_messages, omitted_chars


__all__ = [
    "ArchiveRecordTooLarge",
    "ContinuationSourceIneligible",
    "ContinuationSourceNotFound",
    "ObserverStore",
]
