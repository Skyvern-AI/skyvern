"""Short-lived credentials that let a page embedded in another site stream one browser session."""

import hashlib
import hmac
import re
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import idna
import jwt
from jwt.exceptions import InvalidSignatureError, PyJWTError

from skyvern.forge.sdk.core.signing_secrets import SigningScope, signing_secrets

EMBED_TOKEN_TYPE = "skyvern.stream_embed.v1"
EMBED_BOOTSTRAP_TOKEN_TYPE = "skyvern.stream_embed_bootstrap.v1"
EMBED_TOKEN_AUDIENCE = "skyvern-stream-embed"
DEFAULT_EMBED_TOKEN_TTL = timedelta(minutes=5)
MIN_EMBED_TOKEN_TTL = timedelta(seconds=30)
MAX_EMBED_TOKEN_TTL = timedelta(minutes=15)
EMBED_BOOTSTRAP_TOKEN_TTL = timedelta(seconds=60)
MAX_EMBED_BROWSING_HOSTS = 200
_HOST_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_SIGNING_KEY_CONTEXT = b"skyvern-stream-embed-token-v1\0"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
_DEFAULT_PORTS = {"http": 80, "https": 443}


class EmbedPermission(StrEnum):
    view = "view"
    control = "control"


class InvalidEmbedToken(Exception):
    pass


@dataclass(frozen=True)
class EmbedTokenClaims:
    organization_id: str
    browser_session_id: str
    permission: EmbedPermission
    api_key_token_id: str
    parent_origin: str
    expires_at: datetime
    token_id: str
    viewer_ttl: timedelta


@dataclass(frozen=True)
class EmbedPolicy:
    # Empty means an embedded viewer may browse anywhere the session itself can reach.
    allowed_browsing_hosts: list[str] = field(default_factory=list)
    allow_file_uploads: bool = True


def _signing_keys() -> list[bytes]:
    # Derived rather than the secret itself, so an embed token can never verify as an API key and vice versa.
    return [
        hmac.new(secret.encode(), _SIGNING_KEY_CONTEXT, hashlib.sha256).digest()
        for secret in signing_secrets(SigningScope.api_only)
    ]


def _decode(token: str, options: dict[str, Any]) -> dict[str, Any]:
    *other_keys, last_key = _signing_keys()
    for key in other_keys:
        with suppress(InvalidSignatureError):
            return jwt.decode(token, key, algorithms=["HS256"], audience=EMBED_TOKEN_AUDIENCE, options=options)
    return jwt.decode(token, last_key, algorithms=["HS256"], audience=EMBED_TOKEN_AUDIENCE, options=options)


def normalize_parent_origin(origin: str) -> str:
    """Return `scheme://host[:port]`, or raise ValueError for anything that is not a bare https origin."""
    parts = urlsplit(origin.strip())
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or not host:
        raise ValueError("parent_origin must be an origin such as https://app.example.com")
    if parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise ValueError("parent_origin must not include a path, query or fragment")
    netloc_host = f"[{host}]" if ":" in host else host
    if parts.scheme == "http" and netloc_host in _LOOPBACK_HOSTS:
        pass
    elif parts.scheme != "https":
        raise ValueError("parent_origin must use https")
    try:
        port = parts.port
    except ValueError as e:
        raise ValueError("parent_origin has an invalid port") from e
    # Browsers omit a default port from MessageEvent.origin, so the stored origin must too.
    if port in {None, _DEFAULT_PORTS[parts.scheme]}:
        return f"{parts.scheme}://{netloc_host}"
    return f"{parts.scheme}://{netloc_host}:{port}"


def _ascii_host(host: str) -> str:
    # Non-transitional UTS #46, as browsers use; Python's "idna" codec would map faß.de to fass.de.
    return idna.encode(host, uts46=True, transitional=False).decode("ascii")


def normalize_browsing_host(pattern: str) -> str:
    """Return `example.com` or `*.example.com`; a bare host also matches its subdomains."""
    value = pattern.strip().lower().rstrip(".")
    wildcard = value.startswith("*.")
    host = value[2:] if wildcard else value
    try:
        host = _ascii_host(host)
    except UnicodeError as e:
        raise ValueError(f"{pattern!r} is not a valid host") from e
    labels = host.split(".")
    if len(labels) < 2 or not all(_HOST_LABEL.match(label) for label in labels):
        raise ValueError(f"{pattern!r} is not a valid host such as example.com or *.example.com")
    return f"*.{host}" if wildcard else host


def normalize_browsing_hosts(patterns: list[str]) -> list[str]:
    if len(patterns) > MAX_EMBED_BROWSING_HOSTS:
        raise ValueError(f"at most {MAX_EMBED_BROWSING_HOSTS} browsing hosts are allowed")
    return sorted({normalize_browsing_host(pattern) for pattern in patterns})


def is_browsing_host_allowed(host: str | None, allowed_hosts: list[str]) -> bool:
    if not allowed_hosts:
        return True
    if not host:
        return False
    host = host.lower().rstrip(".")
    try:
        # Patterns are stored in IDNA form, so a Unicode hostname must be compared the same way.
        host = _ascii_host(host)
    except UnicodeError:
        return False
    for pattern in allowed_hosts:
        base = pattern.removeprefix("*.")
        if host == base and not pattern.startswith("*."):
            return True
        if host.endswith("." + base):
            return True
    return False


def _encode(token_type: str, claims: dict[str, str | int], ttl: timedelta) -> tuple[str, datetime, str]:
    issued_at = datetime.now(UTC)
    expires_at = issued_at + ttl
    token_id = uuid.uuid4().hex
    token = jwt.encode(
        {
            **claims,
            "typ": token_type,
            "aud": EMBED_TOKEN_AUDIENCE,
            "iat": issued_at,
            "exp": expires_at,
            "jti": token_id,
        },
        _signing_keys()[0],
        algorithm="HS256",
    )
    return token, expires_at, token_id


def mint_embed_bootstrap_token(
    *,
    organization_id: str,
    browser_session_id: str,
    permission: EmbedPermission,
    api_key_token_id: str,
    parent_origin: str,
    viewer_ttl: timedelta = DEFAULT_EMBED_TOKEN_TTL,
) -> tuple[str, datetime]:
    """A one-minute, single-use token the embedded page trades for a viewer token."""
    if not MIN_EMBED_TOKEN_TTL <= viewer_ttl <= MAX_EMBED_TOKEN_TTL:
        raise ValueError("embed token lifetime is out of range")
    token, expires_at, _ = _encode(
        EMBED_BOOTSTRAP_TOKEN_TYPE,
        {
            "org": organization_id,
            "sid": browser_session_id,
            "perm": permission.value,
            "kid": api_key_token_id,
            "origin": normalize_parent_origin(parent_origin),
            "vttl": int(viewer_ttl.total_seconds()),
        },
        EMBED_BOOTSTRAP_TOKEN_TTL,
    )
    return token, expires_at


def mint_embed_viewer_token(bootstrap: EmbedTokenClaims) -> tuple[str, datetime]:
    token, expires_at, _ = _encode(
        EMBED_TOKEN_TYPE,
        {
            "org": bootstrap.organization_id,
            "sid": bootstrap.browser_session_id,
            "perm": bootstrap.permission.value,
            "kid": bootstrap.api_key_token_id,
            "origin": bootstrap.parent_origin,
        },
        bootstrap.viewer_ttl,
    )
    return token, expires_at


def _verify(token: str, token_type: str) -> EmbedTokenClaims:
    try:
        payload = _decode(
            token, {"require": ["exp", "iat", "aud", "typ", "jti", "org", "sid", "perm", "kid", "origin"]}
        )
    except PyJWTError as e:
        raise InvalidEmbedToken(type(e).__name__) from e
    if payload.get("typ") != token_type:
        raise InvalidEmbedToken("wrong token type")
    fields = (payload["org"], payload["sid"], payload["kid"], payload["origin"], payload["jti"])
    if not all(isinstance(value, str) and value for value in fields):
        raise InvalidEmbedToken("malformed claims")
    try:
        permission = EmbedPermission(payload["perm"])
    except ValueError as e:
        raise InvalidEmbedToken("unknown permission") from e
    viewer_ttl = DEFAULT_EMBED_TOKEN_TTL
    if token_type == EMBED_BOOTSTRAP_TOKEN_TYPE:
        vttl = payload.get("vttl")
        if not isinstance(vttl, int) or isinstance(vttl, bool):
            raise InvalidEmbedToken("malformed claims")
        viewer_ttl = timedelta(seconds=vttl)
        if not MIN_EMBED_TOKEN_TTL <= viewer_ttl <= MAX_EMBED_TOKEN_TTL:
            raise InvalidEmbedToken("malformed claims")
    return EmbedTokenClaims(
        organization_id=payload["org"],
        browser_session_id=payload["sid"],
        permission=permission,
        api_key_token_id=payload["kid"],
        parent_origin=payload["origin"],
        expires_at=datetime.fromtimestamp(payload["exp"], UTC),
        token_id=payload["jti"],
        viewer_ttl=viewer_ttl,
    )


def verify_embed_token(token: str) -> EmbedTokenClaims:
    return _verify(token, EMBED_TOKEN_TYPE)


def verify_embed_bootstrap_token(token: str) -> EmbedTokenClaims:
    return _verify(token, EMBED_BOOTSTRAP_TOKEN_TYPE)


class BrowserEmbedTokenType(StrEnum):
    ticket = "skyvern.browser_embed_ticket.v1"
    access = "skyvern.browser_embed_access.v1"
    resume = "skyvern.browser_embed_resume.v1"


@dataclass(frozen=True)
class BrowserEmbedClaims:
    organization_id: str
    browser_embed_id: str
    browser_session_id: str
    token_id: str
    expires_at: datetime


def mint_browser_embed_token(
    kind: BrowserEmbedTokenType, organization_id: str, browser_embed_id: str, browser_session_id: str = ""
) -> tuple[str, datetime]:
    claims: dict[str, str | int] = {"org": organization_id, "eid": browser_embed_id}
    if kind != BrowserEmbedTokenType.ticket:
        claims["sid"] = browser_session_id
    token, expires_at, _ = _encode(kind, claims, DEFAULT_EMBED_TOKEN_TTL)
    return token, expires_at


def verify_browser_embed_token(
    token: str, kind: BrowserEmbedTokenType, *, allow_expired: bool = False
) -> BrowserEmbedClaims:
    fields = ["org", "eid", "jti"]
    if kind != BrowserEmbedTokenType.ticket:
        fields.append("sid")
    try:
        payload = _decode(token, {"require": ["exp", "iat", "aud", "typ", *fields], "verify_exp": not allow_expired})
        if payload["typ"] != kind or not all(isinstance(payload[k], str) and payload[k] for k in fields):
            raise InvalidEmbedToken("Invalid browser embed claims")
        return BrowserEmbedClaims(
            payload["org"],
            payload["eid"],
            payload.get("sid", ""),
            payload["jti"],
            datetime.fromtimestamp(payload["exp"], UTC),
        )
    except (PyJWTError, ValueError, TypeError, OverflowError) as exc:
        raise InvalidEmbedToken(type(exc).__name__) from exc


def combined_embed_policy(organization: EmbedPolicy, embed: EmbedPolicy) -> EmbedPolicy | None:
    left, right = organization.allowed_browsing_hosts, embed.allowed_browsing_hosts
    hosts = left or right
    if left and right:
        common = set()
        for a in left:
            for b in right:
                x, y = a.removeprefix("*."), b.removeprefix("*.")
                if x == y:
                    common.add(a if a.startswith("*.") else b)
                elif x.endswith("." + y):
                    common.add(a)
                elif y.endswith("." + x):
                    common.add(b)
        if not common:
            return None
        hosts = sorted(common)
    return EmbedPolicy(hosts, organization.allow_file_uploads and embed.allow_file_uploads)
