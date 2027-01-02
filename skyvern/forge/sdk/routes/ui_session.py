from typing import Annotated

from fastapi import Header, Request, Response
from pydantic import BaseModel

from skyvern.forge import app
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.services.org_auth_service import extract_bearer_token, resolve_org_from_api_key
from skyvern.forge.sdk.services.org_auth_token_service import create_org_ui_session_token
from skyvern.forge.sdk.services.route_authorization import note_api_key_client


class UISessionTokenResponse(BaseModel):
    token: str
    expires_at: int


@legacy_base_router.post(
    "/ui-session",
    response_model=UISessionTokenResponse,
    include_in_schema=False,
)
@base_router.post(
    "/ui-session",
    response_model=UISessionTokenResponse,
    include_in_schema=False,
)
async def create_ui_session_token(
    request: Request,
    response: Response,
    x_api_key: Annotated[str, Header()],
    authorization: Annotated[str | None, Header()] = None,
) -> UISessionTokenResponse:
    validation = await resolve_org_from_api_key(
        x_api_key,
        app.DATABASE,
        token_types=(OrganizationAuthTokenType.api,),
    )
    organization_id = validation.organization.organization_id
    # This route sets no request principal, so the route authorization dependency does not see the key.
    note_api_key_client(request, organization_id, validation.token.id)
    await app.AGENT_FUNCTION.authorize_ui_session_mint(organization_id, extract_bearer_token(authorization))
    auth_token, expires_at = await create_org_ui_session_token(organization_id)
    response.headers["Cache-Control"] = "no-store"
    return UISessionTokenResponse(token=auth_token.token, expires_at=expires_at)
