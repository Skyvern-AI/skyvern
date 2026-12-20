"""Where a credential can hide inside a CDP or live-view address.

The owning definition of a grammar two components must agree on: the router's ``_parse_request``
(in the cloud CDP proxy's websocket server) pulls a client's credential *out* of an incoming
address, and ``redact_cdp_url`` (skyvern/webeye/cdp_connection.py) masks every position that
parser would read. A position one accepts and the other misses writes a live session token to
the logs.

The proxy adapter cannot import this module — `.importlinter`'s proxy-runner-isolation contract
forbids that package from importing `skyvern` at all, and `skyvern` may not import `cloud` — so
it restates the two tuples locally. That copy is not maintained by hand: the cloud contract tests
for the proxy's websocket server pin it equal to this one *and* assert the
behavior end to end, so a change here that is not mirrored there fails CI rather than quietly
unmasking a token.
"""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit, urlunsplit

# Query parameter names a client may use to carry its credential when it cannot set a WS
# header (e.g. puppeteer).
CREDENTIAL_QUERY_PARAMS = ("x-api-key", "api-key", "api_key", "apikey", "token", "access_token")

# Path markers: the segment immediately after any of these is the credential, letting a
# header-less client dial /<marker>/<secret>/<session_id>.
CREDENTIAL_PATH_MARKERS = ("apikey", "api-key", "api_key", "key", "token")

# Live view rides the router under this path segment: /vnc/<session_id> with the token in the
# query, or — at the legacy nginx edge — /vnc/<session_id>/<token>.
LIVE_VIEW_PATH_SEGMENT = "vnc"
LIVE_VIEW_PATH_PREFIX = f"/{LIVE_VIEW_PATH_SEGMENT}/"


def marked_credential_segment(segments: Sequence[str]) -> int | None:
    """Index of the credential in a path split into non-empty segments, or None.

    First marker wins, matching the parser: a later marker's segment is never read as the
    credential, so a redactor honoring this answer masks exactly what the parser would have
    consumed — no more, and no less.
    """
    for index in range(len(segments) - 1):
        if segments[index].lower() in CREDENTIAL_PATH_MARKERS:
            return index + 1
    return None


_ROUTER_SESSION_ID_PREFIX = "pbs_"
# archive_browser_session_row suffixes a closed session's address with this; the router resolves it as closed.
_ARCHIVED_ADDRESS_MARKER = "::closed::"


def session_router_session_id(url: str | None) -> str | None:
    """The browser session a session-router address names, or None when ``url`` is not one.

    Recognized by shape: ``scheme://host/{pbs_id}``, optionally carrying a credential in the query,
    the userinfo, or a marked path segment (``/token/<secret>/{pbs_id}``). The host is not checked
    here; a caller about to send a key decides whether it trusts the host.
    """
    if not url or _ARCHIVED_ADDRESS_MARKER in url:
        return None
    try:
        split = urlsplit(url)
    except ValueError:
        return None
    if split.scheme not in ("ws", "wss", "http", "https") or not split.hostname:
        return None
    segments = [segment for segment in split.path.split("/") if segment]
    marked = marked_credential_segment(segments)
    if marked is not None:
        segments = segments[: marked - 1] + segments[marked + 1 :]
    if len(segments) != 1 or not segments[0].startswith(_ROUTER_SESSION_ID_PREFIX):
        return None
    return segments[0]


def session_router_url_without_credentials(url: str) -> str:
    """``scheme://host[:port]/{pbs_id}``: the router address with its query, userinfo and path secret dropped."""
    session_id = session_router_session_id(url)
    if session_id is None:
        raise ValueError("Not a session-router address")
    split = urlsplit(url)
    return urlunsplit((split.scheme, split.netloc.rsplit("@", 1)[-1], f"/{session_id}", "", ""))
