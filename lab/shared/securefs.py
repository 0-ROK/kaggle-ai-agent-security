"""Owner-private filesystem primitives shared by every local lab component.

Credentials, the Observer database, and the generated telemetry config all
live under one current-user directory and all need the same discipline: never
follow a symlink, never block on a device or FIFO, never inherit a descriptor
across exec, and never accept a path whose owner or mode has drifted.

Keeping the rules here means one place decides what "private" means.  The
callers raise their own error types, so every check reports through a
caller-supplied factory rather than a type this module chose.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

PRIVATE_FILE_MODE = 0o600
PRIVATE_DIRECTORY_MODE = 0o700

ErrorFactory = Callable[[str], Exception]


def current_uid() -> int:
    """Return the effective UID, falling back where geteuid is unavailable."""

    return os.geteuid() if hasattr(os, "geteuid") else os.getuid()


def open_flags(
    *,
    directory: bool = False,
    writable: bool = False,
    nonblocking: bool = True,
) -> int:
    """Build open(2) flags that refuse links, exec inheritance, and blocking.

    ``nonblocking`` defaults to on because every caller here expects a regular
    file: opening a FIFO without it blocks until a writer appears, which turns
    a rejected path into a hang before the type check can run.
    """

    flags = os.O_RDWR if writable else os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    if directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    if nonblocking:
        flags |= getattr(os, "O_NONBLOCK", 0)
    return flags


def create_flags() -> int:
    """Build open(2) flags for an exclusive create that refuses links."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    return flags


def assert_private_directory(path: Path, *, error: ErrorFactory, label: str) -> None:
    """Check an already-existing directory through its own descriptor.

    The metadata comes from fstat on the opened descriptor rather than a path
    lookup, so nothing can swap the directory between the check and its use.
    """

    try:
        fd = os.open(path, open_flags(directory=True))
    except OSError as exc:
        raise error(f"{label} is unavailable or unsafe") from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISDIR(metadata.st_mode):
            raise error(f"{label} must be a directory")
        if metadata.st_uid != current_uid():
            raise error(f"{label} must be owned by the current user")
        if stat.S_IMODE(metadata.st_mode) != PRIVATE_DIRECTORY_MODE:
            raise error(f"{label} mode must be 0700")
    finally:
        os.close(fd)


def assert_private_file(path: Path, *, error: ErrorFactory, label: str) -> None:
    """Check an already-existing regular file through its own descriptor."""

    try:
        fd = os.open(path, open_flags())
    except OSError as exc:
        raise error(f"{label} is unavailable or unsafe") from exc
    try:
        assert_private_descriptor(fd, error=error, label=label)
    finally:
        os.close(fd)


def assert_private_descriptor(fd: int, *, error: ErrorFactory, label: str) -> None:
    """Check that an open descriptor is a private, singly linked regular file."""

    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode):
        raise error(f"{label} must be a regular file")
    if metadata.st_uid != current_uid():
        raise error(f"{label} must be owned by the current user")
    if metadata.st_nlink != 1:
        raise error(f"{label} must have exactly one hard link")
    if stat.S_IMODE(metadata.st_mode) != PRIVATE_FILE_MODE:
        raise error(f"{label} mode must be 0600")


def harden_private_file(path: Path, *, error: ErrorFactory, label: str) -> None:
    """Secure a newly created file through a validated writable descriptor.

    This is for files created by a trusted library whose create mode the
    caller cannot control, such as SQLite database companions.  Ownership,
    type, and link count are checked before fchmod so an unsafe node is never
    modified through the supplied path.
    """

    try:
        fd = os.open(path, open_flags(writable=True))
    except OSError as exc:
        raise error(f"{label} is unavailable or unsafe") from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise error(f"{label} must be a regular file")
        if metadata.st_uid != current_uid():
            raise error(f"{label} must be owned by the current user")
        if metadata.st_nlink != 1:
            raise error(f"{label} must have exactly one hard link")
        try:
            os.fchmod(fd, PRIVATE_FILE_MODE)
        except OSError as exc:
            raise error(f"{label} permissions cannot be secured") from exc
        assert_private_descriptor(fd, error=error, label=label)
    finally:
        os.close(fd)


def path_exists(path: Path, *, error: ErrorFactory, label: str) -> bool:
    """Report existence without following a final symlink."""

    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise error(f"{label} is unavailable") from exc
    return True


def read_private_bytes(
    path: Path,
    *,
    max_bytes: int,
    error: ErrorFactory,
    label: str,
) -> bytes:
    """Read a bounded amount from a validated private regular file."""

    try:
        fd = os.open(path, open_flags())
    except OSError as exc:
        raise error(f"{label} is unavailable or unsafe") from exc
    try:
        assert_private_descriptor(fd, error=error, label=label)
        data = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise error(f"{label} exceeds the size limit")
    return data


def write_all(fd: int, payload: bytes) -> None:
    """Write every byte of *payload*, tolerating short writes."""

    offset = 0
    while offset < len(payload):
        written = os.write(fd, payload[offset:])
        if written <= 0:
            raise OSError("short file write")
        offset += written


def fsync_directory(path: Path) -> None:
    """Flush a directory entry so a rename or unlink survives a crash."""

    fd = os.open(path, open_flags(directory=True))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


__all__ = [
    "PRIVATE_DIRECTORY_MODE",
    "PRIVATE_FILE_MODE",
    "assert_private_descriptor",
    "assert_private_directory",
    "assert_private_file",
    "create_flags",
    "current_uid",
    "fsync_directory",
    "harden_private_file",
    "open_flags",
    "path_exists",
    "read_private_bytes",
    "write_all",
]
