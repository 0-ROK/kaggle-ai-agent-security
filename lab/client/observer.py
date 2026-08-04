"""Strict read-only client for one Observer run/session telemetry scope."""

from __future__ import annotations

import math
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any, Final

from lab.shared.archive_snapshot import decode_archive_snapshot_envelope
from lab.shared.continuation import validate_continuation_transcript
from lab.shared.httpclient import (
    build_local_opener,
    is_url_timeout,
    validate_loopback_url,
)
from lab.shared.protocol import (
    MAX_RESPONSE_BYTES,
    LabError,
    decode_json_object,
    validate_token,
)
from lab.telemetry import TelemetryEvent

_JSON_CONTENT_TYPE: Final[str] = "application/json"
_SSE_CONTENT_TYPE: Final[str] = "text/event-stream"
_MAX_IDENTIFIER_CHARS: Final[int] = 128


class ObserverReaderError(LabError):
    """A safe Observer reader transport or response error."""


def _reader_error(status: int, code: str, message: str) -> ObserverReaderError:
    return ObserverReaderError(status, code, message)


def _scope_identifier(value: str, *, name: str) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > _MAX_IDENTIFIER_CHARS
        or value != value.strip()
    ):
        raise ValueError(f"{name} must be a non-empty identifier")
    return value


def _cursor(value: int, *, name: str = "after") -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative event cursor")
    return value


def _archive_event_cursor(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("after must be a non-negative numeric archive event cursor")
    return value


def _archive_snapshot(value: Any) -> str:
    try:
        decode_archive_snapshot_envelope(value)
    except ValueError as exc:
        raise ValueError("snapshot must be an opaque archive snapshot token") from exc
    return value


class ObserverReaderClient:
    """Read telemetry for one explicitly named scope without control authority."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 30.0,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        base_url = validate_loopback_url(
            base_url,
            name="base_url",
            schemes={"http", "https"},
        )
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise TypeError("timeout_s must be a number")
        if timeout_s <= 0 or not math.isfinite(timeout_s):
            raise ValueError("timeout_s must be finite and positive")
        if type(max_response_bytes) is not int:
            raise TypeError("max_response_bytes must be an integer")
        if not 1 <= max_response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError(f"max_response_bytes must be between 1 and {MAX_RESPONSE_BYTES}")

        self._base_url = base_url
        self._token = validate_token(token)
        self._timeout_s = float(timeout_s)
        self._max_response_bytes = max_response_bytes
        self._opener = build_local_opener()

    @property
    def base_url(self) -> str:
        return self._base_url

    def health(self) -> dict[str, str]:
        response = self._request_json("/v1/read/health")
        if response != {"status": "ok"}:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an invalid health document",
            )
        return {"status": "ok"}

    def stream(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int = 0,
        last_event_id: int | None = None,
        heartbeat: Callable[[], None] | None = None,
        caught_up: Callable[[int], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Iterate raw SSE records, using either cursor form for reconnects."""

        run_id = _scope_identifier(run_id, name="run_id")
        session_id = _scope_identifier(session_id, name="session_id")
        after = _cursor(after)
        if last_event_id is not None:
            last_event_id = _cursor(last_event_id, name="last_event_id")
        if heartbeat is not None and not callable(heartbeat):
            raise TypeError("heartbeat must be callable")
        if caught_up is not None and not callable(caught_up):
            raise TypeError("caught_up must be callable")
        return self._stream(
            run_id,
            session_id,
            after=after,
            last_event_id=last_event_id,
            heartbeat=heartbeat,
            caught_up=caught_up,
        )

    def _stream(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int,
        last_event_id: int | None,
        heartbeat: Callable[[], None] | None,
        caught_up: Callable[[int], None] | None,
    ) -> Iterator[dict[str, Any]]:
        query = urllib.parse.urlencode(
            {
                "run_id": run_id,
                "session_id": session_id,
                "after": after,
            }
        )
        headers = self._headers(accept=_SSE_CONTENT_TYPE)
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        request = urllib.request.Request(
            f"{self._base_url}/v1/read/stream?{query}",
            headers=headers,
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=self._timeout_s) as response:
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
                if content_type.strip().casefold() != _SSE_CONTENT_TYPE:
                    raise _reader_error(
                        502,
                        "invalid_observer_response",
                        "observer reader stream has an invalid Content-Type",
                    )
                fields: dict[str, str] = {}
                frame_bytes = 0
                expected_cursor = max(after, last_event_id or 0)
                caught_up_seen = False
                while True:
                    line = response.readline(self._max_response_bytes + 1)
                    if not line:
                        if fields:
                            raise _reader_error(
                                502,
                                "invalid_observer_response",
                                "observer reader stream ended within an event",
                            )
                        return
                    frame_bytes += len(line)
                    if frame_bytes > self._max_response_bytes:
                        raise _reader_error(
                            502,
                            "observer_response_too_large",
                            "observer reader event exceeds the configured size limit",
                        )
                    if len(line) > self._max_response_bytes or not line.endswith(b"\n"):
                        raise _reader_error(
                            502,
                            "invalid_observer_response",
                            "observer reader stream contains an invalid line",
                        )
                    try:
                        text = line.decode("utf-8").rstrip("\r\n")
                    except UnicodeDecodeError as exc:
                        raise _reader_error(
                            502,
                            "invalid_observer_response",
                            "observer reader stream is not valid UTF-8",
                        ) from exc
                    if not text:
                        if fields:
                            if fields.get("event") == "caught-up":
                                cursor = self._caught_up_cursor_from_sse(fields)
                                if caught_up_seen or cursor != expected_cursor:
                                    raise _reader_error(
                                        502,
                                        "invalid_observer_response",
                                        "observer reader stream contains an invalid caught-up cursor",
                                    )
                                caught_up_seen = True
                                if caught_up is not None:
                                    caught_up(cursor)
                            else:
                                record = self._record_from_sse(
                                    fields,
                                    run_id=run_id,
                                    session_id=session_id,
                                )
                                record_cursor = record["id"]
                                if record_cursor < expected_cursor:
                                    raise _reader_error(
                                        502,
                                        "invalid_observer_response",
                                        "observer reader stream contains a regressed cursor",
                                    )
                                if record_cursor > expected_cursor:
                                    expected_cursor = record_cursor
                                    yield record
                            fields = {}
                        frame_bytes = 0
                        continue
                    if text.startswith(":"):
                        if heartbeat is not None:
                            heartbeat()
                        continue
                    name, separator, value = text.partition(":")
                    if separator != ":" or name not in {"id", "event", "data"} or name in fields:
                        raise _reader_error(
                            502,
                            "invalid_observer_response",
                            "observer reader stream contains an invalid field",
                        )
                    fields[name] = value[1:] if value.startswith(" ") else value
        except urllib.error.HTTPError as exc:
            self._raise_http_error(exc)
        except urllib.error.URLError as exc:
            if is_url_timeout(exc):
                raise _reader_error(
                    504,
                    "observer_timeout",
                    "observer reader request timed out",
                ) from exc
            raise _reader_error(
                502,
                "observer_transport_error",
                "observer reader request failed",
            ) from exc
        except TimeoutError as exc:
            raise _reader_error(
                504,
                "observer_timeout",
                "observer reader request timed out",
            ) from exc

    def _caught_up_cursor_from_sse(self, fields: dict[str, str]) -> int:
        if set(fields) != {"event", "data"} or fields["event"] != "caught-up":
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream contains an invalid caught-up event",
            )
        try:
            payload = decode_json_object(
                fields["data"].encode("utf-8"),
                max_bytes=self._max_response_bytes,
            )
        except LabError as exc:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream contains invalid caught-up data",
            ) from exc
        if set(payload) != {"cursor"}:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream contains invalid caught-up data",
            )
        try:
            return _cursor(payload["cursor"], name="caught_up cursor")
        except ValueError as exc:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream contains invalid caught-up data",
            ) from exc

    def _record_from_sse(
        self,
        fields: dict[str, str],
        *,
        run_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        if set(fields) != {"id", "event", "data"} or fields["event"] != "telemetry":
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream contains an invalid event",
            )
        if not fields["id"].isascii() or not fields["id"].isdecimal():
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream contains an invalid cursor",
            )
        try:
            payload = decode_json_object(
                fields["data"].encode("utf-8"),
                max_bytes=self._max_response_bytes,
            )
        except LabError as exc:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream contains invalid event data",
            ) from exc
        record = self._validate_record(payload, run_id=run_id, session_id=session_id)
        if record["id"] != int(fields["id"]):
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader stream cursor does not match its event",
            )
        return record

    def _request_json(self, path: str) -> dict[str, Any]:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("request path must be an absolute service path")
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            headers=self._headers(accept=_JSON_CONTENT_TYPE),
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=self._timeout_s) as response:
                return self._read_json_response(response)
        except urllib.error.HTTPError as exc:
            self._raise_http_error(exc)
        except urllib.error.URLError as exc:
            if is_url_timeout(exc):
                raise _reader_error(
                    504,
                    "observer_timeout",
                    "observer reader request timed out",
                ) from exc
            raise _reader_error(
                502,
                "observer_transport_error",
                "observer reader request failed",
            ) from exc
        except TimeoutError as exc:
            raise _reader_error(
                504,
                "observer_timeout",
                "observer reader request timed out",
            ) from exc
        raise AssertionError("unreachable")

    def _headers(self, *, accept: str) -> dict[str, str]:
        return {
            "Accept": accept,
            "Authorization": f"Bearer {self._token}",
        }

    def _read_json_response(self, response: Any) -> dict[str, Any]:
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
        if content_type.strip().casefold() != _JSON_CONTENT_TYPE:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader response has an invalid Content-Type",
            )
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError as exc:
                raise _reader_error(
                    502,
                    "invalid_observer_response",
                    "observer reader response has an invalid Content-Length",
                ) from exc
            if declared_length < 0 or declared_length > self._max_response_bytes:
                raise _reader_error(
                    502,
                    "observer_response_too_large",
                    "observer reader response exceeds the configured size limit",
                )
        data = response.read(self._max_response_bytes + 1)
        if len(data) > self._max_response_bytes:
            raise _reader_error(
                502,
                "observer_response_too_large",
                "observer reader response exceeds the configured size limit",
            )
        try:
            return decode_json_object(data, max_bytes=self._max_response_bytes)
        except LabError as exc:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader response is not a valid JSON object",
            ) from exc

    def _raise_http_error(self, response: urllib.error.HTTPError) -> None:
        try:
            body = self._read_json_response(response)
            if set(body) != {"error"} or type(body["error"]) is not dict:
                raise ValueError
            envelope = body["error"]
            if (
                set(envelope) != {"code", "message"}
                or type(envelope["code"]) is not str
                or not envelope["code"]
                or not envelope["code"].isascii()
                or type(envelope["message"]) is not str
                or not envelope["message"]
            ):
                raise ValueError
        except (ObserverReaderError, ValueError) as exc:
            raise _reader_error(
                502,
                "invalid_observer_error",
                "observer reader returned an invalid error envelope",
            ) from exc
        status = response.code if 400 <= response.code <= 599 else 502
        raise _reader_error(status, envelope["code"], envelope["message"])

    @staticmethod
    def _validate_record(
        value: Any,
        *,
        run_id: str,
        session_id: str | None,
    ) -> dict[str, Any]:
        if type(value) is not dict or set(value) != {"id", "event"}:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an invalid event record",
            )
        event_id = value["id"]
        if type(event_id) is not int or event_id <= 0:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an invalid event cursor",
            )
        try:
            event = TelemetryEvent.from_dict(value["event"])
        except (TypeError, ValueError) as exc:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an invalid telemetry event",
            ) from exc
        if event.run_id != run_id or (
            session_id is not None and event.context.session_id != session_id
        ):
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an event outside the requested scope",
            )
        return {"id": event_id, "event": event.to_dict()}


class ObserverArchiveClient(ObserverReaderClient):
    """Read bounded run/session catalogs with a dedicated archive credential."""

    def continuation_eligibility(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot: str,
    ) -> dict[str, Any]:
        """Fetch the finality verdict for one exact archive snapshot."""

        run_id = _scope_identifier(run_id, name="run_id")
        session_id = _scope_identifier(session_id, name="session_id")
        query = urllib.parse.urlencode(
            {
                "run_id": run_id,
                "session_id": session_id,
                "snapshot": _archive_snapshot(snapshot),
            }
        )
        response = self._request_json(f"/v1/read/archive/continuation-eligibility?{query}")
        return _validate_continuation_eligibility(
            response,
            run_id=run_id,
            session_id=session_id,
        )

    def continuation(
        self,
        run_id: str,
        session_id: str,
        *,
        snapshot: str,
    ) -> dict[str, Any]:
        """Fetch one sealed transcript projection for a new continuation."""

        run_id = _scope_identifier(run_id, name="run_id")
        session_id = _scope_identifier(session_id, name="session_id")
        values = {
            "run_id": run_id,
            "session_id": session_id,
            "snapshot": _archive_snapshot(snapshot),
        }
        query = urllib.parse.urlencode(values)
        response = self._request_json(f"/v1/read/archive/continuation?{query}")
        try:
            transcript = validate_continuation_transcript(response)
        except (TypeError, ValueError) as exc:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid continuation transcript",
            ) from exc
        if transcript["source"] != {"run_id": run_id, "session_id": session_id}:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned a continuation outside the requested scope",
            )
        return transcript

    def runs(self, *, cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        query = _archive_query(cursor=cursor, limit=limit)
        response = self._request_json(f"/v1/read/archive/runs?{query}")
        if set(response) != {"runs", "next_cursor"} or type(response["runs"]) is not list:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid run page",
            )
        runs = [self._validate_run_summary(item) for item in response["runs"]]
        if len(runs) > limit:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned too many runs",
            )
        return {
            "runs": runs,
            "next_cursor": _validate_archive_next_cursor(response["next_cursor"]),
        }

    def sessions(
        self,
        run_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        run_id = _scope_identifier(run_id, name="run_id")
        query = _archive_query(cursor=cursor, limit=limit, run_id=run_id)
        response = self._request_json(f"/v1/read/archive/sessions?{query}")
        if set(response) != {"sessions", "next_cursor"} or type(response["sessions"]) is not list:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid session page",
            )
        sessions = [self._validate_session_summary(item) for item in response["sessions"]]
        if len(sessions) > limit:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned too many sessions",
            )
        return {
            "sessions": sessions,
            "next_cursor": _validate_archive_next_cursor(response["next_cursor"]),
        }

    def archive_events(
        self,
        run_id: str,
        *,
        session_id: str,
        snapshot: str | None = None,
        after: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        run_id = _scope_identifier(run_id, name="run_id")
        session_id = _scope_identifier(session_id, name="session_id")
        after = _archive_event_cursor(after)
        if snapshot is None:
            if after != 0:
                raise ValueError("after requires an archive snapshot")
        else:
            snapshot = _archive_snapshot(snapshot)
            if after == 0:
                raise ValueError("archive snapshot requires a positive after cursor")
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        values: dict[str, str | int] = {
            "run_id": run_id,
            "after": after,
            "limit": limit,
        }
        values["session_id"] = session_id
        if snapshot is not None:
            values["snapshot"] = snapshot
        query = urllib.parse.urlencode(values)
        response = self._request_json(f"/v1/read/archive/events?{query}")
        if (
            set(response) != {"events", "next_cursor", "snapshot", "snapshot_cursor"}
            or type(response["events"]) is not list
        ):
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid event page",
            )
        events = [
            self._validate_record(item, run_id=run_id, session_id=session_id)
            for item in response["events"]
        ]
        if len(events) > limit:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned too many events",
            )
        snapshot_cursor = response["snapshot_cursor"]
        if (
            type(snapshot_cursor) is not int
            or not 0 <= snapshot_cursor <= 2**63 - 1
            or any(record["id"] > snapshot_cursor for record in events)
        ):
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid snapshot cursor",
            )
        next_cursor = response["next_cursor"]
        valid_next_cursor = (
            type(next_cursor) is int
            and next_cursor > after
            and bool(events)
            and next_cursor == events[-1]["id"]
        )
        if next_cursor is not None and not valid_next_cursor:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid event cursor",
            )
        try:
            response_snapshot = _archive_snapshot(response["snapshot"])
        except ValueError as exc:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid snapshot token",
            ) from exc
        if snapshot is not None and response_snapshot != snapshot:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive changed the requested snapshot",
            )
        return {
            "events": events,
            "next_cursor": next_cursor,
            "snapshot": response_snapshot,
            "snapshot_cursor": snapshot_cursor,
        }

    @staticmethod
    def _validate_run_summary(value: Any) -> dict[str, Any]:
        fields = {
            "run_id",
            "event_count",
            "first_occurred_at",
            "last_occurred_at",
            "target_manifest",
            "first_event_id",
            "last_event_id",
            "first_sequence",
            "last_sequence",
            "session_count",
            "dropped_event_count",
            "completeness",
        }
        if type(value) is not dict or set(value) != fields:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid run summary",
            )
        _scope_identifier(value["run_id"], name="run_id")
        for name in (
            "event_count",
            "first_event_id",
            "last_event_id",
            "first_sequence",
            "last_sequence",
        ):
            if type(value[name]) is not int or value[name] <= 0:
                raise _reader_error(
                    502,
                    "invalid_observer_response",
                    "observer archive returned an invalid run summary",
                )
        for name in ("session_count", "dropped_event_count"):
            if type(value[name]) is not int or value[name] < 0:
                raise _reader_error(
                    502,
                    "invalid_observer_response",
                    "observer archive returned an invalid run summary",
                )
        if (
            type(value["first_occurred_at"]) is not str
            or type(value["last_occurred_at"]) is not str
            or (value["target_manifest"] is not None and type(value["target_manifest"]) is not dict)
            or value["completeness"] not in {"unknown", "incomplete", "best_effort"}
        ):
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid run summary",
            )
        return dict(value)

    @staticmethod
    def _validate_session_summary(value: Any) -> dict[str, Any]:
        fields = {
            "session_id",
            "event_count",
            "interaction_count",
            "first_sequence",
            "last_sequence",
            "first_occurred_at",
            "last_occurred_at",
            "preview",
        }
        if type(value) is not dict or set(value) != fields:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid session summary",
            )
        _scope_identifier(value["session_id"], name="session_id")
        for name in ("event_count", "first_sequence", "last_sequence"):
            if type(value[name]) is not int or value[name] <= 0:
                raise _reader_error(
                    502,
                    "invalid_observer_response",
                    "observer archive returned an invalid session summary",
                )
        if (
            type(value["interaction_count"]) is not int
            or value["interaction_count"] < 0
            or type(value["first_occurred_at"]) is not str
            or type(value["last_occurred_at"]) is not str
            or type(value["preview"]) is not str
        ):
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer archive returned an invalid session summary",
            )
        return dict(value)


def _validate_continuation_eligibility(
    value: Any,
    *,
    run_id: str,
    session_id: str,
) -> dict[str, Any]:
    fields = {
        "source",
        "snapshot_cursor",
        "snapshot_current",
        "lifecycle",
        "eligible",
        "reason_code",
    }
    if type(value) is not dict or set(value) != fields:
        raise _invalid_continuation_eligibility()
    source = value["source"]
    if (
        type(source) is not dict
        or set(source) != {"run_id", "session_id"}
        or source != {"run_id": run_id, "session_id": session_id}
    ):
        raise _invalid_continuation_eligibility()
    snapshot_cursor = value["snapshot_cursor"]
    snapshot_current = value["snapshot_current"]
    eligible = value["eligible"]
    if (
        type(snapshot_cursor) is not int
        or not 0 <= snapshot_cursor <= 2**63 - 1
        or type(snapshot_current) is not bool
        or type(eligible) is not bool
    ):
        raise _invalid_continuation_eligibility()

    lifecycle = value["lifecycle"]
    if type(lifecycle) is not dict or set(lifecycle) != {"state", "kind", "cursor"}:
        raise _invalid_continuation_eligibility()
    state = lifecycle["state"]
    kind = lifecycle["kind"]
    cursor = lifecycle["cursor"]
    if state not in {"active", "poisoned", "terminal", "invalid"}:
        raise _invalid_continuation_eligibility()
    if state == "terminal":
        if (
            kind not in {"session.deleted", "session.expired"}
            or type(cursor) is not int
            or not 1 <= cursor <= snapshot_cursor
        ):
            raise _invalid_continuation_eligibility()
    elif state == "poisoned":
        if kind is not None or type(cursor) is not int or not 1 <= cursor <= snapshot_cursor:
            raise _invalid_continuation_eligibility()
    elif kind is not None or cursor is not None:
        raise _invalid_continuation_eligibility()

    reason_code = value["reason_code"]
    if state == "active":
        expected_reason = "session_not_terminal" if snapshot_current else "snapshot_stale"
    elif state == "poisoned":
        expected_reason = "session_poisoned"
    elif state == "invalid":
        expected_reason = "session_lifecycle_invalid"
    elif not snapshot_current:
        expected_reason = "snapshot_stale"
    elif eligible:
        expected_reason = None
    else:
        expected_reason = "continuation_source_ineligible"
    if reason_code != expected_reason or eligible != (
        state == "terminal" and snapshot_current and reason_code is None
    ):
        raise _invalid_continuation_eligibility()
    return {
        "source": dict(source),
        "snapshot_cursor": snapshot_cursor,
        "snapshot_current": snapshot_current,
        "lifecycle": dict(lifecycle),
        "eligible": eligible,
        "reason_code": reason_code,
    }


def _invalid_continuation_eligibility() -> ObserverReaderError:
    return _reader_error(
        502,
        "invalid_observer_response",
        "observer archive returned an invalid continuation eligibility verdict",
    )


def _archive_query(
    *,
    cursor: str | None,
    limit: int,
    run_id: str | None = None,
) -> str:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    values: dict[str, str | int] = {"limit": limit}
    if cursor is not None:
        if type(cursor) is not str or not cursor or len(cursor) > 1_024 or not cursor.isascii():
            raise ValueError("cursor must be an opaque archive cursor")
        values["cursor"] = cursor
    if run_id is not None:
        values["run_id"] = run_id
    return urllib.parse.urlencode(values)


def _validate_archive_next_cursor(value: Any) -> str | None:
    if value is None:
        return None
    if type(value) is not str or not value or len(value) > 1_024 or not value.isascii():
        raise _reader_error(
            502,
            "invalid_observer_response",
            "observer archive returned an invalid catalog cursor",
        )
    return value


__all__ = [
    "ObserverArchiveClient",
    "ObserverReaderClient",
    "ObserverReaderError",
]
