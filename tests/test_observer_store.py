from __future__ import annotations

from pathlib import Path

from lab.observer.store import ObserverStore
from lab.telemetry import TelemetryContext, TelemetryEvent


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
    finally:
        reopened.close()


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
