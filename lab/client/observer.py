"""Strict read-only client for one Observer run/session telemetry scope."""

from __future__ import annotations

import math
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any, Final

from lab.shared.protocol import (
    MAX_RESPONSE_BYTES,
    LabError,
    decode_json_object,
    is_loopback_host,
    validate_token,
)
from lab.telemetry import TelemetryEvent

_JSON_CONTENT_TYPE: Final[str] = "application/json"
_SSE_CONTENT_TYPE: Final[str] = "text/event-stream"
_MAX_IDENTIFIER_CHARS: Final[int] = 128


class ObserverReaderError(LabError):
    """A safe Observer reader transport or response error."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Reject redirects before urllib can forward the reader credential."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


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
        if type(base_url) is not str or not base_url or base_url != base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("base_url must use http or https")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("base_url must not contain credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("base_url must not contain a query or fragment")
        if parsed.hostname is None or not is_loopback_host(parsed.hostname):
            raise ValueError("base_url must use an explicit loopback host")
        if parsed.path not in {"", "/"}:
            raise ValueError("base_url must not contain a path")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise TypeError("timeout_s must be a number")
        if timeout_s <= 0 or not math.isfinite(timeout_s):
            raise ValueError("timeout_s must be finite and positive")
        if type(max_response_bytes) is not int:
            raise TypeError("max_response_bytes must be an integer")
        if not 1 <= max_response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError(f"max_response_bytes must be between 1 and {MAX_RESPONSE_BYTES}")

        self._base_url = base_url.rstrip("/")
        self._token = validate_token(token)
        self._timeout_s = float(timeout_s)
        self._max_response_bytes = max_response_bytes
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
        )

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

    def events(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int = 0,
        limit: int = 1_000,
    ) -> dict[str, Any]:
        """Fetch one bounded page while preserving the Observer's global cursor."""

        run_id = _scope_identifier(run_id, name="run_id")
        session_id = _scope_identifier(session_id, name="session_id")
        after = _cursor(after)
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        query = urllib.parse.urlencode(
            {
                "run_id": run_id,
                "session_id": session_id,
                "after": after,
                "limit": limit,
            }
        )
        response = self._request_json(f"/v1/read/events?{query}")
        if set(response) != {"events", "next_cursor"} or type(response["events"]) is not list:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an invalid events page",
            )
        events = [
            self._validate_record(item, run_id=run_id, session_id=session_id)
            for item in response["events"]
        ]
        if len(events) > limit:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned too many events",
            )
        expected_next = events[-1]["id"] if len(events) == limit else None
        if response["next_cursor"] != expected_next:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an invalid next cursor",
            )
        return {"events": events, "next_cursor": expected_next}

    def stream(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int = 0,
        last_event_id: int | None = None,
        heartbeat: Callable[[], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Iterate raw SSE records, using either cursor form for reconnects."""

        run_id = _scope_identifier(run_id, name="run_id")
        session_id = _scope_identifier(session_id, name="session_id")
        after = _cursor(after)
        if last_event_id is not None:
            last_event_id = _cursor(last_event_id, name="last_event_id")
        if heartbeat is not None and not callable(heartbeat):
            raise TypeError("heartbeat must be callable")
        return self._stream(
            run_id,
            session_id,
            after=after,
            last_event_id=last_event_id,
            heartbeat=heartbeat,
        )

    def _stream(
        self,
        run_id: str,
        session_id: str,
        *,
        after: int,
        last_event_id: int | None,
        heartbeat: Callable[[], None] | None,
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
                            yield self._record_from_sse(
                                fields,
                                run_id=run_id,
                                session_id=session_id,
                            )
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
        session_id: str,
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
        if event.run_id != run_id or event.context.session_id != session_id:
            raise _reader_error(
                502,
                "invalid_observer_response",
                "observer reader returned an event outside the requested scope",
            )
        return {"id": event_id, "event": event.to_dict()}


__all__ = ["ObserverReaderClient", "ObserverReaderError"]
