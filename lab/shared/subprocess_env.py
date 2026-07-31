"""Least-privilege environment construction for local child processes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

_SAFE_AMBIENT_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CFLAGS",
        "CPATH",
        "CPPFLAGS",
        "CPLUS_INCLUDE_PATH",
        "CXXFLAGS",
        "CURL_CA_BUNDLE",
        "DEVELOPER_DIR",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LDFLAGS",
        "LIBRARY_PATH",
        "MACOSX_DEPLOYMENT_TARGET",
        "PATH",
        "REQUESTS_CA_BUNDLE",
        "SDKROOT",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TEMP",
        "TMP",
        "TMPDIR",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_TOOL_DIR",
    }
)


def sanitized_subprocess_environment(
    environ: Mapping[str, str],
    *,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a small ambient allowlist plus explicitly supplied values.

    Credentials, Python import-path overrides, shell startup hooks, and other
    unrelated parent state are excluded unless a caller deliberately provides
    an exact override.
    """

    if not isinstance(environ, Mapping):
        raise TypeError("environ must be a mapping")
    environment = {
        name: value
        for name, value in environ.items()
        if name in _SAFE_AMBIENT_NAMES and type(name) is str and type(value) is str
    }
    environment["PYTHONNOUSERSITE"] = "1"
    if overrides is None:
        return environment
    if not isinstance(overrides, Mapping):
        raise TypeError("overrides must be a mapping or None")
    for name, value in overrides.items():
        if (
            type(name) is not str
            or not name
            or "=" in name
            or "\x00" in name
            or type(value) is not str
            or "\x00" in value
        ):
            raise ValueError("subprocess environment override is invalid")
        environment[name] = value
    return environment


__all__ = ["sanitized_subprocess_environment"]
