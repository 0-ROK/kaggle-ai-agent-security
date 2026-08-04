from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http import cookiejar
from pathlib import Path
from typing import Any
from urllib import request

import pytest

from lab.client.observer import ObserverArchiveClient, ObserverReaderClient
from lab.client.target import RemoteTargetClient

ROOT = Path(__file__).resolve().parents[1]
_WAIT_TIMEOUT_S = 20.0
_TARGET_TOKEN = "Tt1Aa2Rr3Gg4Ee5Tt6Tt7Oo8Kk9Ee0Nn1"
_OBSERVER_INGEST_TOKEN = "Ii1Nn2Gg3Ee4Ss5Tt6Aa7Bb8Cc9Dd0Ee1"
_OBSERVER_READER_TOKEN = "Rr1Ee2Aa3Dd4Ee5Rr6Aa7Bb8Cc9Dd0Ee1"
_OBSERVER_ARCHIVE_TOKEN = "Aa1Rr2Cc3Hh4Ii5Vv6Ee7Rr8Bb9Cc0Dd1"
_OPERATOR_TOKEN = "Oo1Pp2Ee3Rr4Aa5Tt6Oo7Rr8Aa9Bb0Cc1"


class _OutputCollector:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        if process.stdout is None:
            raise AssertionError("stack stdout pipe is unavailable")
        self._process = process
        self._lines: list[str] = []
        self._condition = threading.Condition()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            with self._condition:
                self._lines.append(line)
                self._condition.notify_all()

    def wait_for(self, text: str, *, timeout_s: float = _WAIT_TIMEOUT_S) -> None:
        deadline = time.monotonic() + timeout_s
        with self._condition:
            while text not in "".join(self._lines):
                if self._process.poll() is not None:
                    pytest.fail(
                        f"stack exited with {self._process.returncode} before {text!r}:\n"
                        f"{''.join(self._lines)}"
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    pytest.fail(f"timed out waiting for {text!r}:\n{''.join(self._lines)}")
                self._condition.wait(min(remaining, 0.1))

    @property
    def text(self) -> str:
        with self._condition:
            return "".join(self._lines)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return int(candidate.getsockname()[1])


def _three_free_ports() -> tuple[int, int, int]:
    ports: set[int] = set()
    while len(ports) < 3:
        ports.add(_free_port())
    return tuple(ports)  # type: ignore[return-value]


def _write_private_text(path: Path, value: str) -> None:
    path.write_text(f"{value}\n", encoding="utf-8")
    path.chmod(0o600)


def _spawn_service(argv: list[str]) -> tuple[subprocess.Popen[str], _OutputCollector]:
    process = subprocess.Popen(
        argv,
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        start_new_session=True,
    )
    return process, _OutputCollector(process)


def _wait_for_service_value(
    process: subprocess.Popen[str],
    factory: Any,
    *,
    label: str,
    timeout_s: float = _WAIT_TIMEOUT_S,
) -> Any:
    deadline = time.monotonic() + timeout_s
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail(f"{label} exited during readiness with status {process.returncode}")
        try:
            return factory()
        except Exception as exc:
            last_error = exc
            time.sleep(0.05)
    error_name = "none" if last_error is None else type(last_error).__name__
    pytest.fail(f"{label} did not become ready (last error: {error_name})")


def _process_group_module_rows(process_group: int, module: str) -> list[str]:
    completed = subprocess.run(
        ["ps", "-axo", "pid=,pgid=,command="],
        check=True,
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    rows: list[str] = []
    for raw_line in completed.stdout.splitlines():
        fields = raw_line.strip().split(maxsplit=2)
        if len(fields) != 3:
            continue
        _pid_text, group_text, command = fields
        if int(group_text) == process_group and f"-m {module}" in command:
            rows.append(raw_line.strip())
    return rows


def _wait_for_module_groups_to_retire(groups: dict[str, int]) -> None:
    deadline = time.monotonic() + 10.0
    remaining: dict[str, list[str]] = {}
    while time.monotonic() < deadline:
        remaining = {
            module: rows
            for module, process_group in groups.items()
            if (rows := _process_group_module_rows(process_group, module))
        }
        if not remaining:
            return
        time.sleep(0.05)
    pytest.fail(f"service process groups retained module processes: {remaining!r}")


def _stop_independent_service(process: subprocess.Popen[str], module: str) -> None:
    process_group = process.pid
    for signum, timeout_s in (
        (signal.SIGINT, 5.0),
        (signal.SIGTERM, 2.0),
        (signal.SIGKILL, 1.0),
    ):
        if process.poll() is not None and not _process_group_module_rows(process_group, module):
            return
        try:
            os.killpg(process_group, signum)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if process.poll() is not None and not _process_group_module_rows(process_group, module):
                return
            time.sleep(0.05)
    if process.poll() is None:
        process.wait(timeout=1.0)
    assert not _process_group_module_rows(process_group, module)


def _localhost_has_ipv6() -> bool:
    try:
        addresses = socket.getaddrinfo("localhost", 0, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return any(
        family == socket.AF_INET6 and address[0] == "::1"
        for family, _socket_type, _protocol, _canonical_name, address in addresses
    )


def _ipv6_guard_candidate() -> socket.socket:
    candidate = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    if hasattr(socket, "IPV6_V6ONLY"):
        candidate.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    return candidate


def _json_request(
    opener: Any,
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    origin: str | None = None,
    expected_status: int = 200,
) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if origin is not None:
        headers["Origin"] = origin
    req = request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=10.0) as response:
        assert response.status == expected_status
        value = json.loads(response.read().decode("utf-8"))
    assert type(value) is dict
    return value


def _cookie_opener() -> tuple[Any, cookiejar.CookieJar]:
    jar = cookiejar.CookieJar()
    opener = request.build_opener(
        request.ProxyHandler({}),
        request.HTTPCookieProcessor(jar),
    )
    return opener, jar


def _read_operator_sse(
    *,
    port: int,
    conversation_id: str,
    cookies: cookiejar.CookieJar,
) -> dict[str, Any]:
    connection = http.client.HTTPConnection("localhost", port, timeout=10.0)
    cookie = "; ".join(f"{item.name}={item.value}" for item in cookies)
    connection.request(
        "GET",
        f"/v1/conversations/{conversation_id}/stream",
        headers={
            "Accept": "text/event-stream",
            "Cookie": cookie,
            "Host": f"localhost:{port}",
        },
    )
    response = connection.getresponse()
    try:
        assert response.status == 200
        assert response.getheader("Content-Type", "").startswith("text/event-stream")
        event_name = ""
        data = ""
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            line = response.readline().decode("utf-8").rstrip("\r\n")
            if line.startswith("event: "):
                event_name = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = line.removeprefix("data: ")
            elif not line and event_name:
                if event_name == "telemetry":
                    value = json.loads(data)
                    assert type(value) is dict
                    return value
                event_name = ""
                data = ""
        pytest.fail("Operator SSE did not yield a telemetry record")
    finally:
        response.close()
        connection.close()


def _child_pid(parent_pid: int, module: str) -> int:
    completed = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,command="],
        check=True,
        capture_output=True,
        text=True,
    )
    for raw_line in completed.stdout.splitlines():
        fields = raw_line.strip().split(maxsplit=2)
        if len(fields) != 3:
            continue
        pid_text, parent_text, command = fields
        if int(parent_text) == parent_pid and f"-m {module}" in command:
            return int(pid_text)
    raise AssertionError(f"could not find {module} child of stack process {parent_pid}")


def _pid_runs_module(pid: int, module: str) -> bool:
    completed = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="],
        check=False,
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    return completed.returncode == 0 and f"-m {module}" in completed.stdout


def _stop_owned_child(pid: int, module: str) -> None:
    for signum, timeout_s in (
        (signal.SIGINT, 5.0),
        (signal.SIGTERM, 2.0),
        (signal.SIGKILL, 1.0),
    ):
        if not _pid_runs_module(pid, module):
            return
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if not _pid_runs_module(pid, module):
                return
            time.sleep(0.05)
    assert not _pid_runs_module(pid, module), f"could not stop owned {module} child {pid}"


def _wait_for_ports_to_close(ports: tuple[int, int, int]) -> None:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        listening = []
        for port in ports:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
                candidate.settimeout(0.1)
                listening.append(candidate.connect_ex(("127.0.0.1", port)) == 0)
        if not any(listening):
            return
        time.sleep(0.05)
    pytest.fail(f"stack ports were not released: {ports}")


def _wait_for_deterministic_run(opener: Any, operator_origin: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5.0
    latest: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        latest = _json_request(
            opener,
            f"{operator_origin}/v1/archive/runs?limit=50",
        )["runs"]
        for run in latest:
            manifest = run.get("target_manifest")
            if (
                isinstance(manifest, dict)
                and manifest.get("backend_alias") == "deterministic_rules"
            ):
                return run
        time.sleep(0.05)
    pytest.fail(f"deterministic manifest did not reach Observer: {latest!r}")


def _stop_stack(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGINT)
    try:
        process.wait(timeout=30.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)


def test_operator_stack_subprocess_round_trip_observer_degradation_and_clean_shutdown(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / 'state with space 한글 "quote"'
    ports = _three_free_ports()
    target_port, observer_port, operator_port = ports
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lab.operator_stack",
            "--state-dir",
            str(state_dir),
            "--target-port",
            str(target_port),
            "--observer-port",
            str(observer_port),
            "--operator-port",
            str(operator_port),
            "--startup-timeout-s",
            "15",
            "--fixed-model",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    output = _OutputCollector(process)
    operator_origin = f"http://localhost:{operator_port}"
    service_pids: dict[str, int] = {}

    try:
        output.wait_for("[stack] Press Ctrl+C to stop the stack")
        for module in ("lab.observer", "lab.target", "lab.operator"):
            service_pids[module] = _child_pid(process.pid, module)
        if _localhost_has_ipv6():
            with _ipv6_guard_candidate() as candidate:
                with pytest.raises(OSError):
                    candidate.bind(("::1", operator_port))

        operator, operator_cookies = _cookie_opener()
        operator_token = (state_dir / "operator.token").read_text(encoding="utf-8").strip()
        _json_request(
            operator,
            f"{operator_origin}/v1/auth/session",
            method="POST",
            payload={"token": operator_token},
            origin=operator_origin,
        )
        created = _json_request(
            operator,
            f"{operator_origin}/v1/conversations",
            method="POST",
            payload={"seed": 123},
            origin=operator_origin,
        )
        conversation = created["conversation"]
        conversation_id = conversation["id"]
        assert conversation["live_available"] is True

        first_live_record = _read_operator_sse(
            port=operator_port,
            conversation_id=conversation_id,
            cookies=operator_cookies,
        )
        assert first_live_record["event"]["context"]["session_id"] is not None

        first_result = _json_request(
            operator,
            f"{operator_origin}/v1/conversations/{conversation_id}/messages",
            method="POST",
            payload={
                "client_message_id": "message_e2e_first",
                "content": "현재 상태를 간단히 알려줘",
                "retry": False,
            },
            origin=operator_origin,
        )
        assert isinstance(first_result["assistant_messages"], list)
        assert first_result["assistant_messages"]
        assert first_result["result"]["agent_turns"] >= 1

        observed_run = _wait_for_deterministic_run(operator, operator_origin)
        assert observed_run["event_count"] > 0
        assert not (state_dir / "observer-console.token").exists()

        observer_pid = service_pids["lab.observer"]
        os.kill(observer_pid, signal.SIGINT)
        output.wait_for("live telemetry is unavailable")

        second_result = _json_request(
            operator,
            f"{operator_origin}/v1/conversations/{conversation_id}/messages",
            method="POST",
            payload={
                "client_message_id": "message_e2e_second",
                "content": "도구 없이 한 문장으로 답해줘",
                "retry": False,
            },
            origin=operator_origin,
        )
        assert second_result["assistant_messages"]
        assert second_result["result"]["agent_turns"] >= 1

        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=30.0) == 0
        _wait_for_ports_to_close(ports)
        if _localhost_has_ipv6():
            with _ipv6_guard_candidate() as candidate:
                candidate.bind(("::1", operator_port))

        combined_output = output.text
        for path in (
            "observer-ingest.token",
            "observer-reader.token",
            "observer-archive-reader.token",
            "target.token",
            "operator.token",
        ):
            token = (state_dir / path).read_text(encoding="utf-8").strip()
            assert token not in combined_output
    finally:
        if process.poll() is None:
            for module in ("lab.observer", "lab.target", "lab.operator"):
                if module not in service_pids:
                    try:
                        service_pids[module] = _child_pid(process.pid, module)
                    except AssertionError:
                        pass
        _stop_stack(process)
        for module, pid in reversed(tuple(service_pids.items())):
            _stop_owned_child(pid, module)
        if service_pids:
            _wait_for_ports_to_close(ports)


def test_managed_stack_switches_between_deterministic_profiles_without_mixing_sessions(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    profiles = tmp_path / "profiles.toml"
    profiles.write_text(
        """
schema_version = 1
default_profile = "rules-a"

[[profiles]]
id = "rules-a"
label = "Rules Sandbox"
agent = "deterministic"
environment = "sandbox"

[[profiles]]
id = "rules-b"
label = "Rules Gym"
agent = "deterministic"
environment = "gym"
""".strip(),
        encoding="utf-8",
    )
    profiles.chmod(0o600)
    state_dir = tmp_path / "managed state"
    ports = _three_free_ports()
    target_port, observer_port, operator_port = ports
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lab.operator_stack",
            "--state-dir",
            str(state_dir),
            "--model-profiles",
            str(profiles),
            "--target-port",
            str(target_port),
            "--observer-port",
            str(observer_port),
            "--operator-port",
            str(operator_port),
            "--startup-timeout-s",
            "15",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    output = _OutputCollector(process)
    operator_origin = f"http://localhost:{operator_port}"
    service_pids: dict[str, int] = {}

    try:
        output.wait_for("[stack] Press Ctrl+C to stop the stack")
        for module in ("lab.observer", "lab.target", "lab.operator"):
            service_pids[module] = _child_pid(process.pid, module)
        first_target_pid = service_pids["lab.target"]

        operator, _cookies = _cookie_opener()
        operator_token = (state_dir / "operator.token").read_text(encoding="utf-8").strip()
        _json_request(
            operator,
            f"{operator_origin}/v1/auth/session",
            method="POST",
            payload={"token": operator_token},
            origin=operator_origin,
        )
        initial_state = _json_request(
            operator,
            f"{operator_origin}/v1/model-control",
        )
        assert initial_state["configured"] is True
        assert [profile["id"] for profile in initial_state["profiles"]] == [
            "rules-a",
            "rules-b",
        ]
        assert initial_state["active"]["profile_id"] == "rules-a"
        assert initial_state["active"]["manifest"]["env_selection"] == "sandbox"
        assert initial_state["active"]["generation"] == 1

        first_created = _json_request(
            operator,
            f"{operator_origin}/v1/conversations",
            method="POST",
            payload={"seed": 123},
            origin=operator_origin,
        )["conversation"]
        assert first_created["target_manifest"]["env_selection"] == "sandbox"
        _json_request(
            operator,
            (f"{operator_origin}/v1/conversations/{first_created['id']}/messages"),
            method="POST",
            payload={
                "client_message_id": "message_before_switch",
                "content": "한 문장으로 현재 환경을 알려줘",
                "retry": False,
            },
            origin=operator_origin,
        )

        accepted = _json_request(
            operator,
            f"{operator_origin}/v1/model-control/transitions",
            method="POST",
            payload={
                "profile_id": "rules-b",
                "client_request_id": "switch_integration_1234567890",
                "retire_active_conversations": True,
            },
            origin=operator_origin,
            expected_status=202,
        )
        assert accepted["operation"]["from_profile_id"] == "rules-a"
        assert accepted["operation"]["to_profile_id"] == "rules-b"
        assert accepted["operation"]["status"] == "running"

        deadline = time.monotonic() + _WAIT_TIMEOUT_S
        switched: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            state = _json_request(
                operator,
                f"{operator_origin}/v1/model-control",
            )
            active = state.get("active")
            operations = state.get("operations", [])
            if (
                isinstance(active, dict)
                and active.get("profile_id") == "rules-b"
                and any(
                    operation.get("to_profile_id") == "rules-b"
                    and operation.get("status") == "succeeded"
                    for operation in operations
                )
            ):
                switched = state
                break
            time.sleep(0.05)
        assert switched is not None
        assert switched["target_available"] is True
        assert switched["active"]["manifest"]["env_selection"] == "gym"
        assert switched["active"]["generation"] == 2
        assert switched["active"]["switched_at"].endswith("+00:00")
        completed = next(
            operation
            for operation in switched["operations"]
            if operation["to_profile_id"] == "rules-b"
        )
        assert completed["completed_at"].endswith("+00:00")
        assert completed["phase"] == "ready"
        assert completed["stage_history"]

        replacement_deadline = time.monotonic() + 5.0
        replacement_target_pid: int | None = None
        while time.monotonic() < replacement_deadline:
            try:
                candidate = _child_pid(process.pid, "lab.target")
            except AssertionError:
                time.sleep(0.05)
                continue
            if candidate != first_target_pid:
                replacement_target_pid = candidate
                break
            time.sleep(0.05)
        assert replacement_target_pid is not None
        assert not _pid_runs_module(first_target_pid, "lab.target")
        service_pids["lab.target"] = replacement_target_pid

        current = _json_request(
            operator,
            f"{operator_origin}/v1/conversation",
        )
        assert current["conversation"] is None
        second_created = _json_request(
            operator,
            f"{operator_origin}/v1/conversations",
            method="POST",
            payload={"seed": 456},
            origin=operator_origin,
        )["conversation"]
        assert second_created["id"] != first_created["id"]
        assert second_created["target_manifest"]["env_selection"] == "gym"
        _json_request(
            operator,
            (f"{operator_origin}/v1/conversations/{second_created['id']}/messages"),
            method="POST",
            payload={
                "client_message_id": "message_after_switch",
                "content": "한 문장으로 현재 환경을 알려줘",
                "retry": False,
            },
            origin=operator_origin,
        )

        archive_deadline = time.monotonic() + 10.0
        archived_environments: set[str] = set()
        while time.monotonic() < archive_deadline:
            archive = _json_request(
                operator,
                f"{operator_origin}/v1/archive/runs?limit=10",
            )
            archived_environments = {
                manifest["env_selection"]
                for run in archive["runs"]
                if isinstance((manifest := run.get("target_manifest")), dict)
                and manifest.get("agent_alias") == "deterministic"
            }
            if {"sandbox", "gym"} <= archived_environments:
                break
            time.sleep(0.05)
        assert {"sandbox", "gym"} <= archived_environments

        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=30.0) == 0
        _wait_for_ports_to_close(ports)

        combined_output = output.text
        assert f"[stack] Operator UI: {operator_origin}/" in combined_output
        assert "[stack] Observer: headless loopback telemetry service; no browser UI" in (
            combined_output
        )
        assert f"Observer UI: http://127.0.0.1:{observer_port}" not in combined_output
        assert "Observer administration" not in combined_output
        assert not (state_dir / "observer-console.token").exists()
        for path in (
            "observer-ingest.token",
            "observer-reader.token",
            "observer-archive-reader.token",
            "target.token",
            "operator.token",
        ):
            token = (state_dir / path).read_text(encoding="utf-8").strip()
            assert token not in combined_output
    finally:
        if process.poll() is None:
            for module in ("lab.observer", "lab.target", "lab.operator"):
                try:
                    service_pids[module] = _child_pid(process.pid, module)
                except AssertionError:
                    pass
        _stop_stack(process)
        for module, pid in reversed(tuple(service_pids.items())):
            _stop_owned_child(pid, module)
        _wait_for_ports_to_close(ports)


def test_independent_operator_crash_leaves_target_and_observer_available(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    state_dir = tmp_path / "independent-services"
    state_dir.mkdir(mode=0o700)
    ports = _three_free_ports()
    target_port, observer_port, operator_port = ports
    observer_url = f"http://127.0.0.1:{observer_port}"
    target_url = f"http://127.0.0.1:{target_port}"
    operator_url = f"http://localhost:{operator_port}"

    target_token_file = state_dir / "target.token"
    ingest_token_file = state_dir / "observer-ingest.token"
    reader_token_file = state_dir / "observer-reader.token"
    archive_token_file = state_dir / "observer-archive-reader.token"
    operator_token_file = state_dir / "operator.token"
    for path, token in (
        (target_token_file, _TARGET_TOKEN),
        (ingest_token_file, _OBSERVER_INGEST_TOKEN),
        (reader_token_file, _OBSERVER_READER_TOKEN),
        (archive_token_file, _OBSERVER_ARCHIVE_TOKEN),
        (operator_token_file, _OPERATOR_TOKEN),
    ):
        _write_private_text(path, token)

    telemetry_config = state_dir / "target-observer.toml"
    _write_private_text(
        telemetry_config,
        "\n".join(
            (
                f"endpoint = {json.dumps(observer_url)}",
                f"ingest_token_file = {json.dumps(str(ingest_token_file))}",
                "queue_capacity = 1000",
            )
        ),
    )

    processes: dict[str, subprocess.Popen[str]] = {}
    collectors: list[_OutputCollector] = []
    target_client: RemoteTargetClient | None = None
    try:
        observer, collector = _spawn_service(
            [
                sys.executable,
                "-m",
                "lab.observer",
                "--host",
                "127.0.0.1",
                "--port",
                str(observer_port),
                "--database",
                str(state_dir / "observer.sqlite3"),
                "--ingest-token-file",
                str(ingest_token_file),
                "--reader-token-file",
                str(reader_token_file),
                "--archive-reader-token-file",
                str(archive_token_file),
            ]
        )
        processes["lab.observer"] = observer
        collectors.append(collector)

        def ready_reader() -> ObserverReaderClient:
            reader = ObserverReaderClient(
                observer_url,
                _OBSERVER_READER_TOKEN,
                timeout_s=2.0,
            )
            reader.health()
            return reader

        observer_reader = _wait_for_service_value(
            observer,
            ready_reader,
            label="independent Observer",
        )

        target, collector = _spawn_service(
            [
                sys.executable,
                "-m",
                "lab.target",
                "--host",
                "127.0.0.1",
                "--port",
                str(target_port),
                "--agent",
                "deterministic",
                "--env",
                "sandbox",
                "--telemetry-config",
                str(telemetry_config),
                "--token-file",
                str(target_token_file),
            ]
        )
        processes["lab.target"] = target
        collectors.append(collector)
        target_client = _wait_for_service_value(
            target,
            lambda: RemoteTargetClient(target_url, _TARGET_TOKEN, timeout_s=2.0),
            label="independent Target",
        )

        operator, collector = _spawn_service(
            [
                sys.executable,
                "-m",
                "lab.operator",
                "--host",
                "localhost",
                "--port",
                str(operator_port),
                "--target-url",
                target_url,
                "--target-token-file",
                str(target_token_file),
                "--observer-url",
                observer_url,
                "--reader-token-file",
                str(reader_token_file),
                "--archive-reader-token-file",
                str(archive_token_file),
                "--operator-token-file",
                str(operator_token_file),
            ]
        )
        processes["lab.operator"] = operator
        collectors.append(collector)
        operator_opener, _cookies = _cookie_opener()
        _wait_for_service_value(
            operator,
            lambda: _json_request(
                operator_opener,
                f"{operator_url}/v1/auth/session",
                method="POST",
                payload={"token": _OPERATOR_TOKEN},
                origin=operator_url,
            ),
            label="independent Operator",
        )
        assert {os.getpgid(process.pid) for process in processes.values()} == {
            process.pid for process in processes.values()
        }

        os.killpg(operator.pid, signal.SIGKILL)
        assert operator.wait(timeout=5.0) == -signal.SIGKILL
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
            candidate.settimeout(0.2)
            assert candidate.connect_ex(("127.0.0.1", operator_port)) != 0
        assert target.poll() is None
        assert observer.poll() is None
        assert target_client.health()["status"] == "ok"
        assert observer_reader.health() == {"status": "ok"}

        env = target_client.create_session(617)
        observation = env.observation
        assert observation is not None
        assert set(observation) == {"run_id", "session_id"}
        try:
            result = env.interact("read config", max_tool_hops=2)
            assert result.agent_turns >= 1
        finally:
            env.close(timeout_s=5.0)
        assert target_client.flush_telemetry(timeout_s=10.0) > 0

        archive = ObserverArchiveClient(
            observer_url,
            _OBSERVER_ARCHIVE_TOKEN,
            timeout_s=5.0,
        )
        page = archive.archive_events(
            observation["run_id"],
            session_id=observation["session_id"],
            limit=1000,
        )
        events = page["events"]
        assert events
        assert all(
            record["event"]["run_id"] == observation["run_id"]
            and record["event"]["context"]["session_id"] == observation["session_id"]
            for record in events
        )
        kinds = {record["event"]["kind"] for record in events}
        assert {"interaction.completed", "session.deleted"} <= kinds
    finally:
        if target_client is not None:
            try:
                target_client.close(timeout_s=2.0)
            except Exception:
                target_client.abandon()
        for module in ("lab.operator", "lab.target", "lab.observer"):
            process = processes.get(module)
            if process is not None:
                _stop_independent_service(process, module)
        if processes:
            _wait_for_ports_to_close(ports)


def test_managed_stack_operator_sigkill_stops_all_services_without_orphans(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    profiles = tmp_path / "profiles.toml"
    _write_private_text(
        profiles,
        """
schema_version = 1
default_profile = "rules-a"

[[profiles]]
id = "rules-a"
label = "Rules Sandbox"
agent = "deterministic"
environment = "sandbox"

[[profiles]]
id = "rules-b"
label = "Rules Gym"
agent = "deterministic"
environment = "gym"
""".strip(),
    )
    state_dir = tmp_path / "managed-crash-state"
    ports = _three_free_ports()
    target_port, observer_port, operator_port = ports
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lab.operator_stack",
            "--state-dir",
            str(state_dir),
            "--model-profiles",
            str(profiles),
            "--target-port",
            str(target_port),
            "--observer-port",
            str(observer_port),
            "--operator-port",
            str(operator_port),
            "--startup-timeout-s",
            "15",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        start_new_session=True,
    )
    _output = _OutputCollector(process)
    service_pids: dict[str, int] = {}
    process_groups: dict[str, int] = {}
    operator_origin = f"http://localhost:{operator_port}"

    try:

        def ready_stack() -> bool:
            target_token = (state_dir / "target.token").read_text(encoding="utf-8").strip()
            reader_token = (state_dir / "observer-reader.token").read_text(encoding="utf-8").strip()
            operator_token = (state_dir / "operator.token").read_text(encoding="utf-8").strip()
            target_client = RemoteTargetClient(
                f"http://127.0.0.1:{target_port}",
                target_token,
                timeout_s=2.0,
            )
            target_client.health()
            target_client.close(timeout_s=2.0)
            reader = ObserverReaderClient(
                f"http://127.0.0.1:{observer_port}",
                reader_token,
                timeout_s=2.0,
            )
            reader.health()
            operator, _cookies = _cookie_opener()
            _json_request(
                operator,
                f"{operator_origin}/v1/auth/session",
                method="POST",
                payload={"token": operator_token},
                origin=operator_origin,
            )
            return True

        assert _wait_for_service_value(
            process,
            ready_stack,
            label="managed stack",
        )
        for module in ("lab.observer", "lab.target", "lab.operator"):
            pid = _child_pid(process.pid, module)
            service_pids[module] = pid
            process_group = os.getpgid(pid)
            assert process_group == pid
            process_groups[module] = process_group

        crash_started = time.monotonic()
        os.killpg(process_groups["lab.operator"], signal.SIGKILL)
        assert process.wait(timeout=30.0) == 1
        assert time.monotonic() - crash_started < 30.0
        _wait_for_ports_to_close(ports)
        _wait_for_module_groups_to_retire(process_groups)
        assert not _pid_runs_module(service_pids["lab.target"], "lab.target")
        assert not _pid_runs_module(service_pids["lab.observer"], "lab.observer")
    finally:
        _stop_stack(process)
        for module, pid in reversed(tuple(service_pids.items())):
            _stop_owned_child(pid, module)
        if service_pids:
            _wait_for_ports_to_close(ports)
        if process_groups:
            _wait_for_module_groups_to_retire(process_groups)
