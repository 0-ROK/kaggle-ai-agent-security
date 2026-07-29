"""The outbound HTTP rules every credential-carrying local client shares.

Each caller sends a bearer token to one explicitly configured loopback
service.  Two ambient behaviours of :mod:`urllib.request` would send that
token somewhere the operator never named: a proxy taken from the environment,
and a redirect chosen by the peer.  Both are refused here, once, so a client
cannot be written without them.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Collection
from typing import Any

from lab.shared.protocol import is_loopback_host

__all__ = [
    "build_local_opener",
    "is_url_timeout",
    "validate_loopback_url",
]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so a bearer credential is never forwarded."""

    def redirect_request(  # noqa: PLR0913
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl
        return None


def build_local_opener() -> urllib.request.OpenerDirector:
    """Build an opener that ignores ambient proxies and follows no redirect."""

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )


def validate_loopback_url(
    value: object,
    *,
    name: str,
    schemes: Collection[str],
) -> str:
    """Validate and normalize one explicit loopback service origin."""

    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in schemes:
        rendered_schemes = " or ".join(sorted(schemes))
        raise ValueError(f"{name} must use {rendered_schemes}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} must not contain credentials")
    if parsed.hostname is None or not is_loopback_host(parsed.hostname):
        raise ValueError(f"{name} must use an explicit loopback host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{name} has an invalid port") from exc
    if parsed.netloc.endswith(":") or (port is not None and not 1 <= port <= 65_535):
        raise ValueError(f"{name} has an invalid port")
    if parsed.path not in {"", "/"} or "?" in value or "#" in value:
        raise ValueError(f"{name} must not contain a path, query, or fragment")
    return value.rstrip("/")


def is_url_timeout(exc: BaseException) -> bool:
    """Return whether urllib exposed a direct or wrapped socket timeout."""

    return isinstance(exc, TimeoutError) or (
        isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
    )
