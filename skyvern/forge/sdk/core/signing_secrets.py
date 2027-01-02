"""The secrets behind signed tokens and keyed digests, except API keys.

A use belongs either to the API alone or to the API and its workers. Each group has an optional secret of its own;
without it, the group uses SECRET_KEY.
"""

import hashlib
import hmac
from enum import Enum

from pydantic import SecretStr

from skyvern.config import settings
from skyvern.forge.sdk.core.security import secret_key_is_public


class SigningScope(Enum):
    api_only = "API_ONLY_SIGNING_SECRET"
    shared = "SHARED_SIGNING_SECRET"


def scope_secret(scope: SigningScope) -> str | None:
    """Return the group's own secret, or None while it has none."""
    configured: SecretStr | None = (
        settings.API_ONLY_SIGNING_SECRET if scope is SigningScope.api_only else settings.SHARED_SIGNING_SECRET
    )
    return configured.get_secret_value() if configured is not None else None


def signing_secrets(scope: SigningScope) -> tuple[str, ...]:
    """Return every secret that may have signed a value of this group. The first one signs new values."""
    own = scope_secret(scope)
    if own is None:
        return (settings.SECRET_KEY,)
    if own == settings.SECRET_KEY or secret_key_is_public(settings.SECRET_KEY):
        return (own,)
    return (own, settings.SECRET_KEY) if settings.SIGN_WITH_SCOPED_SECRETS else (settings.SECRET_KEY, own)


def keyed_digest(scope: SigningScope, message: bytes) -> str:
    return _digest(signing_secrets(scope)[0], message)


def stored_digests(scope: SigningScope, message: bytes) -> tuple[str, ...]:
    """Return every digest of `message` that may be stored, the one we would store now first.

    Only for comparing with a digest that we stored ourselves. PREVIOUS_DIGEST_SECRET must never check anything that a
    client or another process sends.
    """
    secrets = signing_secrets(scope)
    if settings.PREVIOUS_DIGEST_SECRET is not None:
        secrets += (settings.PREVIOUS_DIGEST_SECRET.get_secret_value(),)
    return tuple(_digest(secret, message) for secret in dict.fromkeys(secrets))


def _digest(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
