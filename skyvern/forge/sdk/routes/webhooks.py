import structlog
from fastapi import Depends, HTTPException, status

from skyvern.exceptions import (
    MissingApiKey,
    MissingWebhookTarget,
    SkyvernHTTPException,
    TaskNotFound,
    WebhookReplayError,
    WorkflowRunNotFound,
)
from skyvern.forge.agent_functions import record_request_audit_event
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.services.request_principal import get_request_principal
from skyvern.forge.sdk.services.route_authorization import require_request_actions
from skyvern.schemas.webhooks import (
    RunWebhookPreviewResponse,
    RunWebhookReplayRequest,
    RunWebhookReplayResponse,
    UpdateWebhookHeadersRequest,
    WebhookHeadersResponse,
)
from skyvern.services.webhook_headers import (
    InvalidWebhookHeaders,
    UnreadableWebhookHeaders,
    set_organization_webhook_headers,
)
from skyvern.services.webhook_service import (
    UNREADABLE_HEADERS_DETAIL,
    build_run_preview,
    get_webhook_headers_for_api,
    replay_run_webhook,
)
from skyvern.utils.secret_headers import UnresolvedMaskedHeader, mask_header_values

LOG = structlog.get_logger()


@base_router.get(
    "/webhooks/headers",
    tags=["Runs"],
    summary="Get webhook headers",
    description="List the origins and custom headers for run webhooks. Each saved value appears as ***.",
    response_model=WebhookHeadersResponse,
    responses={
        200: {"description": "The organization's webhook origins and masked headers."},
        409: {"description": UNREADABLE_HEADERS_DETAIL},
    },
    openapi_extra={"x-fern-sdk-method-name": "get_webhook_headers"},
)
@base_router.get("/webhooks/headers/", include_in_schema=False)
async def get_webhook_headers(
    current_org: Organization = Depends(org_auth_service.get_current_org),  # noqa: B008
) -> WebhookHeadersResponse:
    config = await get_webhook_headers_for_api(current_org.organization_id)
    return WebhookHeadersResponse(origins=config.origins, headers=mask_header_values(config.headers) or {})


@base_router.put(
    "/webhooks/headers",
    tags=["Runs"],
    summary="Update webhook headers",
    description=(
        "Replace the organization's custom run webhook headers and origins. Send all values when adding an origin. "
        "The stored configuration can use up to 1,800 bytes. API key access requires a full-access key."
    ),
    response_model=WebhookHeadersResponse,
    responses={
        200: {"description": "The updated origins and masked headers."},
        403: {"description": "The caller cannot update organization settings."},
        422: {"description": "Invalid webhook headers or origins."},
    },
    openapi_extra={"x-fern-sdk-method-name": "update_webhook_headers"},
)
@base_router.put("/webhooks/headers/", include_in_schema=False)
async def update_webhook_headers(
    request: UpdateWebhookHeadersRequest,
    current_org: Organization = Depends(org_auth_service.get_current_org),  # noqa: B008
    _request_authorization: None = Depends(require_request_actions(frozenset({"organization.settings.update"}))),
) -> WebhookHeadersResponse:
    try:
        config, changed = await set_organization_webhook_headers(
            current_org.organization_id, request.origins, request.headers
        )
    except UnreadableWebhookHeaders:
        raise HTTPException(
            status_code=422, detail="The saved webhook headers cannot be read. Send every header value again."
        ) from None
    except (InvalidWebhookHeaders, UnresolvedMaskedHeader) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if changed:
        await record_request_audit_event(
            current_org.organization_id,
            "organization.settings.update",
            "organization",
            current_org.organization_id,
            changed_fields=("webhook_headers",),
        )
    return WebhookHeadersResponse(origins=config.origins, headers=mask_header_values(config.headers) or {})


@legacy_base_router.get(
    "/internal/runs/{run_id}/test-webhook",
    tags=["Internal"],
    response_model=RunWebhookPreviewResponse,
    summary="Preview webhook replay payload",
    include_in_schema=False,
)
@base_router.get(
    "/internal/runs/{run_id}/test-webhook",
    tags=["Internal"],
    response_model=RunWebhookPreviewResponse,
    summary="Preview webhook replay payload",
    include_in_schema=False,
)
async def preview_webhook_replay(
    run_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),  # noqa: B008
) -> RunWebhookPreviewResponse:
    """Return the replay payload preview for a completed run.

    Args:
        run_id (str): Identifier of the run to preview.
        current_org (Organization): Organization context for permission and signing.

    Returns:
        RunWebhookPreviewResponse: Payload and headers that would be used to replay the webhook.

    Raises:
        HTTPException: 400 if the organization lacks a valid API key or other replay preconditions fail.
        HTTPException: 404 if the specified run cannot be found.
        HTTPException: 500 if an unexpected error occurs while building the preview.
    """
    try:
        return await build_run_preview(
            organization_id=current_org.organization_id,
            run_id=run_id,
            principal=get_request_principal(),
        )
    except MissingApiKey as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (TaskNotFound, WorkflowRunNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except WebhookReplayError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SkyvernHTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except Exception as exc:  # pragma: no cover - defensive guard
        LOG.error("Failed to build webhook replay preview", run_id=run_id, error=str(exc), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to build webhook replay preview.",
        ) from exc


@legacy_base_router.post(
    "/internal/runs/{run_id}/test-webhook",
    tags=["Internal"],
    response_model=RunWebhookReplayResponse,
    summary="Replay webhook for a completed run",
    include_in_schema=False,
)
@base_router.post(
    "/internal/runs/{run_id}/test-webhook",
    tags=["Internal"],
    response_model=RunWebhookReplayResponse,
    summary="Replay webhook for a completed run",
    include_in_schema=False,
)
async def trigger_webhook_replay(
    run_id: str,
    request: RunWebhookReplayRequest,
    current_org: Organization = Depends(org_auth_service.get_current_org),  # noqa: B008
) -> RunWebhookReplayResponse:
    """Replay a completed run's webhook to the stored or override URL.

    Args:
        run_id (str): Identifier of the run whose webhook should be replayed.
        request (RunWebhookReplayRequest): Optional override URL details for the replay.
        current_org (Organization): Organization context for permission and signing.

    Returns:
        RunWebhookReplayResponse: Delivery status information for the replay attempt.

    Raises:
        HTTPException: 400 if no target URL is available, the organization lacks an API key, or replay validation fails.
        HTTPException: 404 if the specified run cannot be found.
        HTTPException: 500 if an unexpected error occurs while replaying the webhook.
    """
    try:
        return await replay_run_webhook(
            organization_id=current_org.organization_id,
            run_id=run_id,
            target_url=request.override_webhook_url,
            principal=get_request_principal(),
        )
    except MissingWebhookTarget as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except MissingApiKey as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (TaskNotFound, WorkflowRunNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except WebhookReplayError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SkyvernHTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except Exception as exc:  # pragma: no cover - defensive guard
        LOG.error("Failed to replay webhook", run_id=run_id, error=str(exc), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to replay webhook.",
        ) from exc
