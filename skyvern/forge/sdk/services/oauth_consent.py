"""Binds an OAuth consent challenge to the caller that started it.

The provider echoes ``state`` back to whichever browser completes consent, so ``state``
alone only proves the challenge is live — not that the caller redeeming it is the one who
asked for it. Storing the derived nonce instead of the raw ``state`` makes that binding a
property of the lookup: the callback re-derives the nonce from its own caller identity, and
a challenge started by someone else simply resolves to a row that does not exist.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from skyvern.config import settings
from skyvern.forge.sdk.core.signing_secrets import SigningScope, scope_secret, signing_secrets

# Callers with no resolvable user (raw API key, no UI session) share this binding; they
# already hold org-wide credentials, so there is no narrower identity to bind them to.
_UNIDENTIFIED_INITIATOR = "\x00unidentified"
# Marks a state whose nonce is made with API_ONLY_SIGNING_SECRET, so the callback picks the same secret even if the
# signer changed in between. A state from token_urlsafe never contains a dot.
_API_ONLY_SECRET_STATE_PREFIX = "2."


def generate_consent_state() -> str:
    """Mint the unguessable ``state`` handed to the OAuth provider."""
    own_secret = signing_secrets(SigningScope.api_only)[0] == scope_secret(SigningScope.api_only)
    return f"{_API_ONLY_SECRET_STATE_PREFIX if own_secret else ''}{secrets.token_urlsafe(32)}"


def consent_nonce(state: str, initiator_id: str | None) -> str:
    """Derive the consent nonce stored against ``state`` for the caller that started the flow.

    An empty, unknown, or foreign ``state`` derives a nonce that was never stored, so every
    such callback fails the lookup instead of falling through to the token exchange.
    """
    material = f"{initiator_id or _UNIDENTIFIED_INITIATOR}\x00{state}".encode()
    own_secret = scope_secret(SigningScope.api_only) if state.startswith(_API_ONLY_SECRET_STATE_PREFIX) else None
    return hmac.new((own_secret or settings.SECRET_KEY).encode(), material, hashlib.sha256).hexdigest()
