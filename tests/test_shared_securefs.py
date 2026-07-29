"""Unit tests for the owner-private filesystem primitives.

These rules are what makes a credential file trustworthy, so each one is
checked against the file type it must refuse rather than only the happy path.
"""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path

import pytest

from lab.shared import securefs
from lab.shared.securefs import (
    assert_private_directory,
    assert_private_file,
    create_flags,
    fsync_directory,
    harden_private_file,
    open_flags,
    path_exists,
    read_private_bytes,
    write_all,
)


class Rejected(RuntimeError):
    """Stand-in for whichever error type a caller raises."""


def _private_file(directory: Path, name: str = "secret", data: bytes = b"value") -> Path:
    path = directory / name
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def _message(exc_info: pytest.ExceptionInfo[Rejected]) -> str:
    return str(exc_info.value)


def test_open_flags_refuse_links_exec_inheritance_and_blocking() -> None:
    flags = open_flags()

    assert flags & os.O_NOFOLLOW
    assert flags & os.O_CLOEXEC
    # A FIFO opened without O_NONBLOCK blocks until a writer appears, which
    # would hang before the regular-file check could reject it.
    assert flags & os.O_NONBLOCK
    assert not flags & os.O_RDWR

    assert open_flags(writable=True) & os.O_RDWR
    assert open_flags(directory=True) & os.O_DIRECTORY
    assert not open_flags(nonblocking=False) & os.O_NONBLOCK

    assert create_flags() & os.O_EXCL
    assert create_flags() & os.O_CREAT
    assert create_flags() & os.O_NOFOLLOW


def test_assert_private_file_accepts_only_a_current_user_mode_0600_regular_file(
    tmp_path: Path,
) -> None:
    path = _private_file(tmp_path)
    assert_private_file(path, error=Rejected, label="credential")

    path.chmod(0o644)
    with pytest.raises(Rejected) as loose:
        assert_private_file(path, error=Rejected, label="credential")
    assert "mode must be 0600" in _message(loose)

    with pytest.raises(Rejected) as missing:
        assert_private_file(tmp_path / "absent", error=Rejected, label="credential")
    assert "unavailable or unsafe" in _message(missing)


def test_assert_private_file_refuses_a_symlink_to_a_valid_target(tmp_path: Path) -> None:
    target = _private_file(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(target)

    # O_NOFOLLOW must reject the link itself, even though the target is fine.
    with pytest.raises(Rejected):
        assert_private_file(link, error=Rejected, label="credential")


def test_private_files_must_not_have_another_hard_link(tmp_path: Path) -> None:
    target = _private_file(tmp_path)
    link = tmp_path / "link"
    os.link(target, link)

    with pytest.raises(Rejected, match="exactly one hard link"):
        assert_private_file(link, error=Rejected, label="credential")


def test_harden_private_file_validates_before_changing_mode(tmp_path: Path) -> None:
    created = tmp_path / "created"
    created.write_bytes(b"created")
    created.chmod(0o644)

    harden_private_file(created, error=Rejected, label="database file")
    assert stat.S_IMODE(created.stat().st_mode) == 0o600

    victim = _private_file(tmp_path, name="victim")
    linked = tmp_path / "linked"
    os.link(victim, linked)
    victim.chmod(0o644)
    with pytest.raises(Rejected, match="exactly one hard link"):
        harden_private_file(linked, error=Rejected, label="database file")
    assert stat.S_IMODE(victim.stat().st_mode) == 0o644


def test_assert_private_file_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)

    finished = threading.Event()
    failure: list[BaseException] = []

    def check() -> None:
        try:
            with pytest.raises(Rejected) as exc_info:
                assert_private_file(fifo, error=Rejected, label="credential")
            assert "must be a regular file" in _message(exc_info)
        except BaseException as exc:  # pragma: no cover - reported by the assert
            failure.append(exc)
        finished.set()

    worker = threading.Thread(target=check, daemon=True)
    worker.start()
    # Without O_NONBLOCK this open would block forever: no writer ever opens.
    assert finished.wait(timeout=5), "opening the FIFO blocked"
    assert not failure


def test_assert_private_file_refuses_a_directory(tmp_path: Path) -> None:
    private = tmp_path / "dir"
    private.mkdir(mode=0o700)

    with pytest.raises(Rejected):
        assert_private_file(private, error=Rejected, label="credential")


def test_assert_private_directory_requires_mode_0700(tmp_path: Path) -> None:
    private = tmp_path / "dir"
    private.mkdir(mode=0o700)
    assert_private_directory(private, error=Rejected, label="state directory")

    private.chmod(0o755)
    with pytest.raises(Rejected) as loose:
        assert_private_directory(private, error=Rejected, label="state directory")
    assert "mode must be 0700" in _message(loose)

    with pytest.raises(Rejected):
        assert_private_directory(_private_file(tmp_path), error=Rejected, label="state directory")


def test_ownership_checks_fail_closed_for_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private = tmp_path / "dir"
    private.mkdir(mode=0o700)
    path = _private_file(private)
    monkeypatch.setattr(securefs, "current_uid", lambda: os.getuid() + 1)

    with pytest.raises(Rejected) as directory:
        assert_private_directory(private, error=Rejected, label="state directory")
    assert "owned by the current user" in _message(directory)
    with pytest.raises(Rejected) as regular:
        assert_private_file(path, error=Rejected, label="credential")
    assert "owned by the current user" in _message(regular)


def test_read_private_bytes_bounds_the_read(tmp_path: Path) -> None:
    path = _private_file(tmp_path, data=b"0123456789")

    assert (
        read_private_bytes(path, max_bytes=10, error=Rejected, label="credential") == b"0123456789"
    )

    with pytest.raises(Rejected) as oversized:
        read_private_bytes(path, max_bytes=9, error=Rejected, label="credential")
    assert "exceeds the size limit" in _message(oversized)


def test_path_exists_reports_a_dangling_symlink_as_present(tmp_path: Path) -> None:
    assert not path_exists(tmp_path / "absent", error=Rejected, label="credential")

    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "absent")
    # lstat, not stat: a dangling link occupies the name and must be reported,
    # so a caller never mistakes it for a free path to create.
    assert path_exists(link, error=Rejected, label="credential")


def test_write_all_completes_a_short_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "written"
    real_write = os.write
    calls: list[int] = []

    def one_byte_at_a_time(fd: int, data: bytes) -> int:
        calls.append(len(data))
        return real_write(fd, data[:1])

    monkeypatch.setattr(securefs.os, "write", one_byte_at_a_time)
    fd = os.open(path, create_flags(), 0o600)
    try:
        write_all(fd, b"abc")
    finally:
        os.close(fd)

    assert path.read_bytes() == b"abc"
    assert calls == [3, 2, 1]


def test_write_all_raises_when_no_progress_is_made(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(securefs.os, "write", lambda fd, data: 0)
    fd = os.open(tmp_path / "stalled", create_flags(), 0o600)
    try:
        with pytest.raises(OSError, match="short file write"):
            write_all(fd, b"abc")
    finally:
        os.close(fd)


def test_fsync_directory_accepts_a_directory_and_refuses_a_file(tmp_path: Path) -> None:
    fsync_directory(tmp_path)

    with pytest.raises(OSError):
        fsync_directory(_private_file(tmp_path))
