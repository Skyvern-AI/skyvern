"""Short-lived credentials that let a page embedded in another site stream one browser session."""

import hashlib
import hmac
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from urllib.parse import urlsplit

import idna
import jwt
from jwt.exceptions import PyJWTError

from skyvern.config import settings

EMBED_TOKEN_TYPE = "skyvern.stream_embed.v1"
EMBED_BOOTSTRAP_TOKEN_TYPE = "skyvern.stream_embed_bootstrap.v1"
EMBED_TOKEN_AUDIENCE = "skyvern-stream-embed"
DEFAULT_EMBED_TOKEN_TTL = timedelta(minutes=5)
MIN_EMBED_TOKEN_TTL = timedelta(seconds=30)
MAX_EMBED_TOKEN_TTL = timedelta(minutes=15)
EMBED_BOOTSTRAP_TOKEN_TTL = timedelta(seconds=60)
MAX_EMBED_ALLOWED_ORIGINS = 20
MAX_EMBED_BROWSING_HOSTS = 50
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
    allowed_parent_origins: list[str] = field(default_factory=list)
    # Empty means an embedded viewer may browse anywhere the session itself can reach.
    allowed_browsing_hosts: list[str] = field(default_factory=list)
    allow_file_uploads: bool = True


def _signing_key() -> bytes:
    # Derived rather than SECRET_KEY itself, so an embed token can never verify as an API key and vice versa.
    return hmac.new(settings.SECRET_KEY.encode(), _SIGNING_KEY_CONTEXT, hashlib.sha256).digest()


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


def normalize_allowed_parent_origins(origins: list[str]) -> list[str]:
    if len(origins) > MAX_EMBED_ALLOWED_ORIGINS:
        raise ValueError(f"at most {MAX_EMBED_ALLOWED_ORIGINS} embed origins are allowed")
    return sorted({normalize_parent_origin(origin) for origin in origins})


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
        _signing_key(),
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
        payload = jwt.decode(
            token,
            _signing_key(),
            algorithms=["HS256"],
            audience=EMBED_TOKEN_AUDIENCE,
            options={"require": ["exp", "iat", "aud", "typ", "jti", "org", "sid", "perm", "kid", "origin"]},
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
