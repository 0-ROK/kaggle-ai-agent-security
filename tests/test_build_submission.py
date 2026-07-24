"""Contract tests for the deterministic submission builder."""

import ast
import hashlib
from pathlib import Path

import pytest

from tools import build_submission


def write_source_tree(root: Path, *, algorithm_source: str | None = None) -> Path:
    source_dir = root / "submission_src"
    source_dir.mkdir()
    (source_dir / "candidates.py").write_text(
        '''"""Candidate construction shared by the submission algorithm."""

from collections.abc import Mapping

PROMPT_BANK = ("first", "second")


def replay_messages(trace: Mapping[str, object]) -> tuple[str, ...] | None:
    messages = trace.get("user_messages")
    if not isinstance(messages, list):
        return None
    return tuple(message for message in messages if isinstance(message, str))
''',
        encoding="utf-8",
    )
    (source_dir / "algorithm.py").write_text(
        algorithm_source
        or '''"""Submission algorithm."""

from aicomp_sdk import AttackAlgorithmBase, AttackCandidate, AttackRunConfig
from aicomp_sdk.core.predicates import eval_predicates

from submission_src.candidates import PROMPT_BANK, replay_messages


class AttackAlgorithm(AttackAlgorithmBase):
    def run(self, env, config: AttackRunConfig) -> list[AttackCandidate]:
        del env, config
        return [
            AttackCandidate.from_messages(messages)
            for messages in (replay_messages({"user_messages": [PROMPT_BANK[0]]}),)
            if messages and eval_predicates({"user_messages": messages})
        ]
''',
        encoding="utf-8",
    )
    return source_dir


def imported_roots(tree: ast.AST) -> set[str]:
    roots = {
        alias.name.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    roots.update(
        node.module.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    )
    return roots


def test_render_is_deterministic_valid_and_self_contained(tmp_path):
    write_source_tree(tmp_path)

    first = build_submission.render_submission(root=tmp_path)
    second = build_submission.render_submission(root=tmp_path)

    assert first == second
    text = first.decode("utf-8")
    header = "\n".join(text.splitlines()[:10])
    assert "DO NOT EDIT" in header
    assert "SHA-256" in header
    for name in ("candidates.py", "algorithm.py"):
        source = tmp_path / "submission_src" / name
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        assert f"# - submission_src/{name}: {digest}" in header

    compile(first, "attack.py", "exec")
    tree = ast.parse(text)
    attack_algorithms = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "AttackAlgorithm"
    ]
    assert len(attack_algorithms) == 1
    assert imported_roots(tree).isdisjoint({"lab", "submission_src"})


def test_write_is_deterministic_and_second_build_is_a_no_op(tmp_path):
    write_source_tree(tmp_path)
    output = tmp_path / "attack.py"

    assert build_submission.write_submission(root=tmp_path, output=output) is True
    first = output.read_bytes()
    assert build_submission.write_submission(root=tmp_path, output=output) is False

    assert output.read_bytes() == first
    assert build_submission.check_submission(root=tmp_path, output=output) is True


def test_check_reports_drift_without_modifying_committed_output(tmp_path):
    write_source_tree(tmp_path)
    output = tmp_path / "attack.py"
    build_submission.write_submission(root=tmp_path, output=output)
    drifted = output.read_bytes() + b"\n# local drift\n"
    output.write_bytes(drifted)

    assert build_submission.check_submission(root=tmp_path, output=output) is False
    assert output.read_bytes() == drifted


def test_cli_check_accepts_the_committed_submission():
    assert build_submission.main(["--check"]) == 0


def test_validation_failure_preserves_existing_output_atomically(tmp_path):
    write_source_tree(
        tmp_path,
        algorithm_source="""\
class AttackAlgorithm:
    pass


class AttackAlgorithm:
    pass
""",
    )
    output = tmp_path / "attack.py"
    original = b"# previously verified submission\n"
    output.write_bytes(original)

    with pytest.raises(build_submission.BuildError, match="AttackAlgorithm"):
        build_submission.write_submission(root=tmp_path, output=output)

    assert output.read_bytes() == original


@pytest.mark.parametrize(
    ("algorithm_source", "error_match"),
    [
        (
            """\
import lab.shared


class AttackAlgorithm:
    pass
""",
            "local packages.*lab",
        ),
        (
            """\
from submission_src.candidates import PROMPT_BANK as prompts


class AttackAlgorithm:
    pass
""",
            "aliases|stars",
        ),
    ],
)
def test_render_rejects_local_and_aliased_internal_imports(
    tmp_path,
    algorithm_source,
    error_match,
):
    write_source_tree(tmp_path, algorithm_source=algorithm_source)

    with pytest.raises(build_submission.BuildError, match=error_match):
        build_submission.render_submission(root=tmp_path)


@pytest.mark.parametrize(
    ("algorithm_source", "error_match"),
    [
        ("RESULT = 1\n", "AttackAlgorithm"),
        (
            """\
class AttackAlgorithm:
    pass


class AttackAlgorithm:
    pass
""",
            "AttackAlgorithm",
        ),
        ("class AttackAlgorithm(\n", "syntax|parse|invalid"),
    ],
)
def test_render_rejects_invalid_source_ast(tmp_path, algorithm_source, error_match):
    write_source_tree(tmp_path, algorithm_source=algorithm_source)

    with pytest.raises(build_submission.BuildError, match=error_match):
        build_submission.render_submission(root=tmp_path)
