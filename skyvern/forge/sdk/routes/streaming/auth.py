"""
Streaming auth.
"""

import typing as t

import structlog
from fastapi import HTTPException, WebSocket, status
from websockets.exceptions import ConnectionClosedOK

from skyvern.forge import app
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.services.org_auth_service import apply_request_org_context, get_current_org
from skyvern.forge.sdk.services.request_principal import get_request_principal, resolve_request_principal
from skyvern.forge.sdk.services.stream_embed_token import (
    BrowserEmbedClaims,
    BrowserEmbedTokenType,
    EmbedPermission,
    EmbedTokenClaims,
    InvalidEmbedToken,
    verify_browser_embed_token,
    verify_embed_token,
)

LOG = structlog.get_logger()

EXPECTED_AUTH_FAILURE_STATUS_CODES = frozenset({status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN})

STREAM_SUBPROTOCOL = "skyvern.v1"
_BEARER_SUBPROTOCOL_PREFIX = "bearer."
_APIKEY_SUBPROTOCOL_PREFIX = "apikey."
_EMBED_SUBPROTOCOL_PREFIX = "embed."


class StreamCredentials(t.NamedTuple):
    apikey: str | None
    # Full `Authorization` header value (`Bearer <jwt>`), as `get_current_org` expects.
    authorization: str | None
    subprotocol: str | None
    embed_token: str | None = None


def credentials_from_websocket(websocket: WebSocket) -> StreamCredentials:
    """Read the stream credential from `Sec-WebSocket-Protocol`.

    Browsers cannot set headers on a WebSocket handshake, so the web app offers
    `skyvern.v1, bearer.<jwt>` / `apikey.<key>` as subprotocols. The credential never travels in the
    URL: load balancer access logs record full URLs, which would persist an org API key (HIPAA).
    """
    apikey: str | None = None
    authorization: str | None = None
    subprotocol: str | None = None
    embed_token: str | None = None
    for item in websocket.headers.get("sec-websocket-protocol", "").split(","):
        item = item.strip()
        if item == STREAM_SUBPROTOCOL:
            subprotocol = STREAM_SUBPROTOCOL
        elif item.startswith(_BEARER_SUBPROTOCOL_PREFIX) and len(item) > len(_BEARER_SUBPROTOCOL_PREFIX):
            authorization = f"Bearer {item[len(_BEARER_SUBPROTOCOL_PREFIX) :]}"
        elif item.startswith(_APIKEY_SUBPROTOCOL_PREFIX) and len(item) > len(_APIKEY_SUBPROTOCOL_PREFIX):
            apikey = item[len(_APIKEY_SUBPROTOCOL_PREFIX) :]
        elif item.startswith(_EMBED_SUBPROTOCOL_PREFIX) and len(item) > len(_EMBED_SUBPROTOCOL_PREFIX):
            embed_token = item[len(_EMBED_SUBPROTOCOL_PREFIX) :]

    return StreamCredentials(apikey, authorization, subprotocol, embed_token)


def require_client_id(client_id: str | None, **log_kwargs: t.Any) -> bool:
    if client_id:
        return True
    LOG.error("No client_id provided", **log_kwargs)
    return False


async def _close_unauthenticated(websocket: WebSocket, **log_kwargs: t.Any) -> None:
    try:
        await websocket.close(code=1002)
    except ConnectionClosedOK:
        LOG.info("WebSocket connection closed due to invalid credentials.", **log_kwargs)


async def folder_access_denied(websocket: WebSocket, action: str, resource: t.Mapping[str, str | None]) -> bool:
    """Close the stream when the caller's workflow folders do not cover the run behind it."""
    principal = get_request_principal()
    try:
        # The evaluator judges one identifier per call, so each id behind the stream is checked on its own.
        for key, value in resource.items():
            if value:
                await app.AGENT_FUNCTION.enforce_folder_access(principal, action, {key: value})
                if key == "browser_session_id":
                    await app.AGENT_FUNCTION.enforce_browser_session_credential_use(principal, value)
                elif key == "workflow_run_id":
                    await app.AGENT_FUNCTION.enforce_workflow_run_credential_use(principal, value)
                    await app.AGENT_FUNCTION.enforce_run_stream_view(principal, value)
                elif key == "task_id":
                    try:
                        organization_id = principal.organization_id if principal else None
                        task = await app.DATABASE.tasks.get_task(value, organization_id=organization_id)
                        if task is None:
                            continue
                        if task.workflow_run_id:
                            await app.AGENT_FUNCTION.enforce_workflow_run_credential_use(
                                principal, task.workflow_run_id
                            )
                            await app.AGENT_FUNCTION.enforce_run_stream_view(principal, task.workflow_run_id)
                        session = await app.DATABASE.browser_sessions.get_persistent_browser_session_by_runnable_id(
                            value, organization_id=task.organization_id
                        )
                        if session:
                            await app.AGENT_FUNCTION.enforce_browser_session_credential_use(
                                principal, session.persistent_browser_session_id
                            )
                    except (HTTPException, PermissionError):
                        raise
                    except Exception as exc:
                        LOG.warning(
                            "Task stream credential authorization failed; denying",
                            task_id=value,
                            exc_info=True,
                        )
                        raise PermissionError("credential not accessible") from exc
    except (HTTPException, PermissionError):
        LOG.info("Rejecting streaming connection outside the caller's workflow folders.", action=action)
        try:
            await websocket.close(code=4403)
        except ConnectionClosedOK:
            pass
        return True
    return False


def browser_embed_pass(credentials: StreamCredentials, session_id: str) -> BrowserEmbedClaims | None:
    if not credentials.embed_token or credentials.apikey or credentials.authorization:
        return None
    try:
        claims = verify_browser_embed_token(credentials.embed_token, BrowserEmbedTokenType.access)
    except InvalidEmbedToken:
        return None
    return claims if claims.browser_session_id == session_id else None


async def browser_embed_open(claims: BrowserEmbedClaims, *, connected: bool = False) -> bool:
    # Watching keeps a browser in use, so a ban must end the picture before the browser can close.
    if await app.AGENT_FUNCTION.is_organization_closed(claims.organization_id):
        return False
    if connected:
        # A page that sleeps in a background tab sends no renewal, so its open connection counts as seen.
        return await app.DATABASE.browser_embeds.touch(claims) is not None
    return await app.DATABASE.browser_embeds.stream_policy(claims) is not None


async def bind_embed_token_principal(claims: EmbedTokenClaims) -> bool:
    """Bind the minting API key as the principal, re-resolved each time so revoking the key ends its embeds."""
    try:
        organization = await app.DATABASE.organizations.get_organization(claims.organization_id)
        if organization is None:
            return False
        minting_key = await app.DATABASE.organizations.get_org_api_auth_token_by_id(
            claims.organization_id, claims.api_key_token_id
        )
        if (
            minting_key is None
            or not minting_key.valid
            or (minting_key.expires_at is not None and minting_key.expires_at <= naive_utc_now())
        ):
            LOG.info("Rejecting embed token whose minting key was revoked or expired.")
            return False
        apply_request_org_context(organization)
        await resolve_request_principal(
            claims.organization_id,
            api_key_type=OrganizationAuthTokenType.api,
            api_key_token_id=claims.api_key_token_id,
        )
    except HTTPException as exc:
        LOG.info("Rejecting embed token whose minting key is no longer valid.", status_code=exc.status_code)
        return False
    except Exception:
        LOG.warning("Embed token principal lookup failed; denying", exc_info=True)
        return False
    return True


async def organization_from_embed_token(
    embed_token: str,
    *,
    browser_session_id: str | None,
    required_permission: EmbedPermission,
) -> str | None:
    try:
        claims = verify_embed_token(embed_token)
    except InvalidEmbedToken as exc:
        LOG.info("Rejecting stream with an invalid embed token.", reason=str(exc))
        return None
    if browser_session_id is None or claims.browser_session_id != browser_session_id:
        LOG.info("Rejecting embed token used for another browser session.", browser_session_id=browser_session_id)
        return None
    if required_permission == EmbedPermission.control and claims.permission != EmbedPermission.control:
        LOG.info("Rejecting view-only embed token on an input channel.", browser_session_id=browser_session_id)
        return None
    if not await bind_embed_token_principal(claims):
        return None
    return claims.organization_id


def embed_permission_for_folder_action(folder_action: str) -> EmbedPermission:
    return EmbedPermission.view if folder_action == "workflow_run.read" else EmbedPermission.control


async def auth(
    websocket: WebSocket,
    *,
    folder_action: str,
    folder_resource: t.Mapping[str, str | None],
    allow_embed: bool = False,
    **log_kwargs: t.Any,
) -> str | None:
    """
    Accepts the websocket connection.

    Authenticates the user; cannot proceed with WS connection if an organization_id cannot be
    determined.
    """

    credentials = credentials_from_websocket(websocket)
    try:
        await websocket.accept(subprotocol=credentials.subprotocol)
        if not credentials.authorization and not credentials.apikey and not credentials.embed_token:
            await websocket.close(code=1002)
            return None
    except ConnectionClosedOK:
        LOG.info("WebSocket connection closed cleanly.", **log_kwargs)
        return None

    if credentials.embed_token:
        other_resources = {key: value for key, value in folder_resource.items() if key != "browser_session_id"}
        organization_id = None
        if not allow_embed:
            LOG.info("Rejecting embed token on a channel that does not accept embeds.", **log_kwargs)
        elif not credentials.authorization and not credentials.apikey and not any(other_resources.values()):
            organization_id = await organization_from_embed_token(
                credentials.embed_token,
                browser_session_id=folder_resource.get("browser_session_id"),
                required_permission=embed_permission_for_folder_action(folder_action),
            )
        if organization_id is None:
            await _close_unauthenticated(websocket, **log_kwargs)
            return None
        if await folder_access_denied(websocket, folder_action, folder_resource):
            return None
        return organization_id

    try:
        organization = await get_current_org(x_api_key=credentials.apikey, authorization=credentials.authorization)
        organization_id = organization.organization_id

        if not organization_id:
            await websocket.close(code=1002)
            return None
    except HTTPException as exc:
        if exc.status_code in EXPECTED_AUTH_FAILURE_STATUS_CODES:
            LOG.warning(
                "Rejecting streaming connection with invalid credentials.",
                status_code=exc.status_code,
                detail=exc.detail,
                **log_kwargs,
            )
        else:
            LOG.exception("Error occurred while retrieving organization information.", **log_kwargs)
        await _close_unauthenticated(websocket, **log_kwargs)
        return None
    except Exception:
        LOG.exception("Error occurred while retrieving organization information.", **log_kwargs)
        await _close_unauthenticated(websocket, **log_kwargs)
        return None

    if await folder_access_denied(websocket, folder_action, folder_resource):
        return None
    return organization_id
