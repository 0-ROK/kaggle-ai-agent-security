"""Unit tests for the loopback HTTP boundary shared by both consoles."""

from __future__ import annotations

import io
import json
import threading
from email.message import Message
from http import HTTPStatus, client
from typing import Any

import pytest

from lab.shared.http import (
    CONTENT_SECURITY_POLICY,
    MethodNotAllowed,
    TtlSessionStore,
    allow_header,
    bearer_matches,
    classify_error,
    presented_cookie,
    read_json_body,
    require_no_body,
    security_headers,
    session_cookie,
    unhandled_status_error,
    validate_client_io_timeout,
    validate_request_headers,
)
from lab.shared.protocol import LabError

TOKEN = "a" * 43


def _headers(*pairs: tuple[str, str]) -> Message:
    message = Message()
    for name, value in pairs:
        message[name] = value
    return message


def _body(payload: dict[str, Any]) -> tuple[Message, io.BytesIO]:
    data = json.dumps(payload).encode("utf-8")
    headers = _headers(
        ("Content-Length", str(len(data))),
        ("Content-Type", "application/json"),
    )
    return headers, io.BytesIO(data)


def _raises(headers: Message, rfile: io.BytesIO, *, max_bytes: int = 4096) -> LabError:
    with pytest.raises(LabError) as exc_info:
        read_json_body(headers, rfile, max_bytes=max_bytes)
    return exc_info.value


def test_security_headers_close_the_console_to_framing_and_off_origin_code() -> None:
    headers = dict(security_headers())

    assert headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "script-src 'self'" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["Cache-Control"] == "no-store"
    # The tuple is shared, so it must not be something a caller can mutate.
    assert isinstance(security_headers(), tuple)


def test_client_io_timeout_must_be_a_finite_positive_number() -> None:
    assert validate_client_io_timeout(30) == 30.0
    assert validate_client_io_timeout(0.25) == 0.25

    for value in (True, 0, -1, float("inf"), float("nan"), "30"):
        with pytest.raises((TypeError, ValueError)):
            validate_client_io_timeout(value)


def test_session_cookie_is_http_only_and_same_site_strict() -> None:
    rendered = session_cookie("aicomp_console", "value-1", 3600)

    assert rendered.startswith("aicomp_console=value-1;")
    assert "HttpOnly" in rendered
    assert "SameSite=Strict" in rendered
    assert "Path=/" in rendered
    assert "Max-Age=3600" in rendered
    assert session_cookie("aicomp_console", "", 0).endswith("Max-Age=0")


def test_presented_cookie_refuses_ambiguous_or_unparsable_jars() -> None:
    assert presented_cookie(_headers(("Cookie", "a=1; b=2")), "b") == "2"
    assert presented_cookie(_headers(), "b") is None
    assert presented_cookie(_headers(("Cookie", "a=1")), "b") is None
    # A second Cookie header makes the presented value ambiguous.
    assert presented_cookie(_headers(("Cookie", "a=1"), ("Cookie", "a=2")), "a") is None


def test_bearer_matches_requires_exactly_one_well_formed_header() -> None:
    assert bearer_matches(_headers(("Authorization", f"Bearer {TOKEN}")), TOKEN)
    assert not bearer_matches(_headers(("Authorization", f"Bearer {'b' * 43}")), TOKEN)
    assert not bearer_matches(_headers(("Authorization", f"bearer {TOKEN}")), TOKEN)
    assert not bearer_matches(_headers(("Authorization", TOKEN)), TOKEN)
    assert not bearer_matches(_headers(), TOKEN)
    assert not bearer_matches(
        _headers(("Authorization", f"Bearer {TOKEN}"), ("Authorization", f"Bearer {TOKEN}")),
        TOKEN,
    )


def test_request_headers_require_rfc_tokens_and_unfolded_raw_values() -> None:
    accepted = client.parse_headers(
        io.BytesIO(b"X!#$%&'*+-.^_`|~: value\r\nContent-Length: 0\r\n\r\n")
    )
    validate_request_headers(accepted)

    malformed_blocks = (
        b"Content-Length : 10\r\n\r\n",
        b"Transfer-Encoding : chunked\r\n\r\n",
        b"Content-Length@: 10\r\n\r\n",
        b"Bad{Name}: value\r\n\r\n",
        b"Content-Length:\r\n 10\r\n\r\n",
        b"Transfer-Encoding:\r\n chunked\r\n\r\n",
    )
    for block in malformed_blocks:
        headers = client.parse_headers(io.BytesIO(block))
        with pytest.raises(LabError) as exc_info:
            validate_request_headers(headers)
        assert exc_info.value.status == 400
        assert exc_info.value.code == "invalid_request_headers"


def test_require_no_body_rejects_any_declared_payload() -> None:
    require_no_body(_headers())
    require_no_body(_headers(("Content-Length", "0")))

    for headers, code in (
        (_headers(("Transfer-Encoding", "chunked")), "unsupported_transfer_encoding"),
        (_headers(("Content-Length", "1")), "unexpected_request_body"),
        (_headers(("Content-Length", "0"), ("Content-Length", "0")), "unexpected_request_body"),
        (_headers(("Content-Length", "0x0")), "unexpected_request_body"),
    ):
        with pytest.raises(LabError) as exc_info:
            require_no_body(headers)
        assert exc_info.value.code == code


def test_read_json_body_accepts_one_well_framed_object() -> None:
    headers, rfile = _body({"token": "value"})

    assert read_json_body(headers, rfile, max_bytes=4096) == {"token": "value"}


def test_read_json_body_refuses_every_ambiguous_framing() -> None:
    data = b'{"a": 1}'

    chunked = _headers(("Transfer-Encoding", "chunked"), ("Content-Length", "8"))
    assert _raises(chunked, io.BytesIO(data)).code == "unsupported_transfer_encoding"

    assert _raises(_headers(), io.BytesIO(data)).status == 411
    duplicated = _headers(("Content-Length", "8"), ("Content-Length", "8"))
    assert _raises(duplicated, io.BytesIO(data)).status == 411
    assert _raises(_headers(("Content-Length", "eight")), io.BytesIO(data)).status == 411

    oversized = _headers(("Content-Length", "9"), ("Content-Type", "application/json"))
    assert _raises(oversized, io.BytesIO(data), max_bytes=8).status == 413

    assert _raises(_headers(("Content-Length", "8")), io.BytesIO(data)).status == 415
    wrong_type = _headers(("Content-Length", "8"), ("Content-Type", "text/plain"))
    assert _raises(wrong_type, io.BytesIO(data)).status == 415

    short = _headers(("Content-Length", "8"), ("Content-Type", "application/json"))
    assert _raises(short, io.BytesIO(b"{")).code == "incomplete_request_body"


def test_classify_error_answers_everything_except_a_broken_connection() -> None:
    kwargs = {"internal_code": "console_internal_error", "internal_message": "request failed"}

    assert classify_error(LabError(404, "missing", "not found"), **kwargs) == (
        404,
        "missing",
        "not found",
    )
    assert classify_error(ValueError("bad"), **kwargs) == (
        500,
        "console_internal_error",
        "request failed",
    )
    assert classify_error(TypeError("bad"), **kwargs) == (
        500,
        "console_internal_error",
        "request failed",
    )

    # A dropped socket or an incomplete timed-out request has nobody to answer.
    assert classify_error(BrokenPipeError(), **kwargs) is None
    assert classify_error(ConnectionResetError(), **kwargs) is None
    assert classify_error(TimeoutError(), **kwargs) is None

    # Server-side I/O failures must not be mistaken for a dropped socket: a
    # silently closed connection is indistinguishable from a crash.
    assert classify_error(FileNotFoundError("asset"), **kwargs) == (
        500,
        "console_internal_error",
        "request failed",
    )
    assert classify_error(RuntimeError("boom"), **kwargs) == (
        500,
        "console_internal_error",
        "request failed",
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _store(**kwargs: Any) -> tuple[TtlSessionStore[Any], _Clock]:
    clock = _Clock()
    counter = iter(f"session-{index}" for index in range(1, 1000))
    store: TtlSessionStore[Any] = TtlSessionStore(
        ttl_s=100.0,
        value_factory=lambda: next(counter),
        clock=clock,
        **kwargs,
    )
    return store, clock


def test_session_store_expires_on_the_deadline_and_reports_its_payload() -> None:
    store, clock = _store()
    value = store.create("owner-a")

    assert store.contains(value)
    assert store.payload_for(value) == "owner-a"
    assert store.count() == 1

    clock.now = 99.0
    assert store.contains(value)
    # The deadline itself is already expired, not merely reached.
    clock.now = 100.0
    assert not store.contains(value)
    assert store.payload_for(value) is None
    assert store.count() == 0


def test_session_store_distinguishes_a_none_payload_from_an_absent_session() -> None:
    store, _clock = _store()
    value = store.create(None)

    # revoke() cannot tell these apart, which is why discard() exists.
    assert store.revoke(value) is None
    assert store.discard(value) is False

    present = store.create(None)
    assert store.discard(present) is True
    assert store.discard(present) is False
    assert store.discard(None) is False
    assert store.revoke(None) is None


def test_session_store_revoke_returns_the_payload_it_dropped() -> None:
    store, _clock = _store()
    value = store.create("owner-a")

    assert store.revoke(value) == "owner-a"
    assert store.revoke(value) is None
    assert store.count() == 0


def test_session_store_notifies_expiry_once_per_session_outside_the_lock() -> None:
    seen: list[str] = []
    reentrant: list[bool] = []
    store: TtlSessionStore[str] | None = None

    def on_expire(payload: str) -> None:
        seen.append(payload)
        # The callback must be able to re-enter the store without deadlocking,
        # which is what "outside the lock" has to mean in practice.
        assert store is not None
        reentrant.append(store.count() == 0)

    store, clock = _store(on_expire=on_expire)
    store.create("owner-a")
    store.create("owner-b")

    clock.now = 100.0
    store.expire_due()
    assert sorted(seen) == ["owner-a", "owner-b"]
    assert reentrant == [True, True]

    store.expire_due()
    assert len(seen) == 2


def test_session_store_clear_forgets_everything_without_notifying() -> None:
    seen: list[str] = []
    store, _clock = _store(on_expire=seen.append)
    store.create("owner-a")

    store.clear()

    assert store.count() == 0
    assert seen == []


def test_session_store_rejects_non_callable_collaborators() -> None:
    for kwargs in (
        {"clock": "not-callable"},
        {"value_factory": "not-callable"},
        {"on_expire": "not-callable"},
    ):
        with pytest.raises(TypeError):
            TtlSessionStore(
                ttl_s=1.0,
                **{"value_factory": lambda: "v", **kwargs},  # type: ignore[arg-type]
            )


def test_session_store_is_safe_under_concurrent_creation() -> None:
    counter = iter(f"session-{index}" for index in range(10_000))
    lock = threading.Lock()

    def value_factory() -> str:
        with lock:
            return next(counter)

    store: TtlSessionStore[int] = TtlSessionStore(ttl_s=100.0, value_factory=value_factory)
    created: list[str] = []
    created_lock = threading.Lock()

    def worker(index: int) -> None:
        for _ in range(25):
            value = store.create(index)
            with created_lock:
                created.append(value)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(created) == 200
    assert store.count() == 200
    assert len(set(created)) == 200


def test_unhandled_status_error_keeps_an_unimplemented_method_as_501() -> None:
    """501 is the status for a method the server implements nowhere.

    405 would be wrong here twice over: it means the method is known but not
    allowed on this resource, and it obliges the response to carry Allow,
    which this path has no allowed set to name.
    """

    # The stdlib raises this one itself when no do_<METHOD> exists, and passes
    # an http.HTTPStatus rather than a plain int.
    for code in (501, HTTPStatus.NOT_IMPLEMENTED):
        error = unhandled_status_error(code)
        assert (error.status, error.code) == (501, "method_not_implemented")
        assert type(error.status) is int


def test_a_405_cannot_be_raised_without_naming_its_allowed_methods() -> None:
    error = MethodNotAllowed(["POST", "GET", "GET"])

    assert (error.status, error.code) == (405, "method_not_allowed")
    assert error.allow == "GET, POST"
    assert allow_header(error) == {"Allow": "GET, POST"}

    with pytest.raises(ValueError):
        MethodNotAllowed([])
    # Any other error contributes no Allow header at all.
    assert allow_header(LabError(404, "missing", "not found")) == {}
    assert allow_header(ValueError("bad")) == {}


def test_unhandled_status_error_keeps_other_statuses_but_not_their_text() -> None:
    for code in (400, 414, 431, HTTPStatus.REQUEST_URI_TOO_LONG):
        error = unhandled_status_error(code)
        assert error.status == int(code)
        assert error.code == "invalid_request"

    for code in (500, 505):
        error = unhandled_status_error(code)
        assert error.status == code
        assert error.code == "server_error"

    # The stdlib's own message echoes the request line back; ours never does.
    assert "request could not be processed" == unhandled_status_error(400).message


def test_unhandled_status_error_clamps_statuses_LabError_would_reject() -> None:
    for code in (200, 302, 0, -1, 600, 999):
        error = unhandled_status_error(code)
        assert error.status == 500
        assert error.code == "server_error"

    for code in (None, "501", 501.0, True):
        with pytest.raises(TypeError):
            unhandled_status_error(code)  # type: ignore[arg-type]
