import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Union

import jwt
from jwt.exceptions import InvalidAlgorithmError, InvalidKeyError, PyJWTError

from skyvern.config import settings

API_KEY_LIFETIME = timedelta(days=365 * 2)
_API_KEY_LOOKUP_DIGEST_CONTEXT = b"skyvern-api-key-lookup-v1\0"
_JTI_KEY_LOOKUP_DIGEST_CONTEXT = b"skyvern-api-key-exact-match-v1\0"
# An HS256 signature is 43 characters long, an HS512 signature 86.
_SIGNED_API_KEY = re.compile(r"[\w-]+\.([\w-]+)\.(?:[\w-]{43}|[\w-]{86})", re.ASCII)
_ORGANIZATION_ID = re.compile(r"o_[0-9]{1,20}")
# Wider than _ORGANIZATION_ID: an organization can be created with an id of its own.
_LOOKUP_ORGANIZATION_ID = re.compile(r"o_\w{1,64}", re.ASCII)
_JTI = re.compile(r"[0-9a-f]{32}")
_HS256_SIGNATURE_LENGTH = 43


class ApiKeyGeneration(StrEnum):
    legacy = "legacy"
    v2 = "v2"


@dataclass(frozen=True)
class ApiKeyHint:
    suffix: str
    claimed_organization_id: str | None


def api_key_hint(api_key: str) -> ApiKeyHint | None:
    """Identify an API key without revealing it; None for any string that is not shaped like one."""
    match = _SIGNED_API_KEY.fullmatch(api_key)
    if match is None:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(match[1] + "=" * (-len(match[1]) % 4)))
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    subject = payload.get("sub")
    claimed = subject if isinstance(subject, str) and _ORGANIZATION_ID.fullmatch(subject) else None
    return ApiKeyHint(suffix=api_key[-6:], claimed_organization_id=claimed)


def api_key_generation(payload: Mapping[str, object]) -> ApiKeyGeneration:
    return ApiKeyGeneration.v2 if isinstance(payload.get("jti"), str) and payload["jti"] else ApiKeyGeneration.legacy


def _algorithm_and_secret(token: str) -> tuple[str, str]:
    """Return the `alg` that a token names and the one secret that belongs to it. Raises PyJWTError for any other."""
    algorithm = jwt.get_unverified_header(token).get("alg")
    if algorithm == "HS512" and settings.API_KEY_SIGNING_SECRET is not None:
        return algorithm, settings.API_KEY_SIGNING_SECRET.get_secret_value()
    if algorithm == "HS256":
        return algorithm, settings.SECRET_KEY
    raise InvalidAlgorithmError("The specified alg value is not allowed")


def decode_signed_token(token: str) -> dict[str, Any]:
    """Return the claims of an API key or session token after checking its signature, not its expiry.

    Raises PyJWTError when the token is not valid.
    """
    algorithm, secret = _algorithm_and_secret(token)
    return jwt.decode(token, secret, algorithms=[algorithm], options={"verify_exp": False})


def unverified_jti_key_claims(token: str) -> dict[str, Any] | None:
    """Return the claims of an HS256 API key that has a jti without checking its signature; None for any other token.

    The random jti makes such a key impossible to guess, so a stored key that equals it proves the claims. Nothing else
    does. A key without a jti can be rebuilt by anyone who holds SECRET_KEY, so it is never returned here.
    """
    if _SIGNED_API_KEY.fullmatch(token) is None or len(token.rpartition(".")[2]) != _HS256_SIGNATURE_LENGTH:
        return None
    try:
        if jwt.get_unverified_header(token).get("alg") != "HS256":
            return None
        claims = jwt.decode(token, options={"verify_signature": False})
    except PyJWTError:
        return None
    if claims.keys() != {"exp", "sub", "jti"}:
        return None
    subject, jti, expires_at = claims["sub"], claims["jti"], claims["exp"]
    if not isinstance(subject, str) or _LOOKUP_ORGANIZATION_ID.fullmatch(subject) is None:
        return None
    if type(expires_at) is not int:
        return None
    return claims if isinstance(jti, str) and _JTI.fullmatch(jti) else None


def api_key_generation_from_token(token: str) -> ApiKeyGeneration | None:
    try:
        payload = decode_signed_token(token)
    except PyJWTError:
        return None
    return api_key_generation(payload)


def _normalize_numbers(x: Any) -> Any:
    if isinstance(x, float):
        return int(x) if x.is_integer() else x
    if isinstance(x, dict):
        return {k: _normalize_numbers(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_normalize_numbers(v) for v in x]
    return x


def _normalize_json_dumps(payload: dict) -> str:
    return json.dumps(_normalize_numbers(payload), separators=(",", ":"), ensure_ascii=False)


# Published defaults: anyone can sign API keys with them. The settings default "PLACEHOLDER" still boots, for local
# development and the default Docker setup; deployment templates' placeholders do not.
_DEFAULT_SECRET_KEY: str = type(settings).model_fields["SECRET_KEY"].default
PUBLIC_SECRET_KEYS = frozenset({"", _DEFAULT_SECRET_KEY.lower(), "secret_placeholder"})


def secret_key_is_public(secret_key: str) -> bool:
    return secret_key.strip().lower() in PUBLIC_SECRET_KEYS


def assert_signing_key_usable() -> None:
    if secret_key_is_public(settings.SECRET_KEY) and settings.SECRET_KEY != _DEFAULT_SECRET_KEY:
        raise RuntimeError("SECRET_KEY is a published placeholder; set it to a long random string")
    # PyJWT >= 2.14 refuses HMAC keys shaped like PEM, SSH or JWK material. Fail at boot
    # rather than rejecting every API key at request time.
    try:
        jwt.encode({"sub": "startup-check"}, settings.SECRET_KEY, algorithm=settings.SIGNATURE_ALGORITHM)
    except InvalidKeyError as e:
        raise RuntimeError("SECRET_KEY looks like asymmetric key material; use a plain random string") from e
    if settings.API_KEY_SIGNING_SECRET is not None:
        _assert_api_key_signing_secret_usable(settings.API_KEY_SIGNING_SECRET.get_secret_value())
    _assert_scoped_signing_secrets_usable()


def _assert_api_key_signing_secret_usable(secret: str) -> None:
    if secret == settings.SECRET_KEY:
        raise RuntimeError("API_KEY_SIGNING_SECRET must differ from SECRET_KEY")
    if len(secret.encode()) < hashlib.sha512().digest_size:
        raise RuntimeError("API_KEY_SIGNING_SECRET must be a random string of at least 64 bytes")
    try:
        jwt.encode({"sub": "startup-check"}, secret, algorithm="HS512")
    except InvalidKeyError as e:
        raise RuntimeError(
            "API_KEY_SIGNING_SECRET looks like asymmetric key material; use a plain random string"
        ) from e


def _assert_scoped_signing_secrets_usable() -> None:
    seen = (
        {settings.API_KEY_SIGNING_SECRET.get_secret_value()} if settings.API_KEY_SIGNING_SECRET is not None else set()
    )
    for name, configured in (
        ("API_ONLY_SIGNING_SECRET", settings.API_ONLY_SIGNING_SECRET),
        ("SHARED_SIGNING_SECRET", settings.SHARED_SIGNING_SECRET),
    ):
        if configured is None:
            continue
        secret = configured.get_secret_value()
        if len(secret.encode()) < hashlib.sha256().digest_size:
            raise RuntimeError(f"{name} must be a random string of at least 32 bytes")
        if secret in seen:
            raise RuntimeError(f"{name} must differ from the other signing secrets")
        seen.add(secret)


def create_access_token(
    subject: Union[str, Any],
    expires_delta: timedelta | None = None,
    token_type: str | None = None,
) -> str:
    if expires_delta is not None:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(
            minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES,
        )
    # jti keeps two keys minted for the same subject in the same second distinct.
    to_encode = {"exp": expire, "sub": str(subject), "jti": uuid.uuid4().hex}
    if token_type is not None:
        to_encode["token_type"] = token_type
    encoded_jwt = jwt.encode(
        to_encode,
        settings.SECRET_KEY,
        algorithm=settings.SIGNATURE_ALGORITHM,
    )
    return encoded_jwt


def _keyed_lookup_digest(api_key: str, secret: str) -> str:
    return hmac.new(secret.encode(), _API_KEY_LOOKUP_DIGEST_CONTEXT + api_key.encode(), hashlib.sha256).hexdigest()


def api_key_lookup_digest(api_key: str) -> str:
    """Return the digest to store with a key that has a jti, so that the key can be found without decrypting others."""
    algorithm, secret = _algorithm_and_secret(api_key)
    if algorithm == "HS256":
        # It needs no secret, so it outlives SECRET_KEY: a random jti makes the key unguessable, and a key without one is
        # never accepted for its digest alone.
        return hashlib.sha256(_JTI_KEY_LOOKUP_DIGEST_CONTEXT + api_key.encode()).hexdigest()
    return _keyed_lookup_digest(api_key, secret)


def stored_api_key_lookup_digests(api_key: str) -> tuple[str, ...]:
    """Return every digest that a stored key may carry, the current one first."""
    algorithm, secret = _algorithm_and_secret(api_key)
    digest = api_key_lookup_digest(api_key)
    return (digest, _keyed_lookup_digest(api_key, secret)) if algorithm == "HS256" else (digest,)


def api_key_lifecycle(api_key: str) -> tuple[datetime, str] | None:
    """Return persisted lifecycle fields for a signed v2 API key."""
    try:
        payload = decode_signed_token(api_key)
    except PyJWTError:
        return None
    expires_at = payload.get("exp")
    if (
        api_key_generation(payload) is not ApiKeyGeneration.v2
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
    ):
        return None
    try:
        stored_expiry = datetime.fromtimestamp(expires_at, UTC).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None
    return stored_expiry, api_key_lookup_digest(api_key)


def generate_skyvern_signature(
    payload: str,
    api_key: str,
) -> str:
    """
    Generate Skyvern signature.

    :param payload: the request body
    :param api_key: the Skyvern api key

    :return: the Skyvern signature
    """
    hash_obj = hmac.new(api_key.encode("utf-8"), msg=payload.encode("utf-8"), digestmod=hashlib.sha256)
    return hash_obj.hexdigest()


@dataclass
class WebhookSignature:
    timestamp: str
    signature: str
    signed_payload: str
    headers: dict[str, str]


def generate_skyvern_webhook_signature(payload: dict, api_key: str) -> WebhookSignature:
    payload_str = _normalize_json_dumps(payload)
    signature = generate_skyvern_signature(payload=payload_str, api_key=api_key)
    # Not datetime.utcnow().timestamp(): .timestamp() reads a naive datetime as local time, hours off outside UTC.
    timestamp = str(int(time.time()))
    return WebhookSignature(
        timestamp=timestamp,
        signature=signature,
        signed_payload=payload_str,
        headers={
            "x-skyvern-timestamp": timestamp,
            "x-skyvern-signature": signature,
            "Content-Type": "application/json",
        },
    )
