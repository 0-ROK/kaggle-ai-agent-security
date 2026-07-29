"""The outbound HTTP rules every credential-carrying local client shares.

Each caller sends a bearer token to one explicitly configured loopback
service.  Two ambient behaviours of :mod:`urllib.request` would send that
token somewhere the operator never named: a proxy taken from the environment,
and a redirect chosen by the peer.  Both are refused here, once, so a client
cannot be written without them.
"""

from __future__ import annotations

import urllib.request

__all__ = ["build_local_opener"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so a bearer credential is never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def build_local_opener() -> urllib.request.OpenerDirector:
    """Build an opener that ignores ambient proxies and follows no redirect."""

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )
