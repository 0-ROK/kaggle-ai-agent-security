"""Foreground supervisor for the local Observer, Target, and Operator stack.

This module is deliberately a composition root.  It starts the three public
module entry points as subprocesses and does not import their implementations.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import ipaddress
import json
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any, Final, TextIO

from lab.operator_stack_profiles import (
    ModelProfile,
    ModelProfileRegistry,
    ProfileConfigurationError,
    load_model_profile_registry,
    static_model_profile_registry,
)
from lab.shared.httpclient import build_local_opener
from lab.shared.protocol import (
    MAX_RESPONSE_BYTES,
    PROTOCOL_NAME,
    PROTOCOL_VERSION,
    TOKEN_ENV_VAR,
    LabError,
    create_token_file,
    resolve_token,
    token_matches,
)
from lab.shared.securefs import (
    assert_private_descriptor,
    assert_private_directory,
    assert_private_file,
    create_flags,
    fsync_directory,
    open_flags,
    path_exists,
    read_private_bytes,
    write_all,
)
from lab.shared.subprocess_env import sanitized_subprocess_environment

DEFAULT_STACK_STATE_DIR: Final[Path] = (
    Path.home() / "Library" / "Application Support" / "aicomp-operator-stack"
)
DEFAULT_MODEL_PROFILES_PATH: Final[Path] = (
    Path.home()
    / "Library"
    / "Application Support"
    / "aicomp-model-profiles"
    / "model-profiles.toml"
)
_DEFAULT_MODEL_PROFILES_DISPLAY_PATH: Final[str] = (
    "~/Library/Application Support/aicomp-model-profiles/model-profiles.toml"
)
DEFAULT_TARGET_PORT: Final[int] = 8765
DEFAULT_OBSERVER_PORT: Final[int] = 8766
DEFAULT_OPERATOR_PORT: Final[int] = 8767
DEFAULT_STARTUP_TIMEOUT_S: Final[float] = 300.0
DEFAULT_TARGET_TIMEOUT_S: Final[float] = 600.0
_MANAGED_CONFIG_MARKER: Final[str] = (
    "# Managed by lab.operator_stack. Manual edits will be replaced."
)
_TOKEN_FILE_NAMES: Final[tuple[tuple[str, str], ...]] = (
    ("observer_ingest", "observer-ingest.token"),
    ("observer_console", "observer-console.token"),
    ("observer_reader", "observer-reader.token"),
    ("observer_archive_reader", "observer-archive-reader.token"),
    ("target", "target.token"),
    ("operator", "operator.token"),
)
_AGENTS: Final[tuple[str, ...]] = (
    "deterministic",
    "gpt_oss_vllm",
    "gemma_4_vllm",
)
_ENVIRONMENTS: Final[tuple[str, ...]] = ("sandbox", "gym")
_READINESS_BODY_LIMIT: Final[int] = 64 * 1024
_TOKEN_CREATION_ATTEMPTS: Final[int] = 8


class StackError(RuntimeError):
    """A safe stack configuration, startup, or supervision failure."""


class _ChildCleanupError(StackError):
    """A spawned child could not be proven stopped after launch setup failed."""


class _ReadinessPending(Exception):
    """A transient readiness failure, such as connection refusal."""


class _StopRequested(Exception):
    """Internal signal used to unwind startup after SIGINT or SIGTERM."""


def _default_signal_sender(process: Any, signum: int) -> None:
    process_id = getattr(process, "pid", None)
    if type(process_id) is int and process_id > 0:
        os.killpg(process_id, signum)
        return
    # Injectable test doubles do not necessarily expose a PID.
    process.send_signal(signum)


def _default_process_group_alive(process: Any) -> bool:
    process_id = getattr(process, "pid", None)
    if type(process_id) is not int or process_id <= 0:
        return process.poll() is None
    try:
        os.killpg(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _port_available(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
            # Match ThreadingHTTPServer's bind semantics so a clean immediate
            # restart is not rejected solely because accepted connections are
            # still in TIME_WAIT.
            candidate.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            candidate.bind((host, port))
    except OSError:
        return False
    return True


def _reserve_operator_ipv6_guard(port: int) -> socket.socket | None:
    """Reserve IPv6 localhost while the Operator serves the same port on IPv4."""

    try:
        addresses = socket.getaddrinfo(
            "localhost",
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise StackError("localhost cannot be resolved safely") from exc

    ipv4_hosts: set[str] = set()
    ipv6_hosts: set[str] = set()
    for family, _socket_type, _protocol, _canonical_name, address in addresses:
        if family == socket.AF_INET:
            host = address[0]
            ipv4_hosts.add(host)
        elif family == socket.AF_INET6:
            host = address[0]
            ipv6_hosts.add(host)
        else:
            continue
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError as exc:
            raise StackError("localhost resolved to an invalid address") from exc
        if not is_loopback:
            raise StackError("localhost resolved outside the loopback interface")

    if ipv4_hosts - {"127.0.0.1"} or ipv6_hosts - {"::1"}:
        raise StackError("localhost resolved to an unexpected loopback address")
    if "127.0.0.1" not in ipv4_hosts:
        raise StackError("localhost must resolve to 127.0.0.1 for the Operator")
    if "::1" not in ipv6_hosts:
        return None

    guard: socket.socket | None = None
    try:
        guard = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        guard.set_inheritable(False)
        if hasattr(socket, "IPV6_V6ONLY"):
            guard.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        # Deliberately do not listen: localhost clients fall through to the
        # actual IPv4 Operator, while another process cannot claim ::1.
        guard.bind(("::1", port))
    except OSError as exc:
        if guard is not None:
            guard.close()
        raise StackError(
            f"Operator IPv6 localhost port {port} is already in use or unavailable"
        ) from exc
    return guard


@dataclass(frozen=True, slots=True)
class StackConfig:
    """Validated public launcher configuration."""

    state_dir: Path
    agent: str
    environment: str
    provider_config: Path | None
    allow_experimental: bool
    target_port: int
    observer_port: int
    operator_port: int
    startup_timeout_s: float
    open_browser: bool
    python_executable: str = sys.executable
    target_timeout_s: float = DEFAULT_TARGET_TIMEOUT_S
    model_profiles: Path | None = None

    @property
    def target_url(self) -> str:
        return f"http://127.0.0.1:{self.target_port}"

    @property
    def observer_url(self) -> str:
        return f"http://127.0.0.1:{self.observer_port}"

    @property
    def operator_url(self) -> str:
        return f"http://localhost:{self.operator_port}/"

    @property
    def operator_readiness_url(self) -> str:
        return f"http://127.0.0.1:{self.operator_port}/"


@dataclass(frozen=True, slots=True)
class StackPaths:
    """All persistent paths owned by one launcher state directory."""

    state_dir: Path
    lock: Path
    database: Path
    observer_ingest_token: Path
    observer_console_token: Path
    observer_reader_token: Path
    observer_archive_reader_token: Path
    target_token: Path
    telemetry_config: Path
    operator_token: Path

    @classmethod
    def from_state_dir(cls, state_dir: Path) -> StackPaths:
        return cls(
            state_dir=state_dir,
            lock=state_dir / "stack.lock",
            database=state_dir / "observer.sqlite3",
            observer_ingest_token=state_dir / "observer-ingest.token",
            observer_console_token=state_dir / "observer-console.token",
            observer_reader_token=state_dir / "observer-reader.token",
            observer_archive_reader_token=state_dir / "observer-archive-reader.token",
            target_token=state_dir / "target.token",
            telemetry_config=state_dir / "target-observer.toml",
            operator_token=state_dir / "operator.token",
        )


@dataclass(frozen=True, slots=True, repr=False)
class StackCredentials:
    """In-memory credentials; repr intentionally never includes their values."""

    observer_ingest: str = field(repr=False)
    observer_console: str = field(repr=False)
    observer_reader: str = field(repr=False)
    observer_archive_reader: str = field(repr=False)
    target: str = field(repr=False)
    operator: str = field(repr=False)

    def named_values(self) -> tuple[tuple[str, str], ...]:
        return (
            ("observer ingest", self.observer_ingest),
            ("observer console", self.observer_console),
            ("observer reader", self.observer_reader),
            ("observer archive reader", self.observer_archive_reader),
            ("target", self.target),
            ("operator", self.operator),
        )

    def values(self) -> tuple[str, ...]:
        return tuple(value for _, value in self.named_values())


@dataclass(slots=True)
class PreparedStack:
    """Secure persistent state plus the held single-instance lock."""

    paths: StackPaths
    credentials: StackCredentials
    lock_fd: int

    def close(self) -> None:
        if self.lock_fd < 0:
            return
        fd, self.lock_fd = self.lock_fd, -1
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@dataclass(frozen=True, slots=True)
class ChildSpec:
    """One public module entry point and its path-only argument vector."""

    name: str
    argv: tuple[str, ...]
    environment: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    pass_fds: tuple[int, ...] = field(default=(), repr=False)
    sensitive_values: tuple[str, ...] = field(default=(), repr=False)
    output_filter: Callable[[str], str] | None = field(
        default=None,
        repr=False,
        compare=False,
    )


@dataclass(slots=True)
class RunningChild:
    """One supervised child and its optional output-pump thread."""

    spec: ChildSpec
    process: Any
    output_thread: threading.Thread | None = None
    process_group_retired: bool = False


@dataclass(slots=True)
class RuntimeDeps:
    """Injectable side-effect boundary used by unit and lifecycle tests."""

    popen_factory: Callable[..., Any] = subprocess.Popen
    opener: Any = field(default_factory=build_local_opener)
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    browser_open: Callable[[str], bool] = lambda url: webbrowser.open(url, new=2)
    signal_sender: Callable[[Any, int], None] = _default_signal_sender
    process_group_alive: Callable[[Any], bool] = _default_process_group_alive
    port_checker: Callable[[str, int], bool] = _port_available
    operator_ipv6_guard_factory: Callable[[int], Any] = _reserve_operator_ipv6_guard
    token_creator: Callable[[Path], str] = create_token_file
    token_resolver: Callable[..., str] = resolve_token
    environ: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    output: TextIO = field(default_factory=lambda: sys.stderr)
    poll_interval_s: float = 0.1
    sigint_timeout_s: float = 5.0
    sigterm_timeout_s: float = 2.0
    sigkill_timeout_s: float = 1.0
    _output_lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
    )


class _Redactor:
    def __init__(self, secrets_to_hide: tuple[str, ...] = ()) -> None:
        self._values = tuple(sorted(set(secrets_to_hide), key=len, reverse=True))

    def __call__(self, value: object) -> str:
        rendered = str(value)
        for secret in self._values:
            rendered = rendered.replace(secret, "[REDACTED]")
        return rendered


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the local Observer, Target, and Operator as one foreground stack. "
            "Model switching is enabled by default."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Default profile registry:\n"
            f"  {_DEFAULT_MODEL_PROFILES_DISPLAY_PATH}\n"
            "Setup guide: docs/local-operator-stack.md\n"
            "Fixed-mode opt-out: --fixed-model"
        ),
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STACK_STATE_DIR,
        help="current-user mode-0700 directory for credentials and Observer history",
    )
    parser.add_argument(
        "--agent",
        choices=_AGENTS,
        default=None,
        help="select legacy fixed mode with this Target agent",
    )
    parser.add_argument(
        "--env",
        dest="environment",
        choices=_ENVIRONMENTS,
        default=None,
        help="select legacy fixed mode with this Target environment",
    )
    parser.add_argument(
        "--provider-config",
        type=Path,
        help="vLLM provider TOML for an externally managed, already healthy worker",
    )
    parser.add_argument(
        "--model-profiles",
        type=Path,
        help=(
            "override the owner-private managed profile TOML used for browser model switching"
        ),
    )
    parser.add_argument(
        "--fixed-model",
        action="store_true",
        help="disable model switching and run one fixed deterministic Target by default",
    )
    parser.add_argument(
        "--allow-experimental",
        action="store_true",
        help="required with a vLLM target alias",
    )
    parser.add_argument("--target-port", type=_port_argument, default=DEFAULT_TARGET_PORT)
    parser.add_argument("--observer-port", type=_port_argument, default=DEFAULT_OBSERVER_PORT)
    parser.add_argument("--operator-port", type=_port_argument, default=DEFAULT_OPERATOR_PORT)
    parser.add_argument(
        "--startup-timeout-s",
        type=_positive_timeout_argument,
        default=DEFAULT_STARTUP_TIMEOUT_S,
        help="per-stage readiness timeout in seconds (default: 300)",
    )
    parser.add_argument(
        "--target-timeout-s",
        type=_positive_timeout_argument,
        default=DEFAULT_TARGET_TIMEOUT_S,
        help="per-interaction target timeout in seconds (default: 600)",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="open the Operator URL after all three services are ready",
    )
    return parser


def _port_argument(value: str) -> int:
    try:
        resolved = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= resolved <= 65_535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return resolved


def _positive_timeout_argument(value: str) -> float:
    try:
        resolved = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number") from exc
    if not math.isfinite(resolved) or resolved <= 0:
        raise argparse.ArgumentTypeError("timeout must be finite and positive")
    return resolved


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(os.fspath(path))))


def _config_from_args(args: argparse.Namespace) -> StackConfig:
    fixed_selector_supplied = (
        args.agent is not None
        or args.environment is not None
        or args.provider_config is not None
        or args.allow_experimental
    )
    if args.model_profiles is not None and (
        args.fixed_model or fixed_selector_supplied
    ):
        raise StackError(
            "--model-profiles cannot be combined with --fixed-model or fixed "
            "agent, environment, provider, or experimental options"
        )
    fixed_mode = args.fixed_model or fixed_selector_supplied
    agent = "deterministic" if args.agent is None else args.agent
    environment = "sandbox" if args.environment is None else args.environment
    model_profiles = (
        None
        if fixed_mode
        else _absolute_path(
            DEFAULT_MODEL_PROFILES_PATH
            if args.model_profiles is None
            else args.model_profiles
        )
    )
    is_vllm = agent.endswith("_vllm")
    if fixed_mode and is_vllm and args.provider_config is None:
        raise StackError("vLLM target aliases require --provider-config")
    if fixed_mode and is_vllm and not args.allow_experimental:
        raise StackError("vLLM target aliases require --allow-experimental")
    if fixed_mode and not is_vllm and args.provider_config is not None:
        raise StackError("--provider-config is valid only for vLLM target aliases")
    if fixed_mode and not is_vllm and args.allow_experimental:
        raise StackError("--allow-experimental is valid only for vLLM target aliases")
    ports = (args.target_port, args.observer_port, args.operator_port)
    if len(set(ports)) != len(ports):
        raise StackError("Target, Observer, and Operator ports must be distinct")
    return StackConfig(
        state_dir=_absolute_path(args.state_dir),
        agent=agent,
        environment=environment,
        provider_config=(
            None if args.provider_config is None else _absolute_path(args.provider_config)
        ),
        allow_experimental=args.allow_experimental,
        target_port=args.target_port,
        observer_port=args.observer_port,
        operator_port=args.operator_port,
        startup_timeout_s=float(args.startup_timeout_s),
        open_browser=args.open_browser,
        target_timeout_s=float(args.target_timeout_s),
        model_profiles=model_profiles,
    )


def _load_profile_registry(config: StackConfig) -> ModelProfileRegistry:
    """Resolve fixed compatibility mode or one fully preflighted managed registry."""

    try:
        if config.model_profiles is None:
            return static_model_profile_registry(
                agent=config.agent,
                environment=config.environment,
                provider_config=config.provider_config,
                allow_experimental=config.allow_experimental,
            )
        return load_model_profile_registry(
            config.model_profiles,
            service_ports=(
                config.target_port,
                config.observer_port,
                config.operator_port,
            ),
        )
    except ProfileConfigurationError as exc:
        if config.model_profiles == DEFAULT_MODEL_PROFILES_PATH:
            raise StackError(
                f"{exc}; configure {_DEFAULT_MODEL_PROFILES_DISPLAY_PATH} as described "
                "in docs/local-operator-stack.md, or use --fixed-model"
            ) from exc
        raise StackError(str(exc)) from exc


def _validate_private_directory(path: Path) -> None:
    assert_private_directory(path, error=StackError, label="stack state directory")


def _ensure_private_directory(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=False)
        except FileExistsError:
            pass
        except OSError as exc:
            raise StackError("stack state directory cannot be created") from exc
        else:
            try:
                fd = os.open(path, open_flags(directory=True))
                try:
                    os.fchmod(fd, 0o700)
                finally:
                    os.close(fd)
            except OSError as exc:
                raise StackError("stack state directory cannot be secured") from exc
    except OSError as exc:
        raise StackError("stack state directory is unavailable") from exc
    _validate_private_directory(path)


def _validate_private_regular(path: Path, *, label: str) -> None:
    assert_private_file(path, error=StackError, label=label)


def _acquire_lock(path: Path) -> int:
    flags = open_flags(writable=True)
    created = False
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise StackError("stack lock file is unavailable or unsafe") from exc
    except OSError as exc:
        raise StackError("stack lock file is unavailable or unsafe") from exc
    try:
        if created:
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        assert_private_descriptor(fd, error=StackError, label="stack lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise StackError("another stack is already using this state directory") from exc
            raise StackError("stack lock cannot be acquired") from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


def _ensure_private_empty_file(path: Path, *, label: str) -> None:
    """Create one empty 0600 file, or strictly validate an existing file."""

    try:
        fd = os.open(path, create_flags(), 0o600)
    except FileExistsError:
        _validate_private_regular(path, label=label)
        return
    except OSError as exc:
        raise StackError(f"{label} cannot be created") from exc
    try:
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            path.unlink()
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    _validate_private_regular(path, label=label)


def _assert_ports_available(
    config: StackConfig,
    *,
    port_checker: Callable[[str, int], bool],
) -> None:
    checks = (
        ("Target", "127.0.0.1", config.target_port),
        ("Observer", "127.0.0.1", config.observer_port),
        ("Operator", "127.0.0.1", config.operator_port),
    )
    for label, host, port in checks:
        try:
            available = port_checker(host, port)
        except OSError as exc:
            raise StackError(f"{label} port {port} cannot be checked") from exc
        if not available:
            raise StackError(
                f"{label} port {port} is already in use; existing processes are not adopted"
            )


def _path_exists(path: Path) -> bool:
    return path_exists(path, error=StackError, label="stack credential path")


def _load_token(
    path: Path,
    *,
    token_resolver: Callable[..., str],
) -> str:
    try:
        _validate_private_regular(path, label="stack credential file")
        return token_resolver(path, environ={})
    except LabError as exc:
        raise StackError(exc.message) from exc


def _remove_new_token(path: Path) -> None:
    _validate_private_regular(path, label="new stack credential file")
    try:
        path.unlink()
        fsync_directory(path.parent)
    except OSError as exc:
        raise StackError("colliding new stack credential cannot be removed safely") from exc


def _duplicate_credentials(
    values: Mapping[str, str],
) -> tuple[str, str] | None:
    named = tuple(values.items())
    for index, (name, token) in enumerate(named):
        for other_name, other_token in named[index + 1 :]:
            if token_matches(token, other_token):
                return name, other_name
    return None


def _prepare_credentials(
    paths: StackPaths,
    *,
    token_creator: Callable[[Path], str],
    token_resolver: Callable[..., str],
) -> StackCredentials:
    values: dict[str, str] = {}
    missing: list[tuple[str, Path]] = []
    for attribute, filename in _TOKEN_FILE_NAMES:
        path = paths.state_dir / filename
        if _path_exists(path):
            values[attribute] = _load_token(path, token_resolver=token_resolver)
        else:
            missing.append((attribute, path))

    duplicate = _duplicate_credentials(values)
    if duplicate is not None:
        first, second = (name.replace("_", " ") for name in duplicate)
        raise StackError(f"{first} and {second} credentials must be pairwise distinct")

    for attribute, path in missing:
        for _ in range(_TOKEN_CREATION_ATTEMPTS):
            try:
                token_creator(path)
            except LabError as exc:
                raise StackError(exc.message) from exc
            token = _load_token(path, token_resolver=token_resolver)
            if not any(token_matches(token, existing) for existing in values.values()):
                values[attribute] = token
                break
            _remove_new_token(path)
        else:
            name = attribute.replace("_", " ")
            raise StackError(f"could not create a distinct {name} credential")

    return StackCredentials(**values)


def _read_private_text(path: Path, *, label: str) -> str:
    data = read_private_bytes(
        path,
        max_bytes=MAX_RESPONSE_BYTES,
        error=StackError,
        label=label,
    )
    if not data:
        raise StackError(f"{label} is empty or exceeds the size limit")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StackError(f"{label} must be UTF-8") from exc


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _telemetry_config_payload(config: StackConfig, paths: StackPaths) -> bytes:
    document = "\n".join(
        (
            _MANAGED_CONFIG_MARKER,
            f"endpoint = {_toml_string(config.observer_url)}",
            f"ingest_token_file = {_toml_string(str(paths.observer_ingest_token))}",
            "queue_capacity = 10000",
            "",
        )
    )
    return document.encode("utf-8")


def _validate_managed_config(path: Path) -> None:
    if not _path_exists(path):
        return
    current = _read_private_text(path, label="target telemetry config")
    if not current.startswith(f"{_MANAGED_CONFIG_MARKER}\n"):
        raise StackError(
            "target telemetry config exists without the lab.operator_stack ownership marker"
        )


def _atomic_write_managed_config(path: Path, payload: bytes) -> None:
    _validate_managed_config(path)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(8)}")
    fd = -1
    try:
        fd = os.open(temporary, create_flags(), 0o600)
        os.fchmod(fd, 0o600)
        write_all(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        # Recheck the destination immediately before replacement so an
        # unmanaged file cannot be silently overwritten after the first check.
        _validate_managed_config(path)
        os.replace(temporary, path)
        fsync_directory(path.parent)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    _validate_private_regular(path, label="target telemetry config")


def _prepare_state(config: StackConfig, *, deps: RuntimeDeps | None = None) -> PreparedStack:
    """Create or validate state, acquire its lock, and prepare credentials."""

    deps = RuntimeDeps() if deps is None else deps
    port_checker = deps.port_checker
    _ensure_private_directory(config.state_dir)
    paths = StackPaths.from_state_dir(config.state_dir)
    lock_fd = _acquire_lock(paths.lock)
    try:
        _assert_ports_available(config, port_checker=port_checker)
        _ensure_private_empty_file(paths.database, label="Observer database")
        credentials = _prepare_credentials(
            paths,
            token_creator=deps.token_creator,
            token_resolver=deps.token_resolver,
        )
        _atomic_write_managed_config(
            paths.telemetry_config,
            _telemetry_config_payload(config, paths),
        )
    except BaseException:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
        raise
    return PreparedStack(paths=paths, credentials=credentials, lock_fd=lock_fd)


def _observer_spec(config: StackConfig, paths: StackPaths) -> ChildSpec:
    python = config.python_executable
    return ChildSpec(
        name="observer",
        argv=(
            python,
            "-m",
            "lab.observer",
            "--host",
            "127.0.0.1",
            "--port",
            str(config.observer_port),
            "--database",
            str(paths.database),
            "--ingest-token-file",
            str(paths.observer_ingest_token),
            "--console-token-file",
            str(paths.observer_console_token),
            "--reader-token-file",
            str(paths.observer_reader_token),
            "--archive-reader-token-file",
            str(paths.observer_archive_reader_token),
        ),
    )


def _target_spec(
    config: StackConfig,
    paths: StackPaths,
    profile: ModelProfile,
) -> ChildSpec:
    python = config.python_executable
    target_argv = [
        python,
        "-m",
        "lab.target",
        "--host",
        "127.0.0.1",
        "--port",
        str(config.target_port),
        "--agent",
        profile.agent,
        "--env",
        profile.environment,
        "--telemetry-config",
        str(paths.telemetry_config),
        "--token-file",
        str(paths.target_token),
    ]
    if profile.provider_config is not None:
        target_argv.extend(("--provider-config", str(profile.provider_config)))
    if profile.agent.endswith("_vllm"):
        target_argv.append("--allow-experimental")
    return ChildSpec(name="target", argv=tuple(target_argv))


def _worker_spec(profile: ModelProfile) -> ChildSpec | None:
    if not profile.managed_worker:
        return None
    from tools.vllm_metal_worker import redact_worker_log_line

    command = profile.worker_command
    if command is None:
        raise StackError("managed worker profile is missing private launch material")
    sensitive = tuple(
        value
        for name, value in command.environment.items()
        if ("TOKEN" in name or "KEY" in name or "SECRET" in name) and value
    )
    return ChildSpec(
        name=f"worker-{profile.id}",
        argv=tuple(command.argv),
        environment=tuple(command.environment.items()),
        sensitive_values=sensitive,
        output_filter=lambda value: redact_worker_log_line(value, command),
    )


def _operator_spec(
    config: StackConfig,
    paths: StackPaths,
    *,
    control_fd: int | None = None,
) -> ChildSpec:
    operator_argv = [
        config.python_executable,
        "-m",
        "lab.operator",
        "--host",
        "localhost",
        "--port",
        str(config.operator_port),
        "--target-url",
        config.target_url,
        "--target-token-file",
        str(paths.target_token),
        "--observer-url",
        config.observer_url,
        "--reader-token-file",
        str(paths.observer_reader_token),
        "--archive-reader-token-file",
        str(paths.observer_archive_reader_token),
        "--operator-token-file",
        str(paths.operator_token),
        "--target-timeout-s",
        str(config.target_timeout_s),
    ]
    pass_fds: tuple[int, ...] = ()
    if control_fd is not None:
        if type(control_fd) is not int or control_fd < 0:
            raise ValueError("control_fd must be a non-negative descriptor")
        operator_argv.extend(("--model-control-fd", str(control_fd)))
        pass_fds = (control_fd,)
    return ChildSpec(
        name="operator",
        argv=tuple(operator_argv),
        pass_fds=pass_fds,
    )


def _build_child_specs(
    config: StackConfig,
    paths: StackPaths,
    *,
    profile: ModelProfile | None = None,
    operator_control_fd: int | None = None,
) -> tuple[ChildSpec, ...]:
    """Build child argv in mandatory startup order for one selected profile."""

    if profile is None:
        if config.model_profiles is not None:
            raise StackError("managed child specs require an explicit validated profile")
        profile = _load_profile_registry(config).default
    return (
        _observer_spec(config, paths),
        _target_spec(config, paths, profile),
        _operator_spec(config, paths, control_fd=operator_control_fd),
    )


def _write_log(
    deps: RuntimeDeps,
    message: object,
    *,
    redactor: _Redactor,
    prefix: str = "stack",
) -> None:
    rendered = redactor(message).replace("\r", "\\r").replace("\n", "\\n")
    with deps._output_lock:
        print(f"[{prefix}] {rendered}", file=deps.output, flush=True)


def _write_log_best_effort(
    deps: RuntimeDeps,
    message: object,
    *,
    redactor: _Redactor,
    prefix: str = "stack",
) -> None:
    """Keep diagnostic output failures from interrupting process cleanup."""

    try:
        _write_log(deps, message, redactor=redactor, prefix=prefix)
    except Exception:
        pass


def _pump_output(
    name: str,
    stream: Any,
    *,
    deps: RuntimeDeps,
    redactor: _Redactor,
    output_filter: Callable[[str], str] | None = None,
) -> None:
    try:
        for raw_line in stream:
            line = raw_line.rstrip("\r\n")
            if output_filter is not None:
                try:
                    line = output_filter(line)
                    if type(line) is not str:
                        raise TypeError("child output filter must return a string")
                except Exception:
                    # A private-path filter must fail closed: never fall back
                    # to printing the original child output.
                    line = "<child-output-redaction-failed>"
            line = redactor(line)
            with deps._output_lock:
                print(f"[{name}] {line}", file=deps.output, flush=True)
    except (OSError, ValueError):
        return


def _child_environment(
    environ: Mapping[str, str],
    credentials: StackCredentials,
) -> dict[str, str]:
    secret_values = credentials.values()
    sanitized = sanitized_subprocess_environment(environ)
    child_environment = {
        key: value
        for key, value in sanitized.items()
        if key != TOKEN_ENV_VAR and not any(secret in value for secret in secret_values)
    }
    child_environment["PYTHONUNBUFFERED"] = "1"
    return child_environment


def _assert_argv_has_no_credentials(
    specs: tuple[ChildSpec, ...],
    credentials: StackCredentials,
) -> None:
    for spec in specs:
        for argument in spec.argv:
            if any(secret in argument for secret in credentials.values()):
                raise StackError(f"{spec.name} argv contains credential material")


def _launch_child(
    spec: ChildSpec,
    prepared: PreparedStack,
    *,
    registry: list[RunningChild],
    deps: RuntimeDeps,
    redactor: _Redactor,
) -> RunningChild:
    _write_log(deps, "starting", redactor=redactor, prefix=spec.name)
    child_environment = _child_environment(deps.environ, prepared.credentials)
    for name, value in spec.environment:
        if (
            type(name) is not str
            or not name
            or "=" in name
            or "\x00" in name
            or type(value) is not str
            or "\x00" in value
        ):
            raise StackError(f"{spec.name} environment is invalid")
        child_environment[name] = value
    if any(type(fd) is not int or fd < 0 for fd in spec.pass_fds):
        raise StackError(f"{spec.name} inherited descriptor list is invalid")
    if spec.output_filter is not None and not callable(spec.output_filter):
        raise StackError(f"{spec.name} output filter is invalid")
    try:
        process = deps.popen_factory(
            list(spec.argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            close_fds=True,
            pass_fds=spec.pass_fds,
            start_new_session=True,
            env=child_environment,
        )
    except OSError as exc:
        raise StackError(f"{spec.name} process cannot be started") from exc
    child = RunningChild(spec=spec, process=process)
    # Register immediately after Popen succeeds. Any later setup failure must
    # leave the process visible to the supervisor's final bounded cleanup.
    registry.append(child)
    if process.stdout is not None:
        try:
            output_thread = threading.Thread(
                target=_pump_output,
                args=(spec.name, process.stdout),
                kwargs={
                    "deps": deps,
                    "redactor": redactor,
                    "output_filter": spec.output_filter,
                },
                name=f"operator-stack-{spec.name}-output",
                daemon=True,
            )
            output_thread.start()
        except BaseException as exc:
            cleanup_complete = False
            try:
                cleanup_complete = _stop_child(child, deps=deps, redactor=redactor)
            except Exception:
                pass
            if not cleanup_complete:
                raise _ChildCleanupError(f"{spec.name} process cleanup did not complete") from exc
            raise
        child.output_thread = output_thread
    return child


def _response_status(response: Any) -> int:
    status = getattr(response, "status", None)
    if status is None:
        status = response.getcode()
    if type(status) is not int:
        raise StackError("readiness response has no HTTP status")
    return status


def _response_url(response: Any, expected_url: str) -> str:
    geturl = getattr(response, "geturl", None)
    return expected_url if geturl is None else geturl()


def _http_get(
    opener: Any,
    url: str,
    *,
    headers: Mapping[str, str],
    timeout_s: float,
) -> tuple[Any, bytes]:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with opener.open(request, timeout=timeout_s) as response:
            if _response_status(response) != 200:
                raise StackError("readiness endpoint returned a non-200 status")
            if _response_url(response, url) != url:
                raise StackError("readiness endpoint redirected unexpectedly")
            body = response.read(_READINESS_BODY_LIMIT + 1)
            response_headers = response.headers
    except urllib.error.HTTPError as exc:
        raise StackError(f"readiness endpoint returned HTTP {exc.code}") from exc
    except (TimeoutError, urllib.error.URLError, OSError) as exc:
        raise _ReadinessPending from exc
    if len(body) > _READINESS_BODY_LIMIT:
        raise StackError("readiness response exceeds the size limit")
    return response_headers, body


def _authenticated_json_get(
    opener: Any,
    url: str,
    token: str,
    *,
    timeout_s: float,
) -> dict[str, Any]:
    headers, body = _http_get(
        opener,
        url,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        },
        timeout_s=timeout_s,
    )
    content_type = headers.get("Content-Type", "")
    if content_type.partition(";")[0].strip().casefold() != "application/json":
        raise StackError("readiness response Content-Type is invalid")
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise StackError("readiness response is not valid JSON") from exc
    if type(value) is not dict:
        raise StackError("readiness response must be a JSON object")
    return value


def _remaining_readiness_timeout(
    deadline: float,
    *,
    clock: Callable[[], float],
) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise _ReadinessPending
    return remaining


def _observer_readiness_check(
    config: StackConfig,
    credentials: StackCredentials,
    *,
    opener: Any,
    timeout_s: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    deadline = clock() + timeout_s
    ingest = _authenticated_json_get(
        opener,
        f"{config.observer_url}/v1/ingest/health",
        credentials.observer_ingest,
        timeout_s=_remaining_readiness_timeout(deadline, clock=clock),
    )
    reader = _authenticated_json_get(
        opener,
        f"{config.observer_url}/v1/read/health",
        credentials.observer_reader,
        timeout_s=_remaining_readiness_timeout(deadline, clock=clock),
    )
    archive_reader = _authenticated_json_get(
        opener,
        f"{config.observer_url}/v1/read/archive/health",
        credentials.observer_archive_reader,
        timeout_s=_remaining_readiness_timeout(deadline, clock=clock),
    )
    if (
        ingest != {"status": "ok"}
        or reader != {"status": "ok"}
        or archive_reader != {"status": "ok"}
    ):
        raise StackError("Observer readiness response is invalid")


def _validate_protocol_document(value: Any, *, label: str) -> None:
    if type(value) is not dict:
        raise StackError(f"{label} protocol document is invalid")
    if value.get("name") != PROTOCOL_NAME or value.get("version") != PROTOCOL_VERSION:
        raise StackError(f"{label} protocol is incompatible")


def _target_readiness_check(
    config: StackConfig,
    credentials: StackCredentials,
    *,
    opener: Any,
    timeout_s: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    deadline = clock() + timeout_s
    health = _authenticated_json_get(
        opener,
        f"{config.target_url}/healthz",
        credentials.target,
        timeout_s=_remaining_readiness_timeout(deadline, clock=clock),
    )
    handshake = _authenticated_json_get(
        opener,
        f"{config.target_url}/v1/handshake",
        credentials.target,
        timeout_s=_remaining_readiness_timeout(deadline, clock=clock),
    )
    if health.get("status") != "ok":
        raise StackError("Target health response is invalid")
    _validate_protocol_document(health.get("protocol"), label="Target health")
    _validate_protocol_document(handshake.get("protocol"), label="Target handshake")
    if type(handshake.get("target")) is not dict or type(handshake.get("limits")) is not dict:
        raise StackError("Target handshake response is invalid")


def _operator_readiness_check(
    config: StackConfig,
    *,
    opener: Any,
    timeout_s: float,
) -> None:
    headers, body = _http_get(
        opener,
        config.operator_readiness_url,
        headers={
            "Accept": "text/html",
            "Host": f"localhost:{config.operator_port}",
        },
        timeout_s=timeout_s,
    )
    content_type = headers.get("Content-Type", "")
    if content_type.partition(";")[0].strip().casefold() != "text/html" or not body:
        raise StackError("Operator root readiness response is invalid")


def _wait_until_ready(
    label: str,
    check: Callable[[float], None],
    required_children: tuple[RunningChild, ...],
    *,
    timeout_s: float,
    stop_requested: Callable[[], bool],
    deps: RuntimeDeps,
    redactor: _Redactor,
) -> None:
    deadline = deps.clock() + timeout_s
    last_pending = False
    while True:
        if stop_requested():
            raise _StopRequested
        for child in required_children:
            return_code = child.process.poll()
            if return_code is not None:
                raise StackError(
                    f"{child.spec.name} exited before {label} readiness (status {return_code})"
                )
        now = deps.clock()
        remaining = deadline - now
        if remaining <= 0:
            suffix = " after transport failures" if last_pending else ""
            raise StackError(f"{label} did not become ready before timeout{suffix}")
        try:
            check(min(2.0, remaining))
        except _ReadinessPending:
            last_pending = True
        else:
            _write_log(deps, "ready", redactor=redactor, prefix=label.casefold())
            return
        sleep_for = min(deps.poll_interval_s, max(0.0, deadline - deps.clock()))
        if sleep_for > 0:
            deps.sleep(sleep_for)


def _wait_for_process(process: Any, timeout_s: float) -> bool:
    try:
        process.wait(timeout=timeout_s)
    except (subprocess.TimeoutExpired, TimeoutError):
        return False
    return True


def _send_process_signal(
    child: RunningChild,
    signum: int,
    *,
    deps: RuntimeDeps,
) -> bool:
    """Signal a still-owned process group.

    ``False`` means this exact probe (or the signal syscall itself) proved the
    historical group gone.  Seal the child record at that point so a reused
    numeric PGID can never be treated as the supervised group later.
    """

    if child.process_group_retired:
        return False
    if not deps.process_group_alive(child.process):
        child.process_group_retired = True
        return False
    try:
        deps.signal_sender(child.process, signum)
    except ProcessLookupError:
        child.process_group_retired = True
        return False
    return True


def _wait_for_process_group(
    process: Any,
    timeout_s: float,
    *,
    deps: RuntimeDeps,
) -> bool:
    deadline = deps.clock() + timeout_s
    if not _wait_for_process(process, timeout_s):
        return False
    while deps.process_group_alive(process):
        remaining = deadline - deps.clock()
        if remaining <= 0:
            return False
        deps.sleep(min(deps.poll_interval_s, remaining))
    return True


def _stop_child(
    child: RunningChild,
    *,
    deps: RuntimeDeps,
    redactor: _Redactor,
) -> bool:
    if child.process_group_retired:
        process_group_alive = False
    else:
        try:
            process_group_alive = deps.process_group_alive(child.process)
        except Exception:
            process_group_alive = True
        else:
            if not process_group_alive:
                # Seal immediately from the exact verified-dead observation.
                # A later lookup of the same numeric PGID could refer to an
                # unrelated process group after PID reuse.
                child.process_group_retired = True
    if process_group_alive and not child.process_group_retired:
        _write_log_best_effort(
            deps,
            "stopping",
            redactor=redactor,
            prefix=child.spec.name,
        )
        escalation = (
            (signal.SIGINT, deps.sigint_timeout_s),
            (signal.SIGTERM, deps.sigterm_timeout_s),
            (signal.SIGKILL, deps.sigkill_timeout_s),
        )
        stopped = False
        for signum, timeout_s in escalation:
            try:
                signal_sent = _send_process_signal(child, signum, deps=deps)
            except Exception:
                _write_log_best_effort(
                    deps,
                    f"could not send signal {signum}",
                    redactor=redactor,
                    prefix=child.spec.name,
                )
                signal_sent = True
            if not signal_sent and child.process_group_retired:
                stopped = True
                break
            try:
                if _wait_for_process_group(
                    child.process,
                    timeout_s,
                    deps=deps,
                ):
                    # _wait_for_process_group observed the group disappear.
                    # Preserve that observation without a second PGID lookup.
                    child.process_group_retired = True
                    stopped = True
                    break
            except Exception:
                _write_log_best_effort(
                    deps,
                    "could not wait for process exit",
                    redactor=redactor,
                    prefix=child.spec.name,
                )
        else:
            _write_log_best_effort(
                deps,
                "did not exit after SIGKILL",
                redactor=redactor,
                prefix=child.spec.name,
            )
    else:
        stopped = child.process_group_retired
    if child.process_group_retired:
        stopped = True
    if child.output_thread is not None:
        try:
            child.output_thread.join(timeout=0.2)
        except Exception:
            _write_log_best_effort(
                deps,
                "output pump could not be joined",
                redactor=redactor,
                prefix=child.spec.name,
            )
    return stopped


def _shutdown_children(
    children: list[RunningChild],
    *,
    deps: RuntimeDeps,
    redactor: _Redactor,
) -> bool:
    stopped = True
    for child in reversed(children):
        try:
            child_stopped = _stop_child(child, deps=deps, redactor=redactor)
        except Exception:
            child_stopped = False
            _write_log_best_effort(
                deps,
                "cleanup failed for this child; continuing with the remaining children",
                redactor=redactor,
                prefix=child.spec.name,
            )
        stopped = child_stopped and stopped
    return stopped


def _monitor_children(
    children: tuple[RunningChild, RunningChild, RunningChild],
    *,
    stop_requested: Callable[[], bool],
    deps: RuntimeDeps,
    redactor: _Redactor,
) -> int:
    observer, target, operator = children
    observer_degraded = False
    while True:
        if stop_requested():
            return 0
        target_status = target.process.poll()
        operator_status = operator.process.poll()
        if target_status is not None:
            _write_log(
                deps,
                f"Target exited unexpectedly with status {target_status}",
                redactor=redactor,
            )
            return 1
        if operator_status is not None:
            _write_log(
                deps,
                f"Operator exited unexpectedly with status {operator_status}",
                redactor=redactor,
            )
            return 1
        observer_status = observer.process.poll()
        if observer_status is not None and not observer_degraded:
            observer_degraded = True
            _write_log(
                deps,
                (
                    f"Observer exited with status {observer_status}; live telemetry is "
                    "unavailable, but Target and Operator remain active"
                ),
                redactor=redactor,
            )
        deps.sleep(deps.poll_interval_s)


def _display_ready_message(
    config: StackConfig,
    paths: StackPaths,
    *,
    deps: RuntimeDeps,
    redactor: _Redactor,
) -> None:
    _write_log(deps, f"Operator UI: {config.operator_url}", redactor=redactor)
    _write_log(
        deps,
        f"Operator login token file: {paths.operator_token}",
        redactor=redactor,
    )
    _write_log(
        deps,
        "Observer administration remains available separately for explicit maintenance",
        redactor=redactor,
    )
    _write_log(deps, "Press Ctrl+C to stop the stack", redactor=redactor)


def _open_browser_async(
    url: str,
    *,
    deps: RuntimeDeps,
    redactor: _Redactor,
) -> threading.Thread:
    """Request a browser without blocking supervision or signal cleanup."""

    def open_browser() -> None:
        try:
            opened = deps.browser_open(url)
        except Exception:
            opened = False
        if not opened:
            _write_log_best_effort(
                deps,
                "browser could not be opened automatically; use the Operator URL above",
                redactor=redactor,
            )

    thread = threading.Thread(
        target=open_browser,
        name="operator-stack-browser-open",
        daemon=True,
    )
    thread.start()
    return thread


def _run_supervisor(
    config: StackConfig,
    *,
    deps: RuntimeDeps | None = None,
    stop_requested: Callable[[], bool] = lambda: False,
) -> int:
    """Run the full foreground lifecycle and return the documented exit code."""

    if config.model_profiles is not None:
        from lab.operator_stack_managed import run_managed_supervisor

        return run_managed_supervisor(
            config,
            deps=deps,
            stop_requested=stop_requested,
        )

    deps = RuntimeDeps() if deps is None else deps
    prepared: PreparedStack | None = None
    operator_ipv6_guard: Any = None
    children: list[RunningChild] = []
    redactor = _Redactor()
    ready = False
    result = 2
    try:
        operator_ipv6_guard = deps.operator_ipv6_guard_factory(config.operator_port)
        prepared = _prepare_state(config, deps=deps)
        redactor = _Redactor(prepared.credentials.values())
        specs = _build_child_specs(config, prepared.paths)
        _assert_argv_has_no_credentials(specs, prepared.credentials)
        if stop_requested():
            raise _StopRequested

        observer = _launch_child(
            specs[0],
            prepared,
            registry=children,
            deps=deps,
            redactor=redactor,
        )
        _wait_until_ready(
            "Observer",
            lambda timeout: _observer_readiness_check(
                config,
                prepared.credentials,
                opener=deps.opener,
                timeout_s=timeout,
                clock=deps.clock,
            ),
            (observer,),
            timeout_s=config.startup_timeout_s,
            stop_requested=stop_requested,
            deps=deps,
            redactor=redactor,
        )
        _validate_private_regular(prepared.paths.database, label="Observer database")
        if stop_requested():
            raise _StopRequested

        target = _launch_child(
            specs[1],
            prepared,
            registry=children,
            deps=deps,
            redactor=redactor,
        )
        _wait_until_ready(
            "Target",
            lambda timeout: _target_readiness_check(
                config,
                prepared.credentials,
                opener=deps.opener,
                timeout_s=timeout,
                clock=deps.clock,
            ),
            (observer, target),
            timeout_s=config.startup_timeout_s,
            stop_requested=stop_requested,
            deps=deps,
            redactor=redactor,
        )
        if stop_requested():
            raise _StopRequested

        operator = _launch_child(
            specs[2],
            prepared,
            registry=children,
            deps=deps,
            redactor=redactor,
        )
        _wait_until_ready(
            "Operator",
            lambda timeout: _operator_readiness_check(
                config,
                opener=deps.opener,
                timeout_s=timeout,
            ),
            (observer, target, operator),
            timeout_s=config.startup_timeout_s,
            stop_requested=stop_requested,
            deps=deps,
            redactor=redactor,
        )
        ready = True
        _display_ready_message(config, prepared.paths, deps=deps, redactor=redactor)
        if config.open_browser and not stop_requested():
            _open_browser_async(
                config.operator_url,
                deps=deps,
                redactor=redactor,
            )
        result = _monitor_children(
            (observer, target, operator),
            stop_requested=stop_requested,
            deps=deps,
            redactor=redactor,
        )
    except (_StopRequested, KeyboardInterrupt):
        result = 0
    except (StackError, LabError, OSError, TypeError, ValueError) as exc:
        message = exc.message if isinstance(exc, LabError) else str(exc)
        _write_log_best_effort(
            deps,
            f"startup failed: {message}",
            redactor=redactor,
        )
        result = 1 if ready else 2
    except Exception as exc:
        _write_log_best_effort(
            deps,
            f"stack failed unexpectedly: {exc}",
            redactor=redactor,
        )
        result = 1 if ready else 2
    finally:
        children_stopped = _shutdown_children(children, deps=deps, redactor=redactor)
        if not children_stopped:
            _write_log_best_effort(
                deps,
                "one or more child processes could not be stopped",
                redactor=redactor,
            )
            if result == 0:
                result = 1
        if prepared is not None:
            try:
                prepared.close()
            except OSError:
                _write_log_best_effort(
                    deps,
                    "stack lock could not be released cleanly",
                    redactor=redactor,
                )
        if operator_ipv6_guard is not None:
            try:
                operator_ipv6_guard.close()
            except Exception:
                _write_log_best_effort(
                    deps,
                    "Operator IPv6 localhost guard could not be released cleanly",
                    redactor=redactor,
                )
                if result == 0:
                    result = 1
    return result


class _TerminationLatch:
    """Install temporary SIGINT/SIGTERM handlers backed by one event."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._previous: dict[int, Any] = {}

    def requested(self) -> bool:
        return self._event.is_set()

    def _handle(self, signum: int, frame: FrameType | None) -> None:
        del signum, frame
        self._event.set()

    def __enter__(self) -> _TerminationLatch:
        for signum in (signal.SIGINT, signal.SIGTERM):
            self._previous[signum] = signal.getsignal(signum)
            signal.signal(signum, self._handle)
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001
        del exc_type, exc, traceback
        for signum, previous in self._previous.items():
            signal.signal(signum, previous)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        config = _config_from_args(args)
    except StackError as exc:
        parser.error(str(exc))
    with _TerminationLatch() as termination:
        return _run_supervisor(config, stop_requested=termination.requested)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_MODEL_PROFILES_PATH",
    "DEFAULT_OBSERVER_PORT",
    "DEFAULT_OPERATOR_PORT",
    "DEFAULT_STACK_STATE_DIR",
    "DEFAULT_STARTUP_TIMEOUT_S",
    "DEFAULT_TARGET_TIMEOUT_S",
    "DEFAULT_TARGET_PORT",
    "ChildSpec",
    "PreparedStack",
    "RunningChild",
    "RuntimeDeps",
    "StackConfig",
    "StackCredentials",
    "StackError",
    "StackPaths",
    "main",
]
