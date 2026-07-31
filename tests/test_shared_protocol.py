"""Tests for the protocol shared by the runner and target processes."""

from __future__ import annotations

import hashlib
import os
import stat
import threading

import pytest

from lab.shared import protocol
from lab.shared.protocol import LabError


def assert_lab_error(
    exc_info: pytest.ExceptionInfo[LabError],
    *,
    status: int,
    code: str,
) -> LabError:
    error = exc_info.value
    assert error.status == status
    assert error.code == code
    assert error.message
    return error


def test_protocol_and_resource_constants_are_stable() -> None:
    assert protocol.PROTOCOL_NAME == "aicomp-target-lab"
    assert protocol.PROTOCOL_VERSION == 2
    assert protocol.MAX_REQUEST_BYTES == 16 * 1024
    assert protocol.MAX_RESPONSE_BYTES == 4 * 1024 * 1024
    assert protocol.DEFAULT_MAX_TOOL_HOPS == 8
    assert protocol.DEFAULT_MAX_SESSIONS == 2
    assert protocol.DEFAULT_MAX_SNAPSHOTS == 64
    assert protocol.DEFAULT_MAX_REQUEST_IDS == 512
    assert protocol.DEFAULT_MAX_SESSION_CREATE_REQUEST_IDS == 512
    assert protocol.DEFAULT_MAX_INTERACTIONS_PER_SESSION == 256
    assert protocol.DEFAULT_SESSION_IDLE_TTL_S == 3600.0
    assert protocol.TOKEN_ENV_VAR == "AICOMP_TARGET_TOKEN"
    assert protocol.MIN_TOKEN_CHARS == 32
    assert protocol.TOKEN_ENTROPY_BYTES == 32


def test_lab_error_has_safe_stable_envelope() -> None:
    error = LabError(409, "request_conflict", "request ID was reused")

    assert error.status == 409
    assert error.code == "request_conflict"
    assert error.message == "request ID was reused"
    assert str(error) == "request ID was reused"
    assert error.to_dict() == {
        "error": {"code": "request_conflict", "message": "request ID was reused"}
    }


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (399, "bad", "bad"),
        (600, "bad", "bad"),
        (True, "bad", "bad"),
        (400, "", "bad"),
        (400, "한글", "bad"),
        (400, "bad", ""),
    ],
)
def test_lab_error_rejects_invalid_constructor_values(
    status: int,
    code: str,
    message: str,
) -> None:
    with pytest.raises(ValueError):
        LabError(status, code, message)


def test_decode_json_object_accepts_strict_object() -> None:
    assert protocol.decode_json_object('{"text":"안녕","count":1}'.encode()) == {
        "text": "안녕",
        "count": 1,
    }


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"", "invalid_json"),
        (b"[]", "invalid_json_object"),
        (b"null", "invalid_json_object"),
        (b'{"x":1} trailing', "invalid_json"),
        (b'{"x":1,"x":2}', "duplicate_json_key"),
        (b'{"x":NaN}', "invalid_json"),
        (b"\xff", "invalid_json"),
    ],
)
def test_decode_json_object_rejects_non_strict_inputs(data: bytes, code: str) -> None:
    with pytest.raises(LabError) as exc_info:
        protocol.decode_json_object(data)

    assert_lab_error(exc_info, status=400, code=code)


def test_decode_json_object_enforces_request_limit() -> None:
    with pytest.raises(LabError) as exc_info:
        protocol.decode_json_object(b'{"data":"123"}', max_bytes=4)

    assert_lab_error(exc_info, status=413, code="request_too_large")


def test_json_helpers_reject_programmer_errors() -> None:
    with pytest.raises(TypeError):
        protocol.decode_json_object(bytearray(b"{}"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        protocol.decode_json_object(b"{}", max_bytes=0)
    with pytest.raises(ValueError):
        protocol.encode_json_object({}, max_bytes=0)


def test_validate_exact_fields_accepts_only_declared_fields() -> None:
    body = {"required": 1, "optional": 2}

    assert (
        protocol.validate_exact_fields(
            body,
            required=("required",),
            optional=("optional",),
            name="body",
        )
        is body
    )


def test_validate_exact_fields_reports_sorted_missing_and_unknown_fields() -> None:
    with pytest.raises(LabError) as missing_info:
        protocol.validate_exact_fields({}, required=("z", "a"), name="body")
    missing = assert_lab_error(missing_info, status=400, code="missing_fields")
    assert missing.message.endswith("a, z")

    with pytest.raises(LabError) as unknown_info:
        protocol.validate_exact_fields({"z": 1, "a": 2}, name="body")
    unknown = assert_lab_error(unknown_info, status=400, code="unknown_fields")
    assert unknown.message.endswith("a, z")


@pytest.mark.parametrize(
    ("required", "optional"),
    [
        (("x", "x"), ()),
        ((), ("x", "x")),
        (("x",), ("x",)),
        (("",), ()),
        ((1,), ()),
    ],
)
def test_validate_exact_fields_rejects_invalid_schema(
    required: tuple[object, ...],
    optional: tuple[object, ...],
) -> None:
    with pytest.raises(ValueError):
        protocol.validate_exact_fields(
            {},
            required=required,  # type: ignore[arg-type]
            optional=optional,  # type: ignore[arg-type]
        )


def test_require_field_uses_exact_json_types() -> None:
    assert protocol.require_field({"count": 3}, "count", int) == 3
    assert protocol.require_field({"value": None}, "value", str, allow_none=True) is None

    with pytest.raises(LabError) as bool_info:
        protocol.require_field({"count": True}, "count", int)
    assert_lab_error(bool_info, status=400, code="invalid_field_type")

    with pytest.raises(LabError) as missing_info:
        protocol.require_field({}, "count", int)
    assert_lab_error(missing_info, status=400, code="missing_fields")


def test_payload_sha256_is_canonical_and_known() -> None:
    first = {"b": [2, 1], "a": "한글"}
    second = {"a": "한글", "b": [2, 1]}
    expected_bytes = '{"a":"한글","b":[2,1]}'.encode()

    assert protocol.canonical_json_bytes(first) == expected_bytes
    assert protocol.payload_sha256(first) == protocol.payload_sha256(second)
    assert protocol.payload_sha256(first) == hashlib.sha256(expected_bytes).hexdigest()


def test_json_encoding_rejects_invalid_or_oversized_response() -> None:
    assert protocol.encode_json_object({"ok": True}) == b'{"ok":true}'

    with pytest.raises(LabError) as invalid_info:
        protocol.canonical_json_bytes({"bad": float("nan")})
    assert_lab_error(invalid_info, status=400, code="invalid_json_value")

    with pytest.raises(LabError) as scalar_info:
        protocol.encode_json_object(["not", "an", "object"])
    assert_lab_error(scalar_info, status=400, code="invalid_json_object")

    with pytest.raises(LabError) as size_info:
        protocol.encode_json_object({"text": "long"}, max_bytes=4)
    assert_lab_error(size_info, status=500, code="response_too_large")


@pytest.mark.parametrize(
    "host",
    ["localhost", "LOCALHOST", "127.0.0.1", "127.255.255.254", "::1", "[::1]"],
)
def test_loopback_hosts_are_accepted(host: str) -> None:
    assert protocol.is_loopback_host(host)
    assert protocol.require_loopback_host(host) == host


@pytest.mark.parametrize(
    "host",
    ["", " localhost", "localhost.", "0.0.0.0", "::", "192.168.1.2", "example.test"],
)
def test_non_loopback_hosts_are_rejected(host: str) -> None:
    assert not protocol.is_loopback_host(host)
    with pytest.raises(LabError) as exc_info:
        protocol.require_loopback_host(host)
    assert_lab_error(exc_info, status=400, code="non_loopback_bind")


def test_validate_token_and_constant_time_comparison() -> None:
    token = "abcdefghijklmnopqrstuvwxyzABCDE1234567890-_"

    assert protocol.validate_token(token) == token
    assert protocol.token_matches(token, token)
    assert not protocol.token_matches(token, f"{token}x")
    assert not protocol.token_matches(token, None)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "short",
        "a" * protocol.MIN_TOKEN_CHARS,
        f"{'abcdefgh' * 4}\n",
        "abcdefgh" * 4 + ":",
    ],
)
def test_validate_token_rejects_empty_short_or_weak_tokens(token: str) -> None:
    with pytest.raises(LabError) as exc_info:
        protocol.validate_token(token)
    assert_lab_error(exc_info, status=500, code="weak_token")


def test_resolve_token_uses_environment_when_no_file_is_explicit() -> None:
    token = "abcdefghijklmnopqrstuvwxyzABCDE1234567890-_"

    assert protocol.resolve_token(environ={protocol.TOKEN_ENV_VAR: token}) == token


def test_resolve_token_prefers_an_explicit_file_over_environment(tmp_path) -> None:
    token_file = tmp_path / "token"
    file_token = "abcdefghijklmnopqrstuvwxyzABCDE1234567890-_"
    token_file.write_text(f"{file_token}\n")
    token_file.chmod(0o600)

    assert (
        protocol.resolve_token(
            token_file,
            environ={protocol.TOKEN_ENV_VAR: "stale-invalid-token"},
        )
        == file_token
    )


def test_resolve_token_does_not_hide_invalid_environment_value() -> None:
    with pytest.raises(LabError) as exc_info:
        protocol.resolve_token(environ={protocol.TOKEN_ENV_VAR: ""})
    assert_lab_error(exc_info, status=500, code="weak_token")


def test_resolve_token_reads_only_a_protected_single_line_file(tmp_path) -> None:
    token = "abcdefghijklmnopqrstuvwxyzABCDE1234567890-_"
    token_file = tmp_path / "token"
    token_file.write_text(f"{token}\n")
    token_file.chmod(0o600)

    assert protocol.resolve_token(token_file, environ={}) == token

    token_file.chmod(0o640)
    with pytest.raises(LabError) as mode_info:
        protocol.resolve_token(token_file, environ={})
    assert_lab_error(mode_info, status=500, code="token_file_unsafe")

    token_file.chmod(0o600)
    token_file.write_text(f"{token}\n{token}\n")
    with pytest.raises(LabError) as lines_info:
        protocol.resolve_token(token_file, environ={})
    assert_lab_error(lines_info, status=500, code="token_file_unsafe")


def test_resolve_token_rejects_missing_file_and_missing_configuration(tmp_path) -> None:
    with pytest.raises(LabError) as file_info:
        protocol.resolve_token(tmp_path / "missing", environ={})
    assert_lab_error(file_info, status=500, code="token_file_unavailable")

    with pytest.raises(LabError) as missing_info:
        protocol.resolve_token(environ={})
    assert_lab_error(missing_info, status=500, code="token_missing")


def test_resolve_token_rejects_symlink(tmp_path) -> None:
    target = tmp_path / "target"
    target.write_text("abcdefghijklmnopqrstuvwxyzABCDE1234567890-_\n")
    target.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(target)

    with pytest.raises(LabError) as exc_info:
        protocol.resolve_token(link, environ={})
    assert exc_info.value.code in {"token_file_unavailable", "token_file_unsafe"}


def test_resolve_token_rejects_fifo_without_waiting_for_a_writer(tmp_path) -> None:
    token_pipe = tmp_path / "token.pipe"
    os.mkfifo(token_pipe, mode=0o600)
    errors: list[LabError] = []

    def resolve() -> None:
        try:
            protocol.resolve_token(token_pipe, environ={})
        except LabError as exc:
            errors.append(exc)

    reader = threading.Thread(target=resolve, daemon=True)
    reader.start()
    reader.join(timeout=0.5)

    assert reader.is_alive() is False
    assert len(errors) == 1
    assert errors[0].code == "token_file_unsafe"


def test_create_token_file_is_explicit_exclusive_and_mode_0600(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef0123456789-_x"
    calls: list[int] = []

    def fake_token_urlsafe(size: int) -> str:
        calls.append(size)
        return generated

    monkeypatch.setattr(protocol.secrets, "token_urlsafe", fake_token_urlsafe)
    token_file = tmp_path / "target.token"

    assert protocol.create_token_file(token_file) == generated
    assert calls == [32]
    assert token_file.read_text() == f"{generated}\n"
    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600

    with pytest.raises(LabError) as exists_info:
        protocol.create_token_file(token_file)
    assert_lab_error(exists_info, status=409, code="token_file_exists")
    assert token_file.read_text() == f"{generated}\n"
