from collections.abc import Callable
from typing import Any

import pytest
from jwt.exceptions import PyJWTError
from mcp.server.request_state import InvalidRequestState
from pydantic import SecretStr

from skyvern.cli.core.page_read import CursorError, paginate_content
from skyvern.cli.mcp_tools import _request_state_security
from skyvern.config import settings
from skyvern.forge.sdk.core.security import create_access_token, decode_signed_token
from skyvern.forge.sdk.schemas.organizations import OrganizationAuthTokenType
from skyvern.forge.sdk.services.oauth_consent import consent_nonce, generate_consent_state
from skyvern.forge.sdk.services.stream_embed_token import (
    BrowserEmbedTokenType,
    InvalidEmbedToken,
    mint_browser_embed_token,
    verify_browser_embed_token,
)

_OLD, _NEW = "old-secret-" * 4, "new-secret-" * 4
_BEFORE: dict[str, Any] = {
    "SECRET_KEY": _OLD,
    "API_ONLY_SIGNING_SECRET": None,
    "SIGN_WITH_SCOPED_SECRETS": False,
    "PREVIOUS_DIGEST_SECRET": None,
}
_ACCEPTS_BOTH = {**_BEFORE, "API_ONLY_SIGNING_SECRET": SecretStr(_NEW)}
_SIGNS_NEW = {**_ACCEPTS_BOTH, "SIGN_WITH_SCOPED_SECRETS": True}
_OLD_ONLY_FOR_DIGESTS = {**_SIGNS_NEW, "SECRET_KEY": _NEW, "PREVIOUS_DIGEST_SECRET": SecretStr(_OLD)}


def _consent() -> tuple[str, str]:
    state = generate_consent_state()
    return state, consent_nonce(state, "user_1")


def _cursor(cursor: str | None = None) -> str | None:
    return paginate_content("x" * 150_000, binding=(1,), max_chars=50_000, cursor=cursor)["cursor_next"]


@pytest.mark.parametrize(
    ("sign", "check", "has_own_secret"),
    [
        (lambda: create_access_token("o_1"), decode_signed_token, False),
        (
            lambda: create_access_token("o_1", token_type=OrganizationAuthTokenType.ui_session.value),
            decode_signed_token,
            False,
        ),
        (
            lambda: mint_browser_embed_token(BrowserEmbedTokenType.ticket, "o_1", "embed_1")[0],
            lambda token: verify_browser_embed_token(token, BrowserEmbedTokenType.ticket),
            True,
        ),
        (_consent, lambda consent: {consent[1]: True}[consent_nonce(consent[0], "user_1")], True),
        (
            lambda: _request_state_security().codec.seal(b"state"),
            lambda sealed: _request_state_security().codec.unseal(sealed),
            True,
        ),
        (_cursor, _cursor, True),
    ],
    ids=["api_key", "ui_session", "embed_token", "oauth_consent", "mcp_request_state", "page_cursor"],
)
def test_a_signature_survives_each_step_of_the_switch_and_ends_with_the_old_secret(
    monkeypatch: pytest.MonkeyPatch, sign: Callable[[], Any], check: Callable[[Any], object], has_own_secret: bool
) -> None:
    """A deploy of one step of the switch logs people out, or the old secret still opens something after the last one."""

    def accepted(signer: dict[str, Any], checker: dict[str, Any]) -> bool:
        for name, value in signer.items():
            monkeypatch.setattr(settings, name, value)
        signed = sign()
        for name, value in checker.items():
            monkeypatch.setattr(settings, name, value)
        try:
            check(signed)
        except (PyJWTError, InvalidEmbedToken, InvalidRequestState, CursorError, KeyError):
            return False
        return True

    for step, next_step in ((_BEFORE, _ACCEPTS_BOTH), (_ACCEPTS_BOTH, _SIGNS_NEW)):
        assert accepted(step, next_step) and accepted(next_step, step)
    assert not accepted(_BEFORE, _OLD_ONLY_FOR_DIGESTS)
    assert not accepted(_ACCEPTS_BOTH, _OLD_ONLY_FOR_DIGESTS)
    assert accepted(_SIGNS_NEW, _OLD_ONLY_FOR_DIGESTS) is has_own_secret
