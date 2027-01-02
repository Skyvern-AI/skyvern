"""Secret-egress filtering for cross-block handoff prose and URLs.

A prior block's finish_reason and final URL are model-facing prose that can carry server-minted
credentials the run's secret registry never saw. Everything that leaves a block for another block's
prompt goes through this module first -- including at persistence time, where a block's own
finish_reason is masked as it is written, because that row is what the next block reads back.
"""

from __future__ import annotations

import re
from typing import Any, Iterator
from urllib.parse import unquote, urlsplit

from skyvern.forge.taskv3.opaque_refs import (
    _is_hex_blob,
    _is_high_entropy_blob,
    is_signed_url,
)

MAX_HANDOFF_URL_CHARS = 200
# The persisted finish_reason is model prose too: capped at write time, masked of run secrets.
MAX_PERSISTED_FINISH_REASON_CHARS = 2000
_URL_RE = re.compile(r"https?://\S+")
# A URL inside a selector ends at its quote.
_QUOTED_URL_RE = re.compile(r"""https?://[^\s"'\\]+""")
_TRAILING_PUNCT = ")]}>.,;:!?'\""
_DEFAULT_PORTS = {"http": 80, "https": 443}
_PATH_WORDS_RE = re.compile(r"[A-Za-z]*(?:[._-]+[A-Za-z]+)*")


def _mask_signed_url(match: re.Match[str]) -> str:
    url = match.group(0).rstrip(_TRAILING_PUNCT)
    trailer = match.group(0)[len(url) :]
    return ("[signed-url]" if is_signed_url(url) else url) + trailer


def mask_signed_urls_in_text(text: str) -> str:
    """Replace any signing-shaped URL (server-minted tokens the run's secret registry cannot know).
    Trailing prose punctuation is split off the match so it cannot defeat the shape check."""
    return _URL_RE.sub(_mask_signed_url, text)


def mask_signed_urls_in_record(text: str) -> str:
    """``mask_signed_urls_in_text`` for a text that can also hold a selector or a line of code."""
    return _QUOTED_URL_RE.sub(_mask_signed_url, mask_signed_urls_in_text(text))


def _bare_parts(url: str | None) -> tuple[str, str, str] | None:
    """(scheme, host[:port], path) with userinfo, query and fragment dropped — the parts of a URL that
    are never a credential — or None when there is no host to name.
    """
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
        hostname, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not parts.scheme or not hostname:
        return None
    host = hostname if port is None or _DEFAULT_PORTS.get(parts.scheme) == port else f"{hostname}:{port}"
    return parts.scheme, host, parts.path.rstrip("/") or "/"


def _joined(scheme: str, host: str, path: str) -> str:
    return f"{scheme}://{host}{path}"


def _scrub_token_segments(path: str) -> str:
    """A magic link / password reset / signed download can carry its server-minted credential in the
    PATH, which no secret registry knows; scrub token-shaped segments rather than trust them."""
    return "/".join(
        "***" if segment and (_is_hex_blob(unquote(segment)) or _is_high_entropy_blob(unquote(segment))) else segment
        for segment in path.split("/")
    )


def sanitize_handoff_url(url: str | None) -> str | None:
    """Keep only scheme://host[:port]/path: userinfo, query strings and fragments are where
    credentials and signed tokens live."""
    bare_parts = _bare_parts(url)
    if bare_parts is None:
        return None
    scheme, host, raw_path = bare_parts
    bare = _joined(scheme, host, _scrub_token_segments(raw_path))
    if len(bare) > MAX_HANDOFF_URL_CHARS:
        bare = bare[: MAX_HANDOFF_URL_CHARS - 1] + "…"
    return bare


def site_origin(url: str | None) -> str | None:
    bare_parts = _bare_parts(url)
    return None if bare_parts is None else _joined(bare_parts[0], bare_parts[1], "")


def _address_parts(url: str | None) -> tuple[str, str, list[str]] | None:
    bare_parts = _bare_parts(url)
    if bare_parts is None:
        return None
    scheme, host, path = bare_parts
    # A parameter behind a `;` goes, like the query: some sites keep the session's id there.
    return scheme, host, [unquote(part.partition(";")[0]) for part in path.split("/")]


def same_address(first: str | None, second: str | None) -> bool:
    """Whether two addresses name the same site and path."""
    return _address_parts(first) == _address_parts(second)


def address_words(url: str | None) -> str | None:
    """The site and the plain words of the path, for an address that a page built: every other part of the path can be
    an id, a token or a value that somebody typed."""
    address_parts = _address_parts(url)
    if address_parts is None:
        return None
    scheme, host, parts = address_parts
    return _joined(scheme, host, "/".join(part if _PATH_WORDS_RE.fullmatch(part) else "***" for part in parts))


def string_leaves(value: Any) -> Iterator[str]:
    """Each string in a parsed JSON value, read as itself: scanning a dump would glue escapes onto URLs."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from string_leaves(item)
