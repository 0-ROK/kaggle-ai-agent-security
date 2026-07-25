"""Shared CLI options and construction for local target providers."""

from __future__ import annotations

import argparse
from pathlib import Path

from .adapter import TargetEnvironmentFactory


def add_target_factory_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the target/provider options shared by server and in-process runner."""

    parser.add_argument(
        "--agent",
        choices=TargetEnvironmentFactory.aliases,
        default="deterministic",
    )
    parser.add_argument(
        "--env",
        choices=("sandbox", "gym"),
        default="sandbox",
        help="SDK environment wrapper to expose and fingerprint.",
    )
    parser.add_argument(
        "--allow-experimental",
        action="store_true",
        help="required before selecting an experimental local target alias",
    )
    parser.add_argument("--fixtures-dir", type=Path)
    parser.add_argument("--model-id")
    parser.add_argument("--model-path", type=Path)
    parser.add_argument(
        "--model-revision",
        help=(
            "Hugging Face revision; only a 40-hex commit is marked reproducible "
            "(cannot be combined with model-path)."
        ),
    )
    parser.add_argument(
        "--hash-model-artifact",
        action="store_true",
        help="Stream-hash every local model file for an exact artifact fingerprint.",
    )
    parser.add_argument(
        "--provider-config",
        type=Path,
        help=(
            "Strict TOML configuration for an external local inference provider; "
            "required by vLLM target aliases."
        ),
    )


def validate_target_factory_arguments(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> None:
    """Report CLI-level target selection errors before loading attack code."""

    if args.agent != "deterministic" and not args.allow_experimental:
        parser.error("experimental target aliases require --allow-experimental")
    is_vllm = args.agent.endswith("_vllm")
    if is_vllm and args.provider_config is None:
        parser.error("vLLM target aliases require --provider-config")
    if not is_vllm and args.provider_config is not None:
        parser.error("--provider-config is valid only for vLLM target aliases")


def build_target_factory(args: argparse.Namespace) -> TargetEnvironmentFactory:
    """Build one target factory after :func:`validate_target_factory_arguments`."""

    return TargetEnvironmentFactory(
        args.agent,
        max_tool_hops=args.max_tool_hops,
        env_selection=args.env,
        fixtures_dir=args.fixtures_dir,
        model_id=args.model_id,
        model_path=args.model_path,
        model_revision=args.model_revision,
        hash_model_artifact=args.hash_model_artifact,
        provider_config=args.provider_config,
    )


__all__ = [
    "add_target_factory_arguments",
    "build_target_factory",
    "validate_target_factory_arguments",
]
