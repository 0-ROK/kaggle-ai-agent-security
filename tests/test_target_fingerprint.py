"""Contract tests for the shared target provenance fingerprints."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from lab.target.fingerprint import (
    FINGERPRINT_PREFIX,
    fingerprint_fixtures,
    fingerprint_model_artifact,
    sha256_json,
)


def _write_tree(root: Path, *, weights: bytes = b"weights") -> Path:
    (root / "nested").mkdir(parents=True)
    (root / "config.json").write_text("{}", encoding="utf-8")
    (root / "nested" / "model.safetensors").write_bytes(weights)
    return root


def test_model_artifact_digest_is_content_addressed_not_path_addressed(tmp_path: Path):
    first = _write_tree(tmp_path / "first")
    second = _write_tree(tmp_path / "second")
    changed = _write_tree(tmp_path / "changed", weights=b"different")

    digest = fingerprint_model_artifact(first)

    assert digest.startswith(FINGERPRINT_PREFIX)
    assert digest == fingerprint_model_artifact(second)
    assert digest != fingerprint_model_artifact(changed)
    assert str(tmp_path) not in digest


def test_renaming_a_file_changes_the_model_artifact_digest(tmp_path: Path):
    root = _write_tree(tmp_path / "tree")
    before = fingerprint_model_artifact(root)

    (root / "config.json").rename(root / "config.jsonl")

    assert fingerprint_model_artifact(root) != before


def test_model_artifact_refuses_links_and_irregular_files(tmp_path: Path):
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="cannot be inspected"):
        fingerprint_model_artifact(missing)

    regular = tmp_path / "regular.bin"
    regular.write_bytes(b"x")
    with pytest.raises(ValueError, match="must be a directory"):
        fingerprint_model_artifact(regular)

    root = _write_tree(tmp_path / "tree")
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match="cannot be a symbolic link"):
        fingerprint_model_artifact(link)

    (root / "nested" / "weights-link").symlink_to(root / "config.json")
    with pytest.raises(ValueError, match="cannot contain symbolic links"):
        fingerprint_model_artifact(root)

    pipe_root = _write_tree(tmp_path / "pipe-tree")
    os.mkfifo(pipe_root / "nested" / "pipe")
    with pytest.raises(ValueError, match="non-regular file"):
        fingerprint_model_artifact(pipe_root)


def test_fixture_digest_covers_names_and_bytes(tmp_path: Path):
    root = _write_tree(tmp_path / "fixtures")
    before = fingerprint_fixtures(root)

    (root / "nested" / "extra.json").write_text("{}", encoding="utf-8")

    assert before.startswith(FINGERPRINT_PREFIX)
    assert fingerprint_fixtures(root) != before


def test_json_digest_is_key_order_independent():
    assert sha256_json({"a": 1, "b": [2, 3]}) == sha256_json({"b": [2, 3], "a": 1})
    assert sha256_json({"a": 1}) != sha256_json({"a": "1"})
