"""Short-lived credentials that let a page embedded in another site stream one browser session."""

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from urllib.parse import urlsplit

import jwt
from jwt.exceptions import PyJWTError

from skyvern.config import settings

EMBED_TOKEN_TYPE = "skyvern.stream_embed.v1"
EMBED_TOKEN_AUDIENCE = "skyvern-stream-embed"
DEFAULT_EMBED_TOKEN_TTL = timedelta(minutes=5)
MIN_EMBED_TOKEN_TTL = timedelta(seconds=30)
MAX_EMBED_TOKEN_TTL = timedelta(minutes=15)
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


def mint_embed_token(
    *,
    organization_id: str,
    browser_session_id: str,
    permission: EmbedPermission,
    api_key_token_id: str,
    parent_origin: str,
    ttl: timedelta = DEFAULT_EMBED_TOKEN_TTL,
) -> tuple[str, datetime]:
    if not MIN_EMBED_TOKEN_TTL <= ttl <= MAX_EMBED_TOKEN_TTL:
        raise ValueError("embed token lifetime is out of range")
    issued_at = datetime.now(UTC)
    expires_at = issued_at + ttl
    token = jwt.encode(
        {
            "typ": EMBED_TOKEN_TYPE,
            "aud": EMBED_TOKEN_AUDIENCE,
            "org": organization_id,
            "sid": browser_session_id,
            "perm": permission.value,
            "kid": api_key_token_id,
            "origin": normalize_parent_origin(parent_origin),
            "iat": issued_at,
            "exp": expires_at,
            "jti": uuid.uuid4().hex,
        },
        _signing_key(),
        algorithm="HS256",
    )
    return token, expires_at


def verify_embed_token(token: str) -> EmbedTokenClaims:
    try:
        payload = jwt.decode(
            token,
            _signing_key(),
            algorithms=["HS256"],
            audience=EMBED_TOKEN_AUDIENCE,
            options={"require": ["exp", "iat", "aud", "typ", "org", "sid", "perm", "kid", "origin"]},
        )
    except PyJWTError as e:
        raise InvalidEmbedToken(type(e).__name__) from e
    if payload.get("typ") != EMBED_TOKEN_TYPE:
        raise InvalidEmbedToken("wrong token type")
    fields = (payload["org"], payload["sid"], payload["kid"], payload["origin"])
    if not all(isinstance(value, str) and value for value in fields):
        raise InvalidEmbedToken("malformed claims")
    try:
        permission = EmbedPermission(payload["perm"])
    except ValueError as e:
        raise InvalidEmbedToken("unknown permission") from e
    return EmbedTokenClaims(
        organization_id=payload["org"],
        browser_session_id=payload["sid"],
        permission=permission,
        api_key_token_id=payload["kid"],
        parent_origin=payload["origin"],
        expires_at=datetime.fromtimestamp(payload["exp"], UTC),
    )
