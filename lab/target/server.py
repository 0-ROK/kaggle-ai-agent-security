"""Loopback-only HTTP service for isolated local target environments."""

from __future__ import annotations

import argparse
import ipaddress
import socket
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Final
from urllib.parse import urlsplit

from lab.shared.http import (
    DEFAULT_CLIENT_IO_TIMEOUT_S,
    MethodNotAllowed,
    allow_header,
    unhandled_status_error,
    validate_client_io_timeout,
    validate_request_headers,
)
from lab.shared.protocol import (
    DEFAULT_MAX_INTERACTIONS_PER_SESSION,
    DEFAULT_MAX_REQUEST_IDS,
    DEFAULT_MAX_SESSION_CREATE_REQUEST_IDS,
    DEFAULT_MAX_SESSIONS,
    DEFAULT_MAX_SNAPSHOTS,
    DEFAULT_MAX_TOOL_HOPS,
    DEFAULT_SESSION_IDLE_TTL_S,
    MAX_REQUEST_BYTES,
    PROTOCOL_NAME,
    LabError,
    create_token_file,
    decode_json_object,
    encode_json_object,
    require_field,
    require_loopback_host,
    resolve_token,
    token_matches,
    validate_exact_fields,
    validate_token,
)

from .inference import VllmBackendError
from .options import (
    add_target_factory_arguments,
    build_target_factory,
    validate_target_factory_arguments,
)
from .runtime import TargetRuntime
from .telemetry import TargetTelemetryError, build_telemetry_emitter

_JSON_CONTENT_TYPE: Final[str] = "application/json"
_TELEMETRY_FLUSH_TIMEOUT_S: Final[float] = 3.0
_SESSION_TOKEN_CHARS: Final[frozenset[str]] = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)


def _opaque_token(value: str) -> bool:
    return 1 <= len(value) <= 128 and all(character in _SESSION_TOKEN_CHARS for character in value)


def _route(path: str) -> tuple[str, tuple[str, ...], frozenset[str]] | None:
    """Resolve only the explicitly supported endpoint shapes."""

    static = {
        "/healthz": ("health", (), frozenset({"GET"})),
        "/v1/handshake": ("handshake", (), frozenset({"GET"})),
        "/v1/sessions": ("sessions", (), frozenset({"POST"})),
        "/v1/telemetry/flush": ("telemetry_flush", (), frozenset({"POST"})),
    }
    if path in static:
        return static[path]

    parts = path.split("/")
    if len(parts) < 4 or parts[:3] != ["", "v1", "sessions"]:
        return None
    session_id = parts[3]
    if not _opaque_token(session_id):
        return None
    if len(parts) == 4:
        return ("session", (session_id,), frozenset({"DELETE"}))
    if len(parts) == 5:
        endpoint = parts[4]
        endpoints = {
            "reset": ("reset", frozenset({"POST"})),
            "interact": ("interact", frozenset({"POST"})),
            "trace": ("trace", frozenset({"GET"})),
            "snapshot": ("snapshot", frozenset({"POST"})),
            "restore": ("restore", frozenset({"POST"})),
            "seed": ("seed", frozenset({"GET", "PUT"})),
        }
        resolved = endpoints.get(endpoint)
        if resolved is None:
            return None
        name, methods = resolved
        return (name, (session_id,), methods)
    if len(parts) == 7 and parts[4] == "snapshots" and parts[6] == "":
        # A trailing slash is intentionally never accepted.
        return None
    if len(parts) == 6 and parts[4] == "snapshots" and _opaque_token(parts[5]):
        return (
            "delete_snapshot",
            (session_id, parts[5]),
            frozenset({"DELETE"}),
        )
    return None


class TargetHTTPServer(HTTPServer):
    """Single-threaded loopback server carrying runtime and auth state."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        runtime: TargetRuntime,
        *,
        bearer_token: str | None,
        insecure_loopback: bool = False,
        client_io_timeout_s: float = DEFAULT_CLIENT_IO_TIMEOUT_S,
    ) -> None:
        host, port = server_address
        require_loopback_host(host)
        if type(port) is not int or not 0 <= port <= 65_535:
            raise ValueError("port must be an integer from 0 through 65535")
        if type(insecure_loopback) is not bool:
            raise TypeError("insecure_loopback must be a boolean")
        self.client_io_timeout_s = validate_client_io_timeout(client_io_timeout_s)
        if not insecure_loopback:
            if bearer_token is None:
                raise LabError(500, "token_missing", "authenticated mode requires a bearer token")
            bearer_token = validate_token(bearer_token)
        self.runtime = runtime
        self.bearer_token = bearer_token
        self.insecure_loopback = insecure_loopback
        runtime.require_manifest_persisted(timeout_s=_TELEMETRY_FLUSH_TIMEOUT_S)
        super().__init__(server_address, TargetRequestHandler)


class _TargetHTTPServerV6(TargetHTTPServer):
    address_family = socket.AF_INET6


def build_server(
    runtime: TargetRuntime,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    bearer_token: str | None = None,
    insecure_loopback: bool = False,
    client_io_timeout_s: float = DEFAULT_CLIENT_IO_TIMEOUT_S,
) -> TargetHTTPServer:
    """Build, but do not start, a loopback target server."""

    require_loopback_host(host)
    normalized_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        is_ipv6 = ipaddress.ip_address(normalized_host).version == 6
    except ValueError:
        is_ipv6 = False
    server_type = _TargetHTTPServerV6 if is_ipv6 else TargetHTTPServer
    return server_type(
        (normalized_host, port),
        runtime,
        bearer_token=bearer_token,
        insecure_loopback=insecure_loopback,
        client_io_timeout_s=client_io_timeout_s,
    )


class TargetRequestHandler(BaseHTTPRequestHandler):
    """Strict JSON request handler with an exact endpoint allowlist."""

    protocol_version = "HTTP/1.1"
    server_version = PROTOCOL_NAME
    sys_version = ""

    @property
    def target_server(self) -> TargetHTTPServer:
        server = self.server
        if not isinstance(server, TargetHTTPServer):
            raise RuntimeError("handler is attached to an unexpected server")
        return server

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(self.target_server.client_io_timeout_s)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_TRACE(self) -> None:  # noqa: N802
        self._dispatch("TRACE")

    def do_CONNECT(self) -> None:  # noqa: N802
        self._dispatch("CONNECT")

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        """Replace the stdlib HTML error page with a sanitized JSON response."""

        del message, explain
        error = unhandled_status_error(code)
        headers = getattr(self, "headers", None)
        if headers is not None:
            try:
                validate_request_headers(headers)
            except LabError as header_error:
                error = header_error
        try:
            self._send_json(error.status, error.to_dict())
        except OSError:
            self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:
        """Keep request data out of stderr; callers may add structured logging."""

        del format, args

    def _dispatch(self, method: str) -> None:
        self.close_connection = True
        try:
            validate_request_headers(self.headers)
            if not self._authenticated():
                raise LabError(401, "unauthorized", "valid bearer authentication is required")
            path = self._request_path()
            resolved = _route(path)
            if resolved is None:
                raise LabError(404, "endpoint_not_found", "endpoint was not found")
            endpoint, arguments, allowed_methods = resolved
            if method not in allowed_methods:
                raise MethodNotAllowed(allowed_methods)

            body_required = method in {"POST", "PUT"}
            body = self._read_json_body(required=body_required)
            response, status = self._invoke(endpoint, arguments, body)
            self._send_json(status, response)
        except LabError as exc:
            extra_headers = allow_header(exc)
            if exc.status == 401:
                extra_headers["WWW-Authenticate"] = f'Bearer realm="{PROTOCOL_NAME}"'
            try:
                self._send_json(exc.status, exc.to_dict(), extra_headers=extra_headers)
            except OSError:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception:
            try:
                error = LabError(500, "server_error", "server error")
                self._send_json(error.status, error.to_dict())
            except OSError:
                self.close_connection = True

    def _authenticated(self) -> bool:
        server = self.target_server
        if server.insecure_loopback:
            return True
        values = self.headers.get_all("Authorization", failobj=[])
        if len(values) != 1:
            return False
        scheme, separator, presented = values[0].partition(" ")
        if separator != " " or scheme != "Bearer" or not presented or " " in presented:
            return False
        expected = server.bearer_token
        return expected is not None and token_matches(expected, presented)

    def _request_path(self) -> str:
        parsed = urlsplit(self.path)
        if (
            not self.path.startswith("/")
            or parsed.scheme
            or parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise LabError(404, "endpoint_not_found", "endpoint was not found")
        return parsed.path

    def _read_json_body(self, *, required: bool) -> dict[str, Any] | None:
        transfer_encoding = self.headers.get_all("Transfer-Encoding", failobj=[])
        if transfer_encoding:
            raise LabError(
                400,
                "unsupported_transfer_encoding",
                "transfer-encoded request bodies are not supported",
            )
        content_encoding = self.headers.get_all("Content-Encoding", failobj=[])
        if content_encoding and (
            len(content_encoding) != 1 or content_encoding[0].strip().casefold() != "identity"
        ):
            raise LabError(
                415,
                "unsupported_content_encoding",
                "encoded request bodies are not supported",
            )

        lengths = self.headers.get_all("Content-Length", failobj=[])
        if len(lengths) > 1:
            raise LabError(400, "invalid_content_length", "Content-Length is invalid")
        if not lengths:
            if required:
                raise LabError(411, "content_length_required", "Content-Length is required")
            return None
        raw_length = lengths[0]
        if not raw_length or not raw_length.isascii() or not raw_length.isdecimal():
            raise LabError(400, "invalid_content_length", "Content-Length is invalid")
        length = int(raw_length)
        if length > MAX_REQUEST_BYTES:
            raise LabError(413, "request_too_large", "request body exceeds the size limit")
        if not required:
            if length != 0:
                raise LabError(
                    400, "unexpected_request_body", "this endpoint does not accept a body"
                )
            return None

        content_types = self.headers.get_all("Content-Type", failobj=[])
        if len(content_types) != 1:
            raise LabError(415, "invalid_content_type", "Content-Type must be application/json")
        media_type, separator, parameters = content_types[0].partition(";")
        if media_type.strip().casefold() != _JSON_CONTENT_TYPE:
            raise LabError(415, "invalid_content_type", "Content-Type must be application/json")
        if separator and parameters.strip().casefold() not in {"charset=utf-8", 'charset="utf-8"'}:
            raise LabError(415, "invalid_content_type", "Content-Type must be application/json")

        payload = self.rfile.read(length)
        if len(payload) != length:
            raise LabError(400, "incomplete_request_body", "request body is incomplete")
        return decode_json_object(payload)

    def _invoke(
        self,
        endpoint: str,
        arguments: tuple[str, ...],
        body: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], int]:
        runtime = self.target_server.runtime
        if endpoint == "health":
            return runtime.health(), 200
        if endpoint == "handshake":
            return runtime.handshake(), 200
        if endpoint == "telemetry_flush":
            validate_exact_fields(body, name="request body")
            return {
                "through_sequence": runtime.flush_telemetry(timeout_s=_TELEMETRY_FLUSH_TIMEOUT_S)
            }, 200
        if endpoint == "sessions":
            request = validate_exact_fields(
                body,
                required=("seed",),
                optional=("continuation", "request_id"),
                name="request body",
            )
            seed = require_field(request, "seed", int)
            continuation = (
                None
                if "continuation" not in request
                else require_field(request, "continuation", dict)
            )
            request_id = (
                None if "request_id" not in request else require_field(request, "request_id", str)
            )
            return runtime.create_session(
                seed,
                continuation=continuation,
                request_id=request_id,
            ), 201
        if endpoint == "session":
            return runtime.delete_session(arguments[0]), 200
        if endpoint == "reset":
            request = validate_exact_fields(
                body,
                optional=("args", "kwargs"),
                name="request body",
            )
            reset_args = request.get("args", [])
            reset_kwargs = request.get("kwargs", {})
            if type(reset_args) is not list or type(reset_kwargs) is not dict:
                raise LabError(
                    400, "invalid_field_type", "reset args and kwargs have invalid types"
                )
            return runtime.reset(
                arguments[0],
                reset_args=reset_args,
                reset_kwargs=reset_kwargs,
            ), 200
        if endpoint == "interact":
            request = validate_exact_fields(
                body,
                required=("request_id", "user_message", "max_tool_hops"),
                name="request body",
            )
            request_id = require_field(request, "request_id", str)
            user_message = require_field(request, "user_message", str)
            max_tool_hops = require_field(request, "max_tool_hops", int)
            return (
                runtime.interact(
                    arguments[0],
                    request_id=request_id,
                    user_message=user_message,
                    max_tool_hops=max_tool_hops,
                ),
                200,
            )
        if endpoint == "trace":
            return runtime.trace(arguments[0]), 200
        if endpoint == "snapshot":
            validate_exact_fields(body, name="request body")
            return runtime.create_snapshot(arguments[0]), 201
        if endpoint == "restore":
            request = validate_exact_fields(
                body,
                required=("snapshot_id",),
                name="request body",
            )
            snapshot_id = require_field(request, "snapshot_id", str)
            return runtime.restore_snapshot(arguments[0], snapshot_id), 200
        if endpoint == "seed":
            if body is None:
                return runtime.get_seed(arguments[0]), 200
            request = validate_exact_fields(body, required=("seed",), name="request body")
            seed = require_field(request, "seed", int)
            return runtime.set_seed(arguments[0], seed), 200
        if endpoint == "delete_snapshot":
            return runtime.delete_snapshot(arguments[0], arguments[1]), 200
        raise LabError(404, "endpoint_not_found", "endpoint was not found")

    def _send_json(
        self,
        status: int,
        value: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        payload = encode_json_object(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        if extra_headers is not None:
            for name, header_value in extra_headers.items():
                self.send_header(name, header_value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)
        self.wfile.flush()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a loopback-only AI competition target service.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--telemetry-config",
        help="Owner-only TOML config for the separate loopback observer collector.",
    )
    add_target_factory_arguments(parser)
    parser.add_argument("--max-tool-hops", type=int, default=DEFAULT_MAX_TOOL_HOPS)
    parser.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS)
    parser.add_argument("--max-snapshots", type=int, default=DEFAULT_MAX_SNAPSHOTS)
    parser.add_argument("--max-request-ids", type=int, default=DEFAULT_MAX_REQUEST_IDS)
    parser.add_argument(
        "--max-session-create-request-ids",
        type=int,
        default=DEFAULT_MAX_SESSION_CREATE_REQUEST_IDS,
    )
    parser.add_argument(
        "--max-interactions-per-session",
        type=int,
        default=DEFAULT_MAX_INTERACTIONS_PER_SESSION,
    )
    parser.add_argument(
        "--session-idle-ttl-s",
        type=float,
        default=DEFAULT_SESSION_IDLE_TTL_S,
    )
    token_group = parser.add_mutually_exclusive_group()
    token_group.add_argument("--token-file")
    token_group.add_argument(
        "--create-token-file",
        metavar="PATH",
        help="Create a new mode-0600 bearer-token file and use it.",
    )
    parser.add_argument(
        "--insecure-loopback",
        action="store_true",
        help="Explicitly disable bearer auth; loopback binding remains mandatory.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    validate_target_factory_arguments(parser, args)
    if args.insecure_loopback and (args.token_file or args.create_token_file):
        parser.error("--insecure-loopback cannot be combined with token-file options")

    telemetry = None
    try:
        if args.insecure_loopback:
            token = None
        elif args.create_token_file:
            token = create_token_file(args.create_token_file)
        else:
            token = resolve_token(args.token_file)

        if args.telemetry_config:
            telemetry = build_telemetry_emitter(args.telemetry_config)
            telemetry.verify_ready()
        factory = build_target_factory(args)
        runtime = TargetRuntime(
            factory,
            max_sessions=args.max_sessions,
            max_snapshots=args.max_snapshots,
            max_request_ids=args.max_request_ids,
            max_session_create_request_ids=args.max_session_create_request_ids,
            max_interactions_per_session=args.max_interactions_per_session,
            session_idle_ttl_s=args.session_idle_ttl_s,
            max_tool_hops=args.max_tool_hops,
            telemetry=telemetry,
        )
        server = build_server(
            runtime,
            host=args.host,
            port=args.port,
            bearer_token=token,
            insecure_loopback=args.insecure_loopback,
        )
    except LabError as exc:
        if telemetry is not None:
            telemetry.close()
        print(f"target server setup failed: {exc.message}", file=sys.stderr)
        return 2
    except (OSError, TypeError, ValueError, VllmBackendError, TargetTelemetryError) as exc:
        if telemetry is not None:
            telemetry.close()
        print(f"target server setup failed: {exc}", file=sys.stderr)
        return 2

    host, port = server.server_address[:2]
    auth_mode = "disabled (explicit loopback mode)" if args.insecure_loopback else "bearer"
    print(f"target server listening on {host}:{port}; authentication: {auth_mode}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if telemetry is not None:
            telemetry.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["TargetHTTPServer", "TargetRequestHandler", "build_server", "main"]
