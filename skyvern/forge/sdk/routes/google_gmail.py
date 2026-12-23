from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError

from skyvern.forge.sdk.routes.google_sheets import _mint_access_token
from skyvern.forge.sdk.schemas.google_gmail import GmailLabelChoice, ListGmailLabelsResponse
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.services.email.gmail import list_label_choices
from skyvern.services.email.gmail_client import GmailAPIError

google_gmail_router = APIRouter()


def _http_error(exc: GmailAPIError) -> HTTPException:
    # A 401 from Google must not reach the browser as one: the web app reads it as a Skyvern sign-out.
    if exc.status == 401 or exc.code == "reconnect_required":
        return HTTPException(
            status_code=409,
            detail={"code": "reconnect_required", "missing_scope": exc.status == 403, "message": exc.message},
        )
    return HTTPException(status_code=429 if exc.status == 429 else 502, detail="Gmail did not return the labels.")


@google_gmail_router.get("/labels")
async def list_gmail_labels(
    credential_id: Annotated[str, Query(description="Stored Google OAuth credential id")],
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org)],
) -> ListGmailLabelsResponse:
    organization_id = current_org.organization_id
    try:
        access_token = await _mint_access_token(organization_id, credential_id)
        try:
            choices = await list_label_choices(access_token)
        except GmailAPIError as exc:
            if exc.status != 401:
                raise
            # Google can revoke a cached token before it expires.
            choices = await list_label_choices(
                await _mint_access_token(organization_id, credential_id, rejected_token=access_token)
            )
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    except GmailAPIError as exc:
        raise _http_error(exc) from exc
    return ListGmailLabelsResponse(labels=[GmailLabelChoice(value=value, name=name) for value, name in choices])
