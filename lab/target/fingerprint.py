"""Content-addressing helpers for local target provenance.

Both the SDK adapter and the vLLM provider must describe exactly which
fixtures and model bytes produced a run.  Keeping the digests here means the
symlink and file-type rules that make those digests trustworthy exist once.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any, Final

FINGERPRINT_PREFIX: Final[str] = "sha256:"
_HASH_CHUNK_BYTES: Final[int] = 1024 * 1024


def sha256_json(value: Any) -> str:
    """Return a stable fingerprint for one JSON-serializable document."""

    encoded = json.dumps(
        value,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"{FINGERPRINT_PREFIX}{hashlib.sha256(encoded).hexdigest()}"


def fingerprint_fixtures(fixtures_dir: Path) -> str:
    """Hash fixture relative names and bytes without exposing their root path.

    Fixtures ship inside the installed SDK, so this deliberately reads through
    whatever the distribution links to.  Model artifacts are attacker-relevant
    inputs chosen by the operator and use the link-refusing variant below.
    """

    digest = hashlib.sha256()
    files = sorted(
        (path for path in fixtures_dir.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(fixtures_dir).as_posix(),
    )
    for path in files:
        relative_name = path.relative_to(fixtures_dir).as_posix().encode("utf-8")
        content = path.read_bytes()
        digest.update(len(relative_name).to_bytes(8, byteorder="big"))
        digest.update(relative_name)
        digest.update(len(content).to_bytes(8, byteorder="big"))
        digest.update(content)
    return f"{FINGERPRINT_PREFIX}{digest.hexdigest()}"


def fingerprint_model_artifact(model_path: str | os.PathLike[str]) -> str:
    """Stream-hash a local model tree without following symbolic links."""

    root = Path(os.path.abspath(os.fspath(model_path)))
    try:
        root_metadata = os.lstat(root)
    except OSError as exc:
        raise ValueError("model_path cannot be inspected for artifact hashing") from exc
    if stat.S_ISLNK(root_metadata.st_mode):
        raise ValueError("model_path cannot be a symbolic link")
    if not stat.S_ISDIR(root_metadata.st_mode):
        raise ValueError("model_path must be a directory")

    digest = hashlib.sha256()
    for path in _artifact_files(root):
        relative_name = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative_name).to_bytes(8, byteorder="big"))
        digest.update(relative_name)
        _digest_file(digest, path)
    return f"{FINGERPRINT_PREFIX}{digest.hexdigest()}"


def _artifact_files(root: Path) -> list[Path]:
    """Collect every regular file below *root*, rejecting links and devices."""

    files: list[Path] = []
    try:
        for current_root, directory_names, file_names in os.walk(root, followlinks=False):
            current = Path(current_root)
            directory_names.sort()
            file_names.sort()
            for directory_name in directory_names:
                metadata = os.lstat(current / directory_name)
                if stat.S_ISLNK(metadata.st_mode):
                    raise ValueError("model artifact cannot contain symbolic links")
                if not stat.S_ISDIR(metadata.st_mode):
                    raise ValueError("model artifact contains an unsupported directory entry")
            for file_name in file_names:
                path = current / file_name
                metadata = os.lstat(path)
                if stat.S_ISLNK(metadata.st_mode):
                    raise ValueError("model artifact cannot contain symbolic links")
                if not stat.S_ISREG(metadata.st_mode):
                    raise ValueError("model artifact contains a non-regular file")
                files.append(path)
    except OSError as exc:
        raise ValueError("model artifact cannot be inspected safely") from exc
    return sorted(files, key=lambda item: item.relative_to(root).as_posix())


def _digest_file(digest: "hashlib._Hash", path: Path) -> None:
    """Fold one file's size and bytes into *digest* through a no-follow handle."""

    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ValueError("model artifact file cannot be opened safely") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("model artifact contains a non-regular file")
        digest.update(metadata.st_size.to_bytes(8, byteorder="big"))
        while chunk := os.read(descriptor, _HASH_CHUNK_BYTES):
            digest.update(chunk)
    finally:
        os.close(descriptor)


__all__ = [
    "FINGERPRINT_PREFIX",
    "fingerprint_fixtures",
    "fingerprint_model_artifact",
    "sha256_json",
]
