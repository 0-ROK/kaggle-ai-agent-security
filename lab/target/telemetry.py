"""Strict target-side configuration and loopback transport for the observer."""

from __future__ import annotations

import json
import os
import stat
import tomllib
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from lab.shared.httpclient import build_local_opener
from lab.shared.protocol import MAX_RESPONSE_BYTES, is_loopback_host, resolve_token
from lab.telemetry import AsyncTelemetryEmitter, TelemetryEvent

_CONFIG_FIELDS: Final[frozenset[str]] = frozenset(
    {"endpoint", "ingest_token_file", "queue_capacity"}
)
_DEFAULT_TIMEOUT_S: Final[float] = 2.0


class TargetTelemetryError(ValueError):
    """Raised for collector configuration and transport failures without leaking secrets."""


@dataclass(frozen=True, slots=True)
class TargetTelemetryConfig:
    endpoint: str
    ingest_token_file: Path
    queue_capacity: int


def load_telemetry_config(path: str | Path) -> TargetTelemetryConfig:
    """Load one owner-only TOML config for a loopback observer collector."""

    config_path = Path(path)
    raw = _read_private_toml(config_path)
    if set(raw) != _CONFIG_FIELDS:
        raise TargetTelemetryError(
            "telemetry config must contain exactly endpoint, token file, and queue capacity"
        )
    endpoint = raw.get("endpoint")
    token_file = raw.get("ingest_token_file")
    queue_capacity = raw.get("queue_capacity")
    if type(endpoint) is not str or not _is_loopback_http_endpoint(endpoint):
        raise TargetTelemetryError("telemetry endpoint must be an http loopback URL")
    if type(token_file) is not str or not token_file.strip():
        raise TargetTelemetryError("telemetry ingest_token_file must be a non-empty path")
    if type(queue_capacity) is not int or not 1 <= queue_capacity <= 100_000:
        raise TargetTelemetryError("telemetry queue_capacity must be between 1 and 100000")
    return TargetTelemetryConfig(
        endpoint=endpoint.rstrip("/"),
        ingest_token_file=Path(token_file),
        queue_capacity=queue_capacity,
    )


def build_telemetry_emitter(path: str | Path) -> AsyncTelemetryEmitter:
    """Build a fail-open asynchronous producer; caller verifies readiness before bind."""

    config = load_telemetry_config(path)
    return AsyncTelemetryEmitter(
        HttpObserverTransport(config),
        queue_capacity=config.queue_capacity,
    )


class HttpObserverTransport:
    """Authenticated, no-proxy loopback client used solely by the producer worker."""

    def __init__(self, config: TargetTelemetryConfig) -> None:
        if not isinstance(config, TargetTelemetryConfig):
            raise TypeError("config must be a TargetTelemetryConfig")
        self._endpoint = config.endpoint
        self._token = resolve_token(config.ingest_token_file)
        self._opener = build_local_opener()

    def verify_ready(self) -> None:
        response = self._request("GET", "/v1/ingest/health")
        if response != {"status": "ok"}:
            raise TargetTelemetryError("observer readiness response is invalid")

    def publish(self, events: Sequence[TelemetryEvent]) -> None:
        if not events:
            return
        response = self._request(
            "POST",
            "/v1/ingest/events",
            {"events": [event.to_dict() for event in events]},
        )
        accepted = response.get("accepted") if isinstance(response, Mapping) else None
        if type(accepted) is not int or not 0 <= accepted <= len(events):
            raise TargetTelemetryError("observer ingest response is invalid")

    def _request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = None
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._token}"}
        if payload is not None:
            data = json.dumps(
                dict(payload), allow_nan=False, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self._endpoint}{path}", data=data, headers=headers, method=method
        )
        try:
            with self._opener.open(request, timeout=_DEFAULT_TIMEOUT_S) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise TargetTelemetryError(
                f"observer request failed with HTTP status {exc.code}"
            ) from exc
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise TargetTelemetryError("observer request failed") from exc
        if len(data) > MAX_RESPONSE_BYTES:
            raise TargetTelemetryError("observer response exceeds the size limit")
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TargetTelemetryError("observer response is not valid JSON") from exc
        if type(value) is not dict:
            raise TargetTelemetryError("observer response is invalid")
        return value


def _read_private_toml(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise TargetTelemetryError("telemetry config file is unavailable") from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
            raise TargetTelemetryError("telemetry config file must be a mode-0600 regular file")
        if metadata.st_uid != os.getuid():
            raise TargetTelemetryError("telemetry config file must be owned by the current user")
        data = os.read(fd, MAX_RESPONSE_BYTES + 1)
    finally:
        os.close(fd)
    if not data or len(data) > MAX_RESPONSE_BYTES:
        raise TargetTelemetryError("telemetry config file is invalid")
    try:
        value = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise TargetTelemetryError("telemetry config file is not valid TOML") from exc
    if type(value) is not dict:
        raise TargetTelemetryError("telemetry config must be a TOML table")
    return value


def _is_loopback_http_endpoint(value: str) -> bool:
    parsed = urlsplit(value)
    return (
        parsed.scheme == "http"
        and bool(parsed.hostname)
        and is_loopback_host(parsed.hostname)
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
        and parsed.path in {"", "/"}
    )


__all__ = [
    "HttpObserverTransport",
    "TargetTelemetryConfig",
    "TargetTelemetryError",
    "build_telemetry_emitter",
    "load_telemetry_config",
]
