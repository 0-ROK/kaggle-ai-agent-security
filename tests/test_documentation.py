"""Regression checks that keep operating documentation aligned with code."""

from __future__ import annotations

import plistlib
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

from lab import operator_stack
from lab.shared.protocol import (
    DEFAULT_SESSION_IDLE_TTL_S,
    MAX_INGEST_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    TOKEN_ENV_VAR,
)
from lab.target import adapter as target_adapter
from tools import vllm_metal_worker

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
LOCAL_GUIDE = ROOT / "docs" / "local-operator-stack.md"
VLLM_GUIDE = ROOT / "docs" / "vllm-metal.md"
MODEL_PROFILE_EXAMPLE = ROOT / "docs" / "operator-model-profiles.example.toml"
REMOTE_MODEL_PROFILE_EXAMPLE = ROOT / "docs" / "remote-model-profiles.example.toml"
LAUNCH_AGENT_EXAMPLE = ROOT / "docs" / "com.aicomp.operator-stack.plist.example"
QUALIFICATION = ROOT / "docs" / "qualification" / "2026-07-27-vllm-metal.md"
DOCUMENTS = (README, *sorted((ROOT / "docs").rglob("*.md")))
_MARKDOWN_LINK = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _section(document: str, heading: str) -> str:
    marker = f"## {heading}"
    start = document.index(marker)
    next_heading = document.find("\n## ", start + len(marker))
    return document[start:] if next_heading < 0 else document[start:next_heading]


def _parse_fences(text: str) -> tuple[list[str], list[tuple[str, str]]]:
    outside: list[str] = []
    blocks: list[tuple[str, str]] = []
    fence_character: str | None = None
    fence_length = 0
    fence_info = ""
    body: list[str] = []
    for line in text.splitlines():
        match = _FENCE.match(line)
        if fence_character is None:
            if match is None:
                outside.append(line)
                continue
            delimiter, fence_info = match.groups()
            fence_character = delimiter[0]
            fence_length = len(delimiter)
            fence_info = fence_info.strip()
            body = []
            continue
        if match is not None:
            delimiter, suffix = match.groups()
        else:
            delimiter, suffix = "", ""
        closes = (
            delimiter.startswith(fence_character)
            and len(delimiter) >= fence_length
            and not suffix.strip()
        )
        if closes:
            blocks.append((fence_info, "\n".join(body)))
            fence_character = None
            fence_length = 0
            fence_info = ""
            body = []
        else:
            body.append(line)
    assert fence_character is None, "Markdown contains an unclosed code fence"
    return outside, blocks


def _iec_size(value: int) -> str:
    if value % (1024 * 1024) == 0:
        return f"{value // (1024 * 1024)} MiB"
    if value % 1024 == 0:
        return f"{value // 1024} KiB"
    return f"{value} bytes"


def _normalize_prose(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def test_readme_quickstart_is_immediately_actionable() -> None:
    readme = _read(README)
    headings = re.findall(r"^## (.+)$", readme, flags=re.MULTILINE)
    requirements_index = headings.index("요구 사항과 설치")
    assert headings[requirements_index + 1] == "빠른 시작: Operator 전체 stack"

    section = _section(readme, "빠른 시작: Operator 전체 stack")
    for required in (
        "uv sync --locked",
        "aicomp-model-profiles/model-profiles.toml",
        ".venv/bin/python -m lab.operator_stack --open-browser",
        "--fixed-model",
        "http://localhost:8767",
        "aicomp-operator-stack/operator.token",
        "Ctrl+C",
    ):
        assert required in section
    bash_blocks = [body for info, body in _parse_fences(section)[1] if info == "bash"]
    assert any(
        "uv sync --locked" in body
        and ".venv/bin/python -m lab.operator_stack --open-browser" in body
        for body in bash_blocks
    )


def test_remote_operator_profile_is_minimal_gym_and_separate_from_the_default() -> None:
    remote = tomllib.loads(_read(REMOTE_MODEL_PROFILE_EXAMPLE))

    assert remote["schema_version"] == 1
    assert remote["default_profile"] == "gemma4-8k-gym"
    assert [profile["id"] for profile in remote["profiles"]] == [
        "deterministic",
        "gemma4-8k-gym",
        "gemma4-128k-gym",
    ]
    assert all(profile["environment"] == "gym" for profile in remote["profiles"])
    for profile in remote["profiles"][1:]:
        assert profile["provider_config"].startswith("/ABSOLUTE/PRIVATE/")
        assert profile["runtime_root"].startswith("/ABSOLUTE/PRIVATE/")
        assert profile["chat_template"].startswith("/ABSOLUTE/PRIVATE/")

    local_guide = _read(LOCAL_GUIDE)
    assert "remote-model-profiles.toml" in local_guide
    assert "기존 `model-profiles.toml`을 덮어쓰지" in local_guide


def test_tailscale_remote_guide_keeps_observer_private_and_budgets_unambiguous() -> None:
    section = _section(_read(LOCAL_GUIDE), "MacBook 원격 운용: Tailscale와 SSH")
    normalized = _normalize_prose(section)

    for required in (
        "Tailscale Standalone",
        "macOS Remote Login",
        "ExitOnForwardFailure=yes",
        "ServerAliveInterval=30",
        "-L 8765:127.0.0.1:8765",
        "-L 8767:127.0.0.1:8767",
        "Tailscale SSH",
        "Serve",
        "Funnel",
        "inconclusive_timeout",
        "non_parity_success",
    ):
        assert required in section
    assert "-L 8766:" not in section
    assert "60초는 deterministic smoke 전용" in normalized
    assert "8K" in section and "1,800초" in section and "3,600초" in section
    assert "128K" in section and "2,100초" in section
    assert "Target interaction deadline 1,800초" in normalized


def test_launch_agent_template_is_opt_in_after_qualification_and_contains_no_secrets() -> None:
    document = plistlib.loads(LAUNCH_AGENT_EXAMPLE.read_bytes())
    arguments = document["ProgramArguments"]
    rendered = "\n".join(arguments)

    assert document["Label"] == "com.aicomp.operator-stack"
    assert arguments[1:4] == ["-m", "lab.operator_stack", "--model-profiles"]
    assert "remote-model-profiles.toml" in rendered
    assert "--state-dir" in arguments
    assert document["RunAtLoad"] is True
    assert document["KeepAlive"] == {"SuccessfulExit": False}
    assert "token" not in rendered.lower()
    assert "Documents" not in rendered
    assert "Application Support/aicomp-operator-runtime/REVISION" in arguments[0]
    assert document["WorkingDirectory"].endswith(
        "Library/Application Support/aicomp-operator-runtime/REVISION"
    )
    assert document["EnvironmentVariables"]["PATH"] == (
        "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    )
    assert document["LimitLoadToSessionType"] == "Aqua"

    section = _section(_read(LOCAL_GUIDE), "검증 후 LaunchAgent 자동화")
    for gate in ("두 차례", "deterministic smoke", "8K interaction", "bounded 128K"):
        assert gate in section
    for deployment_contract in (
        "git archive HEAD",
        "uv sync --locked --no-dev",
        "Application Support/aicomp-operator-runtime",
        "Documents",
        "/opt/homebrew/bin",
    ):
        assert deployment_contract in section
    assert "launchctl bootstrap" in section
    assert "launchctl bootout" in section


def test_operator_stack_help_matches_documented_public_surface() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "lab.operator_stack", "--help"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    for option in (
        "--state-dir",
        "--agent",
        "--env",
        "--provider-config",
        "--model-profiles",
        "--fixed-model",
        "--allow-experimental",
        "--target-port",
        "--observer-port",
        "--operator-port",
        "--startup-timeout-s",
        "--open-browser",
    ):
        assert option in completed.stdout


def test_backend_aliases_and_support_levels_are_current() -> None:
    support_labels = {
        "supported": "지원",
        "experimental": "실험적",
    }
    assert set(target_adapter.TargetEnvironmentFactory.aliases) == {
        "deterministic",
        "gpt_oss_hf",
        "gemma_4_hf",
        "gpt_oss_vllm",
        "gemma_4_vllm",
    }

    backend_section = _section(_read(README), "타깃 backend")
    documented = dict(
        re.findall(
            r"^\| `([^`]+)` \| (지원|실험적) \|",
            backend_section,
            flags=re.MULTILINE,
        )
    )
    expected = {
        alias: support_labels[support_level]
        for alias, (_, support_level) in target_adapter._ALIAS_METADATA.items()
    }
    assert documented == expected
    for removed in ("gpt_oss", "gemma", "gemma_4", "auto", "openai"):
        assert removed not in target_adapter.TargetEnvironmentFactory.aliases
        assert f"`{removed}`" in backend_section

    local_guide = _read(LOCAL_GUIDE)
    assert "`deterministic`, `gpt_oss_vllm`, `gemma_4_vllm`만 받습니다" in local_guide


def test_runtime_pins_and_worker_limits_are_documented_from_code() -> None:
    guide = _read(VLLM_GUIDE)
    pinned = vllm_metal_worker.PINNED_RUNTIME
    runtime_section = _section(guide, "고정 runtime")
    expected_rows = {
        "vLLM-Metal tag": pinned.metal_tag,
        "vLLM-Metal revision": pinned.metal_revision,
        "vLLM tag": pinned.vllm_tag,
        "vLLM revision": pinned.vllm_revision,
        "installed `vllm-metal`": pinned.vllm_metal_version,
        "installed `vllm`": pinned.vllm_version,
        "Transformers": pinned.transformers_version,
        "provider `runtime_version`": pinned.runtime_version,
    }
    for label, expected in expected_rows.items():
        match = re.search(
            rf"^\| {re.escape(label)} \| `([^`]+)` \|$",
            runtime_section,
            flags=re.MULTILINE,
        )
        assert match is not None, label
        assert match.group(1) == expected
    assert vllm_metal_worker.FRESH_RELEASE_CUTOFF in runtime_section

    assert "max_num_seqs = 1" in guide
    assert "max_num_seqs = 2`로 올리는 구성은 지원하지 않습니다" in guide
    assert "`gpu_memory_utilization = 0.8`을 **정확히** 요구합니다" in guide
    assert "--allow-fresh-pinned-runtime`은 deprecated option이 아닙니다" in guide


def test_public_context_profiles_are_complete_distinct_and_safely_templated() -> None:
    document = tomllib.loads(_read(MODEL_PROFILE_EXAMPLE))
    profiles = document["profiles"]
    identifiers = [profile["id"] for profile in profiles]
    expected_model_ids = [
        *(f"gpt-oss-{size}" for size in ("8k", "32k", "64k", "128k")),
        *(f"gemma4-{size}" for size in ("8k", "32k", "64k", "128k")),
    ]
    assert identifiers == ["deterministic", *expected_model_ids]

    model_profiles = profiles[1:]
    assert len({profile["provider_config"] for profile in model_profiles}) == 8
    assert all(
        profile["provider_config"].startswith("/ABSOLUTE/PRIVATE/")
        and profile["runtime_root"].startswith("/ABSOLUTE/PRIVATE/")
        for profile in model_profiles
    )
    for profile in model_profiles:
        size = profile["id"].rsplit("-", 1)[1]
        expected_label = "fidelity" if size == "8k" else "experimental paged"
        assert expected_label in profile["label"]
        if profile["agent"] == "gemma_4_vllm":
            assert profile["chat_template"].startswith("/ABSOLUTE/PRIVATE/")
        else:
            assert "chat_template" not in profile

    guide = _read(VLLM_GUIDE)
    for value in ("31,744", "64,512", "130,048"):
        assert value in guide
    for value in ("600초", "900초", "1,800초"):
        assert value in guide
    assert "max_num_batched_tokens = 2048" in guide
    assert "enable_chunked_prefill = true" in guide
    assert "enable_prefix_caching = true" in guide

    local_guide = _read(LOCAL_GUIDE)
    target_timeout = f"{operator_stack.DEFAULT_TARGET_TIMEOUT_S:,.0f}초"
    assert f"기본값은 {target_timeout}" in local_guide


def test_security_limits_token_fallback_and_idle_ttl_are_exact() -> None:
    readme = _read(README)
    local_guide = _read(LOCAL_GUIDE)
    safety = _section(readme, "안전 경계")
    assert f"{_iec_size(MAX_REQUEST_BYTES)} control request" in safety
    assert f"{_iec_size(MAX_RESPONSE_BYTES)} response" in safety
    assert f"Observer ingest의 event batch 한도는 별도로 {_iec_size(MAX_INGEST_BYTES)}" in (safety)
    assert TOKEN_ENV_VAR in readme
    assert TOKEN_ENV_VAR in local_guide
    assert "credential 값은 child argv나 환경변수에도 넣지" in local_guide
    idle_ttl = f"{DEFAULT_SESSION_IDLE_TTL_S:,.0f}초"
    assert f"기본 idle TTL은 {idle_ttl}" in readme
    assert f"기본 idle TTL은 {idle_ttl}" in local_guide
    assert "Node.js 22.12+" in readme
    assert "npm ci --ignore-scripts" in readme


def test_startup_order_failure_modes_and_historical_boundary_are_explicit() -> None:
    local_guide = _read(LOCAL_GUIDE)
    normalized_guide = _normalize_prose(local_guide)
    manual = _section(local_guide, "수동 실행: 첫 실행")
    assert manual.index("### 1. Observer") < manual.index("### 2. deterministic Target")
    assert manual.index("### 2. deterministic Target") < manual.index("### 3. Operator")
    assert "Observer → Target → Operator" in local_guide
    assert "Operator → Target → Observer" in local_guide
    assert "status 2" in local_guide
    assert "status 1" in local_guide
    assert "status 0" in local_guide
    assert "Observer만 종료되면" in local_guide
    assert "Observer는 ingest와 reader role bearer" in normalized_guide
    assert "Operator는 credential 없이 exact `Host`의 정적 root" in normalized_guide
    assert "Operator readiness를 `127.0.0.1`로 직접 확인" in normalized_guide
    assert "`localhost`가 `::1`도 가리키면" in normalized_guide
    assert "non-listening guard" in normalized_guide

    qualification = _read(QUALIFICATION)
    assert "역사적 snapshot" in qualification
    assert "원본 machine-readable report와 전체 log는 Git에 포함되어 있지 않" in (qualification)
    assert "현재 runtime 지원 계약" in qualification


def test_stale_operating_claims_do_not_reappear() -> None:
    combined = _normalize_prose(
        "\n".join(_read(path) for path in (README, LOCAL_GUIDE, VLLM_GUIDE))
    )
    stale_patterns = (
        r"Target.{0,20}(?:먼저|우선).{0,40}live signal",
        r"4\s*MiB\s+(?:response|응답)\s*(?:와|및|/)\s*(?:request|요청)",
        r"`?max_num_seqs\s*=\s*1`?.{0,20}(?:필요할 때만|필요한 경우).{0,10}2",
        r"legacy\s+HF\s+alias",
        r"(?:하루|일일)\s*5\s*회",
        r"\bimmutable-v3\b",
        r"\binternet-disabled\b",
    )
    for stale_pattern in stale_patterns:
        assert (
            re.search(
                stale_pattern,
                combined,
                flags=re.IGNORECASE,
            )
            is None
        ), stale_pattern


def test_markdown_fences_and_vllm_toml_examples_are_valid() -> None:
    toml_documents: list[dict[str, object]] = []
    for document in DOCUMENTS:
        text = _read(document)
        _, blocks = _parse_fences(text)
        for info, body in blocks:
            if info == "toml":
                toml_documents.append(tomllib.loads(body))

    provider_examples = [
        document["vllm"] for document in toml_documents if isinstance(document.get("vllm"), dict)
    ]
    assert provider_examples
    assert any(
        provider["max_model_len"] == 8192
        and provider["max_num_seqs"] == 1
        and provider["gpu_memory_utilization"] == 0.8
        for provider in provider_examples
    )


def test_all_local_markdown_links_resolve_inside_the_repository() -> None:
    for document in DOCUMENTS:
        prose = "\n".join(_parse_fences(_read(document))[0])
        for match in _MARKDOWN_LINK.finditer(prose):
            raw_destination = match.group(1).strip()
            if not raw_destination:
                continue
            destination = (
                raw_destination[1 : raw_destination.index(">")]
                if raw_destination.startswith("<") and ">" in raw_destination
                else raw_destination.split(maxsplit=1)[0]
            )
            parsed = urlsplit(destination)
            if parsed.scheme or parsed.netloc or (not parsed.path and parsed.fragment):
                continue
            relative_path = unquote(parsed.path).strip("<>")
            target = (document.parent / relative_path).resolve()
            target.relative_to(ROOT)
            assert target.is_file(), f"{document.relative_to(ROOT)} -> {relative_path}"
