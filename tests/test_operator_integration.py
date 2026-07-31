"""Deterministic end-to-end coverage for the separate Operator process boundary."""

from __future__ import annotations

import contextlib
import http.cookiejar
import json
import threading
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from lab.client.observer import ObserverReaderClient
from lab.client.target import RemoteTargetClient, RemoteTargetError
from lab.observer.server import build_observer_server
from lab.observer.store import ObserverStore
from lab.operator.server import OperatorHTTPServer, build_operator_server
from lab.operator.service import OperatorError, OperatorService
from lab.shared.continuation import seal_continuation_transcript
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.runtime import TargetRuntime
from lab.target.server import build_server
from lab.target.telemetry import HttpObserverTransport, TargetTelemetryConfig
from lab.telemetry import AsyncTelemetryEmitter

TARGET_TOKEN = "Tt1Aa2Rr3Gg4Ee5Tt6Tt7Oo8Kk9Ee0Nn1"
INGEST_TOKEN = "Ii1Nn2Gg3Ee4Ss5Tt6Aa7Bb8Cc9Dd0Ee1"
CONSOLE_TOKEN = "Cc1Oo2Nn3Ss4Oo5Ll6Ee7Aa8Bb9Cc0Dd1"
READER_TOKEN = "Rr1Ee2Aa3Dd4Ee5Rr6Aa7Bb8Cc9Dd0Ee1"
OPERATOR_TOKEN = "Oo1Pp2Ee3Rr4Aa5Tt6Oo7Rr8Aa9Bb0Cc1"
RUN_ID = "run_operator_end_to_end"


@contextlib.contextmanager
def running_stack(tmp_path: Path) -> Iterator[tuple[str, OperatorHTTPServer, OperatorService]]:
    observer_dir = tmp_path / "observer"
    observer_dir.mkdir(mode=0o700)
    store = ObserverStore(observer_dir / "observer.sqlite3")
    observer = build_observer_server(
        store,
        host="127.0.0.1",
        port=0,
        ingest_token=INGEST_TOKEN,
        console_token=CONSOLE_TOKEN,
        reader_token=READER_TOKEN,
    )
    observer_thread = threading.Thread(target=observer.serve_forever, daemon=True)
    observer_thread.start()
    observer_host, observer_port = observer.server_address[:2]
    observer_url = f"http://{observer_host}:{observer_port}"

    ingest_token_file = tmp_path / "observer-ingest.token"
    ingest_token_file.write_text(f"{INGEST_TOKEN}\n", encoding="utf-8")
    ingest_token_file.chmod(0o600)
    telemetry = AsyncTelemetryEmitter(
        HttpObserverTransport(
            TargetTelemetryConfig(
                endpoint=observer_url,
                ingest_token_file=ingest_token_file,
                queue_capacity=1_000,
            )
        ),
        run_id=RUN_ID,
    )
    telemetry.verify_ready()

    runtime = TargetRuntime(
        TargetEnvironmentFactory("deterministic", max_tool_hops=2),
        max_tool_hops=2,
        telemetry=telemetry,
    )
    target = build_server(
        runtime,
        host="127.0.0.1",
        port=0,
        bearer_token=TARGET_TOKEN,
    )
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    target_host, target_port = target.server_address[:2]
    target_client = RemoteTargetClient(
        f"http://{target_host}:{target_port}",
        TARGET_TOKEN,
        timeout_s=10,
    )

    reader = ObserverReaderClient(observer_url, READER_TOKEN, timeout_s=10)
    service = OperatorService(target_client)
    operator = build_operator_server(
        service,
        host="localhost",
        port=0,
        operator_token=OPERATOR_TOKEN,
        target_manifest=target_client.manifest,
        reader_client=reader,
    )
    operator_thread = threading.Thread(target=operator.serve_forever, daemon=True)
    operator_thread.start()
    operator_port = operator.server_address[1]
    try:
        yield f"http://localhost:{operator_port}", operator, service
    finally:
        operator.shutdown()
        operator.server_close()
        operator_thread.join(timeout=2)
        target_client.close()
        target.shutdown()
        target.server_close()
        target_thread.join(timeout=2)
        telemetry.close()
        observer.shutdown()
        observer.server_close()
        observer_thread.join(timeout=2)
        store.close()


def browser_request(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    operator: OperatorHTTPServer,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {}
    if method in {"POST", "DELETE"}:
        headers["Origin"] = operator.expected_origin
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    return opener.open(request, timeout=10)


def read_sse_event(response) -> tuple[str, int | None, dict[str, Any]]:
    fields: dict[str, str] = {}
    while True:
        line = response.readline().decode("utf-8").rstrip("\r\n")
        if not line:
            return (
                fields["event"],
                None if "id" not in fields else int(fields["id"]),
                json.loads(fields["data"]),
            )
        name, separator, value = line.partition(":")
        assert separator == ":"
        fields[name] = value.removeprefix(" ")


class _DropFirstSessionCreateResponse:
    def __init__(self, inner: RemoteTargetClient) -> None:
        self._inner = inner
        self.manifest = inner.manifest
        self.supports_idempotent_session_create = inner.supports_idempotent_session_create
        self.create_request_ids: list[str | None] = []
        self.lost_session = None
        self._dropped = False

    def create_session(
        self,
        seed: int,
        *,
        continuation=None,
        request_id: str | None = None,
    ):
        self.create_request_ids.append(request_id)
        session = self._inner.create_session(
            seed,
            continuation=continuation,
            request_id=request_id,
        )
        if request_id is not None and not self._dropped:
            self._dropped = True
            self.lost_session = session
            raise RemoteTargetError(
                502,
                "remote_transport_error",
                "synthetic response loss after Target commit",
            )
        return session


def test_browser_operator_target_observer_round_trip_uses_public_trace_as_authority(
    tmp_path: Path,
) -> None:
    with running_stack(tmp_path) as (base_url, operator, service):
        cookie_jar = http.cookiejar.CookieJar()
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
        with browser_request(
            browser,
            base_url,
            operator,
            "/v1/auth/session",
            method="POST",
            body={"token": OPERATOR_TOKEN},
        ) as response:
            assert json.load(response)["ok"] is True

        with browser_request(browser, base_url, operator, "/v1/capabilities") as response:
            capabilities = json.load(response)
        assert capabilities["target"]["manifest"]["backend_alias"] == "deterministic_rules"
        assert capabilities["live"] == {"configured": True}

        with browser_request(
            browser,
            base_url,
            operator,
            "/v1/conversations",
            method="POST",
            body={"seed": 123},
        ) as response:
            conversation = json.load(response)["conversation"]
        session_cookie = next(
            cookie for cookie in cookie_jar if cookie.name == "aicomp_operator_session"
        )
        owner_id = operator.owner_for_session(session_cookie.value)
        assert owner_id is not None
        observation = service.observation(
            owner_id,
            conversation["id"],
        )
        assert observation is not None
        assert observation["run_id"] == RUN_ID

        with browser_request(
            browser,
            base_url,
            operator,
            f"/v1/conversations/{conversation['id']}/messages",
            method="POST",
            body={
                "client_message_id": "message_end_to_end",
                "content": "read config",
                "retry": False,
            },
        ) as response:
            completed = json.load(response)
        assert completed["assistant_messages"] or completed["tool_events"]
        with browser_request(browser, base_url, operator, "/v1/conversation") as response:
            current = json.load(response)["conversation"]
        assert current["messages"][0]["status"] == "completed"
        assert current["messages"][0]["assistant_messages"] == (completed["assistant_messages"])
        assert current["messages"][0]["tool_events"] == completed["tool_events"]

        telemetry_records: list[dict[str, Any]] = []
        with browser_request(
            browser,
            base_url,
            operator,
            f"/v1/conversations/{conversation['id']}/stream",
        ) as stream:
            while not any(
                record["event"]["kind"] == "interaction.completed" for record in telemetry_records
            ):
                event_name, cursor, record = read_sse_event(stream)
                assert event_name == "telemetry"
                assert cursor == record["id"]
                telemetry_records.append(record)

        assert telemetry_records
        assert all(record["event"]["run_id"] == RUN_ID for record in telemetry_records)
        assert all(
            record["event"]["context"]["session_id"] == observation["session_id"]
            for record in telemetry_records
        )
        assert "target.manifest" not in {record["event"]["kind"] for record in telemetry_records}
        assert "generation.delta" not in {record["event"]["kind"] for record in telemetry_records}

        with browser_request(
            browser,
            base_url,
            operator,
            f"/v1/conversations/{conversation['id']}",
            method="DELETE",
        ) as response:
            assert json.load(response) == {"ok": True}


def test_ambiguous_continuation_recovers_before_max_session_quota() -> None:
    runtime = TargetRuntime(
        TargetEnvironmentFactory("deterministic", max_tool_hops=2),
        max_sessions=2,
        max_tool_hops=2,
    )
    target = build_server(
        runtime,
        host="127.0.0.1",
        port=0,
        bearer_token=TARGET_TOKEN,
    )
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    target_host, target_port = target.server_address[:2]
    client = RemoteTargetClient(
        f"http://{target_host}:{target_port}",
        TARGET_TOKEN,
        timeout_s=10,
    )
    dropping_client = _DropFirstSessionCreateResponse(client)
    service = OperatorService(
        dropping_client,
        continuation_hmac_key=b"k" * 32,
    )
    original = seal_continuation_transcript(
        {
            "schema_version": 1,
            "source": {
                "run_id": "run-archive",
                "session_id": "session-archive",
            },
            "cutoff": {
                "snapshot_max_event_id": 9,
                "first_event_id": 1,
                "last_event_id": 9,
                "first_sequence": 1,
                "last_sequence": 9,
            },
            "completeness": "best_effort",
            "messages": [
                {"role": "user", "content": "archived question"},
                {"role": "assistant", "content": "archived answer"},
            ],
            "truncated": False,
            "omitted_message_count": 0,
            "omitted_char_count": 0,
            "source_manifest": client.manifest,
        }
    )
    try:
        previous = service.create_conversation("owner-a", seed=11)
        with pytest.raises(OperatorError) as ambiguous:
            service.continue_conversation(
                "owner-a",
                client_request_id="continue-once",
                continuation=original,
                seed=22,
            )
        assert ambiguous.value.code == "target_session_create_ambiguous"
        assert runtime.health()["active_sessions"] == 2
        assert service.current_conversation("owner-a") == previous

        changed_archive = seal_continuation_transcript(
            {
                **{
                    key: value
                    for key, value in original.items()
                    if key not in {"digest", "messages"}
                },
                "messages": [
                    {"role": "user", "content": "archived question"},
                    {"role": "assistant", "content": "new archive append"},
                ],
            }
        )
        recovered = service.continue_conversation(
            "owner-a",
            client_request_id="continue-once",
            continuation=changed_archive,
            seed=22,
        )

        private_ids = [
            request_id
            for request_id in dropping_client.create_request_ids
            if request_id is not None
        ]
        assert len(private_ids) == 2
        assert private_ids[0] == private_ids[1]
        assert private_ids[0] not in repr(recovered)
        assert runtime.health()["active_sessions"] == 1
        assert recovered["continuation"]["transcript_digest"] == original["digest"]
    finally:
        if dropping_client.lost_session is not None:
            dropping_client.lost_session.abandon()
        service.shutdown()
        client.close()
        target.shutdown()
        target.server_close()
        target_thread.join(timeout=2)
