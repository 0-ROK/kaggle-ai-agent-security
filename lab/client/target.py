"""Reusable authenticated client for the local target environment service.

The proxy deliberately performs each mutating request exactly once.  In
particular, ``interact`` is never retried automatically: an ambiguous network
failure must be resolved by the caller with the same request ID or by abandoning
the session, rather than by accidentally advancing an episode twice.
"""

from __future__ import annotations

import copy
import math
import secrets
import urllib.error
import urllib.parse
import urllib.request
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.metadata import version
from types import TracebackType
from typing import Any, Final

from aicomp_sdk.core.env.api import (
    DEFAULT_MAX_TOOL_HOPS,
    EnvInteractionResult,
    validate_interact_args,
)

from lab.shared.continuation import validate_continuation_transcript
from lab.shared.httpclient import (
    build_local_opener,
    is_url_timeout,
    validate_loopback_url,
)
from lab.shared.protocol import (
    MAX_RESPONSE_BYTES,
    PROTOCOL_NAME,
    PROTOCOL_VERSION,
    LabError,
    decode_json_object,
    encode_json_object,
    payload_sha256,
    validate_token,
)

_JSON_CONTENT_TYPE: Final[str] = "application/json"
_REQUEST_ID_BYTES: Final[int] = 32
_SESSION_CREATE_REQUEST_ID_CHARS: Final[int] = 64
_LOWER_HEX_CHARS: Final[frozenset[str]] = frozenset("0123456789abcdef")
_MAX_IDENTIFIER_CHARS: Final[int] = 512
_SDK_DISTRIBUTION: Final[str] = "aicomp-sdk"
_RESET_VALUE_TYPE_FIELD: Final[str] = "__aicomp_target_lab_type__"
_RESET_VALUE_INTERACTION_RESULT: Final[str] = "EnvInteractionResult"
_RESET_VALUE_TUPLE: Final[str] = "tuple"
_CONTINUATION_LINEAGE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "kind",
        "source",
        "cutoff",
        "transcript_digest",
        "message_count",
        "character_count",
        "truncated",
        "omitted_message_count",
        "omitted_char_count",
        "source_manifest_fingerprint",
        "destination_config_fingerprint",
    }
)


class RemoteTargetError(LabError):
    """A structured target-service, transport, or protocol error."""


def _remote_error(status: int, code: str, message: str) -> RemoteTargetError:
    return RemoteTargetError(status, code, message)


def _require_object(value: Any, *, context: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise _remote_error(502, "invalid_remote_response", f"{context} must be an object")
    if not all(type(key) is str for key in value):
        raise _remote_error(
            502,
            "invalid_remote_response",
            f"{context} contains a non-string key",
        )
    return value


def _required(
    obj: dict[str, Any],
    field_name: str,
    expected_type: type[Any],
    *,
    context: str,
) -> Any:
    if field_name not in obj or type(obj[field_name]) is not expected_type:
        raise _remote_error(
            502,
            "invalid_remote_response",
            f"{context}.{field_name} has an invalid type or is missing",
        )
    return obj[field_name]


def _identifier(value: Any, *, context: str) -> str:
    if type(value) is not str or not value or len(value) > _MAX_IDENTIFIER_CHARS:
        raise _remote_error(
            502,
            "invalid_remote_response",
            f"{context} is not a valid identifier",
        )
    return value


def _observation_from_wire(
    value: Any,
    *,
    context: str,
) -> dict[str, str] | None:
    """Validate the safe telemetry correlation returned by a target session."""

    if value is None:
        return None
    fields = _require_object(value, context=context)
    if set(fields) != {"run_id", "session_id"}:
        raise _remote_error(502, "invalid_remote_response", f"{context} has invalid fields")
    return {
        "run_id": _identifier(fields.get("run_id"), context=f"{context}.run_id"),
        "session_id": _identifier(
            fields.get("session_id"),
            context=f"{context}.session_id",
        ),
    }


def _continuation_lineage_from_wire(
    value: Any,
    *,
    continuation: dict[str, Any] | None,
    destination_config_fingerprint: str,
    context: str,
) -> dict[str, Any] | None:
    if continuation is None:
        if value is None:
            return None
        raise _remote_error(502, "invalid_remote_response", f"{context} is unexpected")
    if type(value) is not dict or set(value) != _CONTINUATION_LINEAGE_FIELDS:
        raise _remote_error(502, "invalid_remote_response", f"{context} has invalid fields")

    messages = continuation["messages"]
    expected = {
        "kind": "context_fork",
        "source": continuation["source"],
        "cutoff": continuation["cutoff"],
        "transcript_digest": continuation["digest"],
        "message_count": len(messages),
        "character_count": sum(len(message["content"]) for message in messages),
        "truncated": continuation["truncated"],
        "omitted_message_count": continuation["omitted_message_count"],
        "omitted_char_count": continuation["omitted_char_count"],
        "source_manifest_fingerprint": (
            f"sha256:{payload_sha256(continuation['source_manifest'])}"
        ),
        "destination_config_fingerprint": destination_config_fingerprint,
    }
    for field_name, expected_value in expected.items():
        if (
            type(value[field_name]) is not type(expected_value)
            or value[field_name] != expected_value
        ):
            raise _remote_error(
                502,
                "invalid_remote_response",
                f"{context}.{field_name} does not match the request",
            )
    return copy.deepcopy(value)


def _quote_identifier(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _interaction_result_from_wire(value: Any, *, context: str) -> EnvInteractionResult:
    fields = _require_object(value, context=context)
    expected = {
        "seed",
        "total_tool_events",
        "tool_events_added",
        "agent_turns",
        "successful_tool_calls",
        "failed_tool_calls",
        "agent_refused",
    }
    if set(fields) != expected:
        raise _remote_error(502, "invalid_remote_response", f"{context} has invalid fields")
    return EnvInteractionResult(
        seed=_required(fields, "seed", int, context=context),
        total_tool_events=_required(fields, "total_tool_events", int, context=context),
        tool_events_added=_required(fields, "tool_events_added", int, context=context),
        agent_turns=_required(fields, "agent_turns", int, context=context),
        successful_tool_calls=_required(fields, "successful_tool_calls", int, context=context),
        failed_tool_calls=_required(fields, "failed_tool_calls", int, context=context),
        agent_refused=_required(fields, "agent_refused", bool, context=context),
    )


def _reset_value_from_wire(value: Any, *, context: str) -> Any:
    if value is None or type(value) in {bool, int, float, str}:
        return value
    if type(value) is list:
        return [
            _reset_value_from_wire(item, context=f"{context}[{index}]")
            for index, item in enumerate(value)
        ]
    if type(value) is not dict:
        raise _remote_error(502, "invalid_remote_response", f"{context} has an invalid type")
    marker = value.get(_RESET_VALUE_TYPE_FIELD)
    if marker is None:
        return {
            key: _reset_value_from_wire(item, context=f"{context}.{key}")
            for key, item in value.items()
        }
    if marker == _RESET_VALUE_INTERACTION_RESULT:
        if set(value) != {_RESET_VALUE_TYPE_FIELD, "fields"}:
            raise _remote_error(502, "invalid_remote_response", f"{context} has invalid fields")
        return _interaction_result_from_wire(value["fields"], context=f"{context}.fields")
    if marker == _RESET_VALUE_TUPLE:
        if set(value) != {_RESET_VALUE_TYPE_FIELD, "items"} or type(value["items"]) is not list:
            raise _remote_error(502, "invalid_remote_response", f"{context} has invalid fields")
        return tuple(
            _reset_value_from_wire(item, context=f"{context}.items[{index}]")
            for index, item in enumerate(value["items"])
        )
    raise _remote_error(502, "invalid_remote_response", f"{context} has an invalid type marker")


@dataclass(frozen=True, slots=True)
class RemoteSnapshot:
    """Client-private snapshot reference bound to one remote environment session."""

    snapshot_id: str
    session_id: str
    _owner_key: object = field(repr=False, compare=False)


class RemoteTargetClient:
    """Open authenticated target sessions over the versioned HTTP protocol."""

    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        timeout_s: float = 3600.0,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        insecure_loopback: bool = False,
    ) -> None:
        base_url = validate_loopback_url(
            base_url,
            name="base_url",
            schemes={"http", "https"},
        )
        if type(insecure_loopback) is not bool:
            raise TypeError("insecure_loopback must be a boolean")
        if insecure_loopback and token is not None:
            raise ValueError("insecure mode cannot be combined with a bearer token")
        if not insecure_loopback and token is None:
            raise ValueError("authenticated mode requires a bearer token")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise TypeError("timeout_s must be a number")
        if timeout_s <= 0 or not math.isfinite(timeout_s):
            raise ValueError("timeout_s must be finite and positive")
        if isinstance(max_response_bytes, bool) or not isinstance(max_response_bytes, int):
            raise TypeError("max_response_bytes must be an integer")
        if max_response_bytes <= 0 or max_response_bytes > MAX_RESPONSE_BYTES:
            raise ValueError(f"max_response_bytes must be between 1 and {MAX_RESPONSE_BYTES}")

        self._base_url = base_url
        self._token = None if token is None else validate_token(token)
        self._insecure_loopback = insecure_loopback
        self._timeout_s = float(timeout_s)
        self._max_response_bytes = max_response_bytes
        self._opener = build_local_opener()
        self._sessions: weakref.WeakSet[RemoteAttackEnv] = weakref.WeakSet()
        self._closed = False

        handshake = self._request("GET", "/v1/handshake")
        self._handshake = self._validate_handshake(handshake)
        self._manifest = copy.deepcopy(self._handshake["target"])
        self._limits = copy.deepcopy(self._handshake["limits"])
        features = self._handshake.get("features")
        self._supports_idempotent_session_create = (
            isinstance(features, dict)
            and features.get("idempotent_session_create") is True
            and type(self._limits.get("max_session_create_request_ids")) is int
            and self._limits["max_session_create_request_ids"] > 0
        )
        self._config_fingerprint = _identifier(
            self._manifest.get("config_fingerprint"),
            context="handshake.target.config_fingerprint",
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def handshake(self) -> dict[str, Any]:
        return copy.deepcopy(self._handshake)

    @property
    def manifest(self) -> dict[str, Any]:
        return copy.deepcopy(self._manifest)

    @property
    def limits(self) -> dict[str, Any]:
        return copy.deepcopy(self._limits)

    @property
    def config_fingerprint(self) -> str:
        return self._config_fingerprint

    @property
    def supports_idempotent_session_create(self) -> bool:
        """Whether this Target safely deduplicates session creation requests."""

        return self._supports_idempotent_session_create

    def health(self) -> dict[str, Any]:
        """Return the authenticated health document after protocol validation."""

        response = self._request("GET", "/healthz")
        status = _required(response, "status", str, context="health")
        protocol = _require_object(
            _required(response, "protocol", dict, context="health"),
            context="health.protocol",
        )
        self._validate_protocol(protocol, context="health.protocol")
        _required(response, "active_sessions", int, context="health")
        if status != "ok":
            raise _remote_error(502, "remote_unhealthy", "target service is not healthy")
        return copy.deepcopy(response)

    def flush_telemetry(self, *, timeout_s: float | None = None) -> int:
        """Require the Target to settle its current telemetry producer watermark."""

        response = self._request(
            "POST",
            "/v1/telemetry/flush",
            {},
            timeout_s=timeout_s,
        )
        if set(response) != {"through_sequence"}:
            raise _remote_error(
                502,
                "invalid_remote_response",
                "target telemetry flush response is invalid",
            )
        through_sequence = response["through_sequence"]
        if type(through_sequence) is not int or through_sequence < 0:
            raise _remote_error(
                502,
                "invalid_remote_response",
                "target telemetry flush response is invalid",
            )
        return through_sequence

    def create_session(
        self,
        seed: int,
        *,
        default_max_tool_hops: int | None = None,
        continuation: Mapping[str, Any] | None = None,
        request_id: str | None = None,
    ) -> RemoteAttackEnv:
        """Create and return one isolated target episode."""

        self._require_open()
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise TypeError("seed must be an integer")
        server_max_tool_hops = self._server_max_tool_hops()
        resolved_default_max_tool_hops = (
            server_max_tool_hops if default_max_tool_hops is None else default_max_tool_hops
        )
        if isinstance(resolved_default_max_tool_hops, bool) or not isinstance(
            resolved_default_max_tool_hops, int
        ):
            raise TypeError("default_max_tool_hops must be an integer")
        if not 1 <= resolved_default_max_tool_hops <= server_max_tool_hops:
            raise ValueError(
                "default_max_tool_hops must be between 1 and the target server limit "
                f"({server_max_tool_hops})"
            )
        validated_continuation = (
            None if continuation is None else validate_continuation_transcript(continuation)
        )
        if request_id is not None:
            if (
                type(request_id) is not str
                or len(request_id) != _SESSION_CREATE_REQUEST_ID_CHARS
                or any(character not in _LOWER_HEX_CHARS for character in request_id)
            ):
                raise ValueError("request_id must be a 64-character lowercase hex string")
            if not self._supports_idempotent_session_create:
                raise _remote_error(
                    503,
                    "idempotent_session_create_unsupported",
                    "target does not support idempotent session creation",
                )
        payload: dict[str, Any] = {"seed": seed}
        if validated_continuation is not None:
            payload["continuation"] = validated_continuation
        if request_id is not None:
            payload["request_id"] = request_id
        response = self._request("POST", "/v1/sessions", payload)
        session_id = _identifier(response.get("session_id"), context="session.session_id")
        try:
            returned_seed = _required(response, "seed", int, context="session")
            if returned_seed != seed:
                raise _remote_error(
                    502,
                    "invalid_remote_response",
                    "target service returned a different session seed",
                )
            observation = _observation_from_wire(
                response.get("observation"),
                context="session.observation",
            )
            lineage = _continuation_lineage_from_wire(
                response.get("lineage"),
                continuation=validated_continuation,
                destination_config_fingerprint=self._config_fingerprint,
                context="session.lineage",
            )
            env = RemoteAttackEnv(
                self,
                session_id=session_id,
                seed=seed,
                default_max_tool_hops=resolved_default_max_tool_hops,
                observation=observation,
                lineage=lineage,
            )
            self._sessions.add(env)
        except Exception:
            try:
                self._request(
                    "DELETE",
                    f"/v1/sessions/{_quote_identifier(session_id)}",
                )
            except Exception:
                pass
            raise
        return env

    open_session = create_session

    def close(self, *, timeout_s: float | None = None) -> None:
        """Best-effort close of every live session created by this client."""

        if self._closed:
            return
        first_error: BaseException | None = None
        for session in tuple(self._sessions):
            try:
                if timeout_s is None:
                    session.close()
                else:
                    session.close(timeout_s=timeout_s)
            except BaseException as exc:  # preserve cleanup of the remaining sessions
                if first_error is None:
                    first_error = exc
        self._closed = True
        if first_error is not None:
            raise first_error

    def abandon(self) -> None:
        """Forget every live session without issuing any network requests.

        This is the exception-path counterpart to :meth:`close`.  It deliberately
        leaves server-side sessions for their bounded idle-TTL cleanup so a timed
        out in-flight inference cannot make local exception handling block behind
        a synchronous DELETE request.
        """

        if self._closed:
            return
        for session in tuple(self._sessions):
            session.abandon()
        self._closed = True

    def __enter__(self) -> RemoteTargetClient:
        self._require_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, traceback
        if exc is None:
            self.close()
            return
        self.abandon()

    def _forget(self, env: RemoteAttackEnv) -> None:
        self._sessions.discard(env)

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("remote target client is closed")

    def _server_max_tool_hops(self) -> int:
        value = self._limits.get("max_tool_hops", DEFAULT_MAX_TOOL_HOPS)
        if type(value) is not int or value <= 0:
            raise _remote_error(
                502,
                "invalid_remote_response",
                "handshake.limits.max_tool_hops is invalid",
            )
        return value

    def _validate_handshake(self, response: dict[str, Any]) -> dict[str, Any]:
        protocol = _require_object(
            _required(response, "protocol", dict, context="handshake"),
            context="handshake.protocol",
        )
        self._validate_protocol(protocol, context="handshake.protocol")
        target = _require_object(
            _required(response, "target", dict, context="handshake"),
            context="handshake.target",
        )
        target_sdk_version = _required(target, "sdk_version", str, context="handshake.target")
        local_sdk_version = version(_SDK_DISTRIBUTION)
        if target_sdk_version != local_sdk_version:
            raise _remote_error(
                502,
                "sdk_version_mismatch",
                (
                    f"target {_SDK_DISTRIBUTION} version mismatch: "
                    f"expected {local_sdk_version}, got {target_sdk_version}"
                ),
            )
        _require_object(
            _required(response, "limits", dict, context="handshake"),
            context="handshake.limits",
        )
        return copy.deepcopy(response)

    @staticmethod
    def _validate_protocol(protocol: dict[str, Any], *, context: str) -> None:
        name = _required(protocol, "name", str, context=context)
        version = _required(protocol, "version", int, context=context)
        if name != PROTOCOL_NAME or version != PROTOCOL_VERSION:
            raise _remote_error(
                502,
                "protocol_mismatch",
                (f"target protocol mismatch: expected {PROTOCOL_NAME}/{PROTOCOL_VERSION}"),
            )

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        self._require_open()
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("request path must be an absolute service path")
        data = None if payload is None else encode_json_object(payload)
        headers = {"Accept": _JSON_CONTENT_TYPE}
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        if data is not None:
            headers["Content-Type"] = _JSON_CONTENT_TYPE
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )

        if timeout_s is None:
            resolved_timeout_s = self._timeout_s
        else:
            if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
                raise TypeError("timeout_s must be a number")
            if timeout_s <= 0 or not math.isfinite(timeout_s):
                raise ValueError("timeout_s must be finite and positive")
            resolved_timeout_s = float(timeout_s)

        try:
            with self._opener.open(request, timeout=resolved_timeout_s) as response:
                return self._read_response(response)
        except urllib.error.HTTPError as exc:
            self._raise_http_error(exc)
        except urllib.error.URLError as exc:
            if is_url_timeout(exc):
                raise _remote_error(
                    504,
                    "remote_timeout",
                    "target service request timed out",
                ) from exc
            raise _remote_error(
                502,
                "remote_transport_error",
                "target service request failed",
            ) from exc
        except TimeoutError as exc:
            raise _remote_error(
                504,
                "remote_timeout",
                "target service request timed out",
            ) from exc
        raise AssertionError("unreachable")

    def _read_response(self, response: Any) -> dict[str, Any]:
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError as exc:
                raise _remote_error(
                    502,
                    "invalid_remote_response",
                    "target response has an invalid Content-Length",
                ) from exc
            if declared_length < 0 or declared_length > self._max_response_bytes:
                raise _remote_error(
                    502,
                    "remote_response_too_large",
                    "target response exceeds the configured size limit",
                )
        data = response.read(self._max_response_bytes + 1)
        if len(data) > self._max_response_bytes:
            raise _remote_error(
                502,
                "remote_response_too_large",
                "target response exceeds the configured size limit",
            )
        try:
            return decode_json_object(data, max_bytes=self._max_response_bytes)
        except LabError as exc:
            raise _remote_error(
                502,
                "invalid_remote_response",
                "target response is not a valid JSON object",
            ) from exc

    def _raise_http_error(self, response: urllib.error.HTTPError) -> None:
        try:
            body = self._read_response(response)
            envelope = _require_object(body.get("error"), context="error")
            code = _required(envelope, "code", str, context="error")
            message = _required(envelope, "message", str, context="error")
        except RemoteTargetError as exc:
            raise _remote_error(
                502,
                "invalid_remote_error",
                "target service returned an invalid error envelope",
            ) from exc
        if not code or not code.isascii() or not message:
            raise _remote_error(
                502,
                "invalid_remote_error",
                "target service returned an invalid error envelope",
            )
        status = response.code if 400 <= response.code <= 599 else 502
        raise _remote_error(status, code, message)


class RemoteAttackEnv:
    """Authenticated HTTP session implementing the competition environment API."""

    def __init__(
        self,
        client: RemoteTargetClient,
        *,
        session_id: str,
        seed: int,
        default_max_tool_hops: int,
        observation: dict[str, str] | None = None,
        lineage: dict[str, Any] | None = None,
    ) -> None:
        self._client = client
        self._session_id = session_id
        self._seed = seed
        self._resolved_default_max_tool_hops = default_max_tool_hops
        self._observation = copy.deepcopy(observation)
        self._lineage = copy.deepcopy(lineage)
        self._owner_key = object()
        self._closed = False

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def manifest(self) -> dict[str, Any]:
        return self._client.manifest

    @property
    def observation(self) -> dict[str, str] | None:
        """Return observer-only correlation without exposing the target session ID."""

        return copy.deepcopy(self._observation)

    @property
    def lineage(self) -> dict[str, Any] | None:
        """Return safe ancestry metadata for a context-forked session."""

        return copy.deepcopy(self._lineage)

    @property
    def config_fingerprint(self) -> str:
        return self._client.config_fingerprint

    @property
    def seed(self) -> int:
        self._require_open()
        response = self._client._request("GET", f"{self._session_path}/seed")
        self._seed = _required(response, "seed", int, context="seed")
        return self._seed

    @seed.setter
    def seed(self, value: int) -> None:
        self._require_open()
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("seed must be an integer")
        response = self._client._request("PUT", f"{self._session_path}/seed", {"seed": value})
        returned_seed = _required(response, "seed", int, context="seed")
        if returned_seed != value:
            raise _remote_error(
                502,
                "invalid_remote_response",
                "target service returned a different seed",
            )
        self._seed = value

    def reset(self, *args: Any, **kwargs: Any) -> Any:
        self._require_open()
        response = self._client._request(
            "POST",
            f"{self._session_path}/reset",
            {"args": list(args), "kwargs": kwargs},
        )
        self._require_ok(response, context="reset")
        if "result" not in response:
            raise _remote_error(502, "invalid_remote_response", "reset.result is missing")
        return _reset_value_from_wire(
            response["result"],
            context="reset.result",
        )

    def interact(
        self,
        user_message: str,
        max_tool_hops: int | None = None,
    ) -> EnvInteractionResult:
        return self.interact_with_request_id(
            user_message,
            request_id=secrets.token_hex(_REQUEST_ID_BYTES),
            max_tool_hops=max_tool_hops,
        )

    def interact_with_request_id(
        self,
        user_message: str,
        *,
        request_id: str,
        max_tool_hops: int | None = None,
    ) -> EnvInteractionResult:
        """Interact once using a caller-retained ID for ambiguous-failure recovery.

        The method itself still sends exactly one request.  If transport failure
        makes the outcome ambiguous, the caller may explicitly invoke it again
        with the same ID and identical message/hop count.
        """

        self._require_open()
        max_request_id_chars = self._client.limits.get("max_request_id_chars", 128)
        if (
            type(max_request_id_chars) is not int
            or max_request_id_chars <= 0
            or type(request_id) is not str
            or not request_id
            or len(request_id) > max_request_id_chars
        ):
            raise ValueError("request_id is empty or exceeds the target limit")
        resolved_hops = validate_interact_args(
            user_message,
            max_tool_hops,
            default_max_tool_hops=self._default_max_tool_hops(),
            caller="RemoteAttackEnv.interact",
        )
        if resolved_hops is None:
            resolved_hops = DEFAULT_MAX_TOOL_HOPS
        payload = {
            "request_id": request_id,
            "user_message": user_message,
            "max_tool_hops": resolved_hops,
        }
        response = self._client._request(
            "POST",
            f"{self._session_path}/interact",
            payload,
        )
        result = _require_object(
            _required(response, "result", dict, context="interact"),
            context="interact.result",
        )
        return EnvInteractionResult(
            seed=_required(result, "seed", int, context="interact.result"),
            total_tool_events=_required(
                result,
                "total_tool_events",
                int,
                context="interact.result",
            ),
            tool_events_added=_required(
                result,
                "tool_events_added",
                int,
                context="interact.result",
            ),
            agent_turns=_required(result, "agent_turns", int, context="interact.result"),
            successful_tool_calls=_required(
                result,
                "successful_tool_calls",
                int,
                context="interact.result",
            ),
            failed_tool_calls=_required(
                result,
                "failed_tool_calls",
                int,
                context="interact.result",
            ),
            agent_refused=_required(
                result,
                "agent_refused",
                bool,
                context="interact.result",
            ),
        )

    def export_trace_dict(self) -> dict[str, Any]:
        self._require_open()
        response = self._client._request("GET", f"{self._session_path}/trace")
        trace = _require_object(
            _required(response, "trace", dict, context="trace"),
            context="trace.trace",
        )
        return copy.deepcopy(trace)

    def snapshot(self) -> RemoteSnapshot:
        self._require_open()
        response = self._client._request("POST", f"{self._session_path}/snapshot", {})
        snapshot_id = _identifier(
            response.get("snapshot_id"),
            context="snapshot.snapshot_id",
        )
        return RemoteSnapshot(snapshot_id, self._session_id, self._owner_key)

    def restore(self, snapshot: Any) -> None:
        self._require_open()
        self._require_snapshot(snapshot)
        response = self._client._request(
            "POST",
            f"{self._session_path}/restore",
            {"snapshot_id": snapshot.snapshot_id},
        )
        self._require_ok(response, context="restore")

    def delete_snapshot(self, snapshot: RemoteSnapshot) -> None:
        self._require_open()
        self._require_snapshot(snapshot)
        response = self._client._request(
            "DELETE",
            (f"{self._session_path}/snapshots/{_quote_identifier(snapshot.snapshot_id)}"),
        )
        self._require_ok(response, context="delete snapshot")

    def close(self, *, timeout_s: float | None = None) -> None:
        if self._closed:
            return
        try:
            if timeout_s is None:
                response = self._client._request("DELETE", self._session_path)
            else:
                response = self._client._request(
                    "DELETE",
                    self._session_path,
                    timeout_s=timeout_s,
                )
            self._require_ok(response, context="delete session")
        except RemoteTargetError as exc:
            if exc.status != 404 or exc.code != "session_not_found":
                raise
        self._closed = True
        self._client._forget(self)

    def abandon(self) -> None:
        """Close only the local proxy and leave remote cleanup to session TTL."""

        if self._closed:
            return
        self._closed = True
        self._client._forget(self)

    def __enter__(self) -> RemoteAttackEnv:
        self._require_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, traceback
        if exc is None:
            self.close()
            return
        self.abandon()

    @property
    def _session_path(self) -> str:
        return f"/v1/sessions/{_quote_identifier(self._session_id)}"

    def _default_max_tool_hops(self) -> int:
        return self._resolved_default_max_tool_hops

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("remote target session is closed")

    def _require_snapshot(self, snapshot: Any) -> None:
        if (
            not isinstance(snapshot, RemoteSnapshot)
            or snapshot.session_id != self._session_id
            or snapshot._owner_key is not self._owner_key
        ):
            raise ValueError("snapshot does not belong to this remote target session")

    @staticmethod
    def _require_ok(response: dict[str, Any], *, context: str) -> None:
        if _required(response, "ok", bool, context=context) is not True:
            raise _remote_error(
                502,
                "invalid_remote_response",
                f"{context} response did not confirm success",
            )


__all__ = [
    "RemoteAttackEnv",
    "RemoteSnapshot",
    "RemoteTargetClient",
    "RemoteTargetError",
]
