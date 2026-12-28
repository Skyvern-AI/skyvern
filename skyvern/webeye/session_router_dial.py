"""How Skyvern's own services dial a browser session through the session router.

The router authenticates an ``x-api-key`` header naming the session's organization. The address
carries no credential: a token left in the URL could only ever be a second, weaker way in.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from skyvern.exceptions import APIKeyNotFound
from skyvern.forge import app
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.webeye.cdp_connection import is_managed_session_router_cdp_url
from skyvern.webeye.cdp_credentials import session_router_session_id, session_router_url_without_credentials


@dataclass(frozen=True)
class SessionRouterDial:
    url: str
    api_key: str = field(repr=False)

    @property
    def headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key}


async def resolve_session_router_api_key(organization_id: str) -> str:
    """The organization's API key, read at every dial so a reconnect after a key rotation uses the new key."""
    api_key = await app.AGENT_FUNCTION.resolve_org_api_key(organization_id)
    if api_key is None:
        token = await app.DATABASE.organizations.get_valid_org_auth_token(
            organization_id, OrganizationAuthTokenType.api.value
        )
        api_key = token.token if token is not None else None
    if not api_key:
        raise APIKeyNotFound(organization_id)
    return api_key


async def session_router_dial(
    browser_address: str, organization_id: str, *, browser_session_id: str | None = None
) -> SessionRouterDial:
    """The credential-free router address and the organization's API key header.

    The legacy ``/{session_id}/{routing_token}/devtools/browser/{id}`` shape keeps its path: only the
    self-hosted session router serves it, and that router finds the session's task from the signed
    routing token in the path.
    """
    if session_router_session_id(browser_address) is not None:
        url = session_router_url_without_credentials(browser_address)
    elif is_managed_session_router_cdp_url(browser_address, browser_session_id):
        url = browser_address
    else:
        raise ValueError("Not a session-router address")
    return SessionRouterDial(url=url, api_key=await resolve_session_router_api_key(organization_id))
