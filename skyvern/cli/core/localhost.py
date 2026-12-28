"""Localhost URL detection for cloud browser sessions."""

from __future__ import annotations

from skyvern.exceptions import InvalidUrl
from skyvern.utils.url_validators import canonical_navigation_host

_LOCALHOST_HOSTNAMES = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",  # noqa: S104 — detection, not binding
        "::1",
        "[::1]",
    }
)


def is_localhost_url(url: str) -> bool:
    """Return True if *url* points to a loopback address."""
    try:
        return canonical_navigation_host(url) in _LOCALHOST_HOSTNAMES
    except InvalidUrl:
        return False
