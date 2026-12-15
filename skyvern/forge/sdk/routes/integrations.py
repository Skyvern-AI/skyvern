from typing import Annotated, Any

from fastapi import Depends

from skyvern.forge import app
from skyvern.forge.sdk.integrations.catalog import (
    integration_entries,
    integration_entries_for_org,
    integrations_for_org,
    page_payload,
    status_payload,
)
from skyvern.forge.sdk.routes.google_drive import google_drive_router
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.services.request_principal import get_request_principal, human_user_id


@base_router.get("/integrations", include_in_schema=False)
@legacy_base_router.get("/integrations", include_in_schema=False)
async def list_integrations(
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
) -> list[dict[str, Any]]:
    user_id = human_user_id(get_request_principal(), current_org.organization_id)
    entries = await integration_entries_for_org(current_org.organization_id, include_unavailable=True, user_id=user_id)
    # Every entry the gates allow, so a hidden or gated app is never offered again as a request.
    known = [
        *entries,
        *integration_entries(powerbi_available=True, gmail_available=True, google_drive_available=True),
    ]
    entries += await app.AGENT_FUNCTION.more_integration_entries(known)
    return [page_payload(entry) for entry in entries]


# A sibling of the static list, which stays cacheable and ungated: this one reads each account source for the viewer.
@base_router.get("/integrations/accounts", include_in_schema=False)
@legacy_base_router.get("/integrations/accounts", include_in_schema=False)
async def list_integration_accounts(
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
) -> list[dict[str, Any]]:
    user_id = human_user_id(get_request_principal(), current_org.organization_id)
    entries = await integrations_for_org(current_org.organization_id, user_id=user_id)
    return [payload for entry in entries if (payload := status_payload(entry)) is not None]


base_router.include_router(google_drive_router, prefix="/integrations/google/drive", include_in_schema=False)
legacy_base_router.include_router(google_drive_router, prefix="/integrations/google/drive", include_in_schema=False)
