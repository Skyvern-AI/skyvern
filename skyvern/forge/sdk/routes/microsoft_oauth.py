import asyncio
import random
import time
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, status

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.agent_functions import record_request_audit_event
from skyvern.forge.sdk.db.repositories.microsoft_oauth import STATE_ACTIVE
from skyvern.forge.sdk.integrations.account_fit import action_fits
from skyvern.forge.sdk.schemas.microsoft_oauth import (
    CreateMicrosoftOAuthAuthorizeRequest,
    CreateMicrosoftOAuthCallbackRequest,
    MicrosoftOAuthAuthorizeResponse,
    MicrosoftOAuthCredentialBase,
    MicrosoftOAuthCredentialListResponse,
    MicrosoftOAuthCredentialResponse,
    UpdateMicrosoftOAuthCredentialRequest,
)
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import microsoft_oauth_service, oauth_consent, org_auth_service
from skyvern.forge.sdk.services.microsoft_oauth_service import InvalidAppOriginError
from skyvern.forge.sdk.services.request_principal import synthetic_user_id
from skyvern.forge.sdk.services.route_authorization import require_request_actions
from skyvern.services.email import outlook
from skyvern.settings_manager import SettingsManager
from skyvern.utils.email_validation import normalize_email_address

LOG = structlog.get_logger()

microsoft_oauth_router = APIRouter()

_EMAIL_BACKFILL_FAILURE_TTL_SECONDS = 3600.0
# Per-process cache bounds provider spend, not correctness.
_EMAIL_BACKFILL_FAILURES: dict[str, float] = {}


def _require_powerbi_user(organization_id: str, user_id: str | None) -> str:
    if user_id is None or user_id == synthetic_user_id(organization_id):
        raise HTTPException(status_code=403, detail="Power BI connections require an authenticated user")
    return user_id


async def _backfill_microsoft_email_addresses(
    *,
    organization_id: str,
    credentials: list[MicrosoftOAuthCredentialBase],
) -> None:
    now = time.monotonic()
    for credential_id, deadline in list(_EMAIL_BACKFILL_FAILURES.items()):
        if deadline <= now:
            _EMAIL_BACKFILL_FAILURES.pop(credential_id, None)
    eligible_candidates = [
        credential
        for credential in credentials
        if credential.email_address is None
        and credential.state == STATE_ACTIVE
        and credential.id not in _EMAIL_BACKFILL_FAILURES
        and not microsoft_oauth_service.is_powerbi_connection(credential.scopes_requested, credential.scopes_granted)
    ]
    candidates = random.sample(eligible_candidates, k=min(3, len(eligible_candidates)))
    for credential in candidates:
        try:
            secrets = await microsoft_oauth_service.load_credential_secrets(
                organization_id=organization_id,
                credential_id=credential.id,
            )
            access_token = await microsoft_oauth_service.refresh_and_rotate(
                organization_id=organization_id,
                credential_id=credential.id,
                credential_secrets=secrets,
            )
            email_address = await outlook.fetch_primary_account_email(access_token=access_token)
            if email_address is None:
                _EMAIL_BACKFILL_FAILURES[credential.id] = time.monotonic() + _EMAIL_BACKFILL_FAILURE_TTL_SECONDS
                continue
            email_address = normalize_email_address(email_address)
            updated = await microsoft_oauth_service.update_email_address(
                organization_id=organization_id,
                credential_id=credential.id,
                email_address=email_address,
                only_if_null=True,
            )
            if updated:
                credential.email_address = email_address
        except asyncio.CancelledError:
            _EMAIL_BACKFILL_FAILURES[credential.id] = time.monotonic() + _EMAIL_BACKFILL_FAILURE_TTL_SECONDS
            raise
        except Exception:
            _EMAIL_BACKFILL_FAILURES[credential.id] = time.monotonic() + _EMAIL_BACKFILL_FAILURE_TTL_SECONDS
            LOG.warning(
                "Failed to backfill Microsoft account email",
                credential_id=credential.id,
                exc_info=True,
            )


def _require_scopes_from_token(token_data: dict) -> list[str]:
    raw = token_data.get("scope")
    if raw is None:
        raise HTTPException(
            status_code=400,
            detail="Microsoft did not return any granted scopes. Please re-authorize and grant all requested scopes.",
        )
    if isinstance(raw, str):
        parts = [p for p in raw.replace(",", " ").split() if p]
        if not parts:
            raise HTTPException(
                status_code=400,
                detail="Microsoft returned an empty scope. Please re-authorize and grant all requested scopes.",
            )
        return parts
    parts = [p for p in (str(s).strip() for s in raw) if p]
    if not parts:
        raise HTTPException(
            status_code=400,
            detail="Microsoft returned no granted scopes. Please re-authorize and grant all requested scopes.",
        )
    return parts


@microsoft_oauth_router.post("/oauth/authorize")
async def microsoft_oauth_authorize(
    request: CreateMicrosoftOAuthAuthorizeRequest,
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
    current_user_id: Annotated[str | None, Depends(org_auth_service.get_current_user_id_or_none)],
    _request_authorization: None = Depends(require_request_actions(frozenset({"microsoft_oauth.authorize"}))),
) -> MicrosoftOAuthAuthorizeResponse:
    if request.scope_profile == microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ:
        if not await app.AGENT_FUNCTION.powerbi_native_connections_available(current_org.organization_id):
            raise HTTPException(status_code=403, detail="Power BI connections are not currently available")
        current_user_id = _require_powerbi_user(current_org.organization_id, current_user_id)
    try:
        start = await microsoft_oauth_service.start_authorization(
            organization_id=current_org.organization_id,
            redirect_uri=request.redirect_uri,
            credential_name=request.credential_name,
            scope_profile=request.scope_profile,
            app_origin=request.app_origin,
            credential_id=request.credential_id,
            initiator_id=current_user_id,
        )
    except microsoft_oauth_service.CredentialNotReauthorizableError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (
        microsoft_oauth_service.ReconnectIdentityUnavailableError,
        microsoft_oauth_service.IncompatibleScopeProfileError,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except microsoft_oauth_service.PowerBIReconnectAccessDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except InvalidAppOriginError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except microsoft_oauth_service.UnsupportedScopeProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except microsoft_oauth_service.InvalidRedirectURIError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except microsoft_oauth_service.EncryptionNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return MicrosoftOAuthAuthorizeResponse(authorize_url=start.authorize_url, state=start.state)


@microsoft_oauth_router.post("/oauth/callback")
async def microsoft_oauth_callback(
    request: CreateMicrosoftOAuthCallbackRequest,
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
    current_user_id: Annotated[str | None, Depends(org_auth_service.get_current_user_id_or_none)],
    _request_authorization: None = Depends(require_request_actions(frozenset({"microsoft_oauth.callback"}))),
) -> MicrosoftOAuthCredentialResponse:
    context = await microsoft_oauth_service.load_pending_consent_context(
        organization_id=current_org.organization_id,
        state=request.state,
        initiator_id=current_user_id,
    )
    if context is None or not context.consent_redirect_uri:
        raise HTTPException(
            status_code=400,
            detail="This OAuth consent request is unknown, expired, or was not started by you. Restart the connection.",
        )
    scope_profile = microsoft_oauth_service.scope_profile_from_scopes(context.scopes_requested)
    if scope_profile == microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ:
        current_user_id = _require_powerbi_user(current_org.organization_id, current_user_id)
        if request.state.startswith(oauth_consent.RECONNECT_STATE_PREFIX):
            available = await app.AGENT_FUNCTION.powerbi_identity_reconnect_available(
                organization_id=current_org.organization_id,
                owner_user_id=current_user_id,
                credential_id=context.credential_id,
                state=request.state,
            )
        else:
            available = await app.AGENT_FUNCTION.powerbi_native_connections_available(current_org.organization_id)
        if not available:
            raise HTTPException(status_code=403, detail="Power BI connections are not currently available")
        if microsoft_oauth_service.has_required_scopes(context.scopes_requested, ["Mail.Read"]):
            raise HTTPException(
                status_code=400,
                detail="Power BI consent must use the restricted Dataset.Read.All profile",
            )
    if not context.consent_code_verifier:
        raise HTTPException(
            status_code=400,
            detail="OAuth consent row is missing the PKCE verifier; restart the consent flow",
        )
    try:
        token_data = await microsoft_oauth_service.exchange_code_for_tokens(
            code=request.code,
            redirect_uri=context.consent_redirect_uri,
            code_verifier=context.consent_code_verifier,
            scopes=context.scopes_requested,
        )
    except ValueError as exc:
        LOG.exception("Microsoft OAuth client credentials not configured")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except microsoft_oauth_service.MicrosoftOAuthError as exc:
        LOG.warning(
            "Microsoft OAuth exchange failed",
            error_type=type(exc).__name__,
            status_code=exc.status_code,
            error_code=exc.error_code,
        )
        raise HTTPException(
            status_code=400,
            detail="Microsoft authorization failed. Please reconnect the Microsoft account.",
        ) from exc
    except microsoft_oauth_service.MissingAccessTokenError as exc:
        LOG.warning("Microsoft OAuth token response missing access token", error=str(exc))
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        LOG.exception("Unexpected failure exchanging Microsoft OAuth code for tokens")
        raise HTTPException(status_code=500, detail="Failed to exchange authorization code") from exc

    refresh_token = token_data.get("refresh_token")
    if not refresh_token:
        raise HTTPException(
            status_code=400,
            detail="No refresh token received. Ensure offline_access is included in the OAuth flow.",
        )
    scopes_granted = _require_scopes_from_token(token_data)
    requested_writes = [
        scope for scope in context.scopes_requested or [] if scope.rsplit("/", 1)[-1] in {"Mail.Send", "Mail.ReadWrite"}
    ]
    if not microsoft_oauth_service.has_required_scopes(scopes_granted, requested_writes):
        raise HTTPException(
            status_code=409,
            detail="Grant every required Microsoft permission and try again. The previous connection is unchanged.",
        )
    tenant_id, object_id = microsoft_oauth_service.identity_from_id_token(token_data.get("id_token"))
    is_reconnect = context.state in {
        microsoft_oauth_service.STATE_ACTIVE,
        microsoft_oauth_service.STATE_ERROR,
    }
    if is_reconnect:
        if not (tenant_id and object_id) or (tenant_id, object_id) != (context.tenant_id, context.object_id):
            raise HTTPException(
                status_code=409,
                detail="Reconnect with the same Microsoft account. The previous connection is unchanged.",
            )
        openid_scopes = {"openid", "profile", "email", "offline_access"}
        required_scopes = [
            scope for scope in context.scopes_granted or [] if scope.rsplit("/", 1)[-1] not in openid_scopes
        ]
        required_scopes.append(
            microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE
            if scope_profile == microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ
            else "Mail.Read"
        )
        if not microsoft_oauth_service.has_required_scopes(scopes_granted, required_scopes):
            raise HTTPException(
                status_code=409,
                detail="Grant every required Microsoft permission and try again. The previous connection is unchanged.",
            )
    if scope_profile == microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ:
        if not microsoft_oauth_service.is_powerbi_scope_profile(context.scopes_requested, scopes_granted):
            raise HTTPException(
                status_code=400,
                detail="Microsoft did not grant the restricted Dataset.Read.All profile. Please reconnect.",
            )
        scopes_granted = microsoft_oauth_service.normalize_powerbi_scopes(scopes_granted)
    elif not microsoft_oauth_service.has_required_scopes(scopes_granted, ["Mail.Read"]):
        raise HTTPException(
            status_code=400,
            detail="Microsoft did not grant Mail.Read. Please re-connect and accept all requested permissions.",
        )

    prior_state = context.state
    try:
        credential = await microsoft_oauth_service.promote_pending_credential(
            organization_id=current_org.organization_id,
            state=request.state,
            initiator_id=current_user_id,
            refresh_token=refresh_token,
            scopes_granted=scopes_granted,
            tenant_id=tenant_id,
            object_id=object_id,
        )
    except microsoft_oauth_service.InvalidConsentNonceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except microsoft_oauth_service.EncryptionNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if prior_state in {
        microsoft_oauth_service.STATE_ACTIVE,
        microsoft_oauth_service.STATE_ERROR,
    }:
        await record_request_audit_event(
            current_org.organization_id,
            "microsoft_oauth.update",
            "microsoft_oauth_credential",
            credential.id,
        )
    else:
        await record_request_audit_event(
            current_org.organization_id,
            "microsoft_oauth.create",
            "microsoft_oauth_credential",
            credential.id,
        )

    if request.state.startswith(oauth_consent.RECONNECT_STATE_PREFIX):
        try:
            reconnect_result = await app.AGENT_FUNCTION.finish_identity_reconnect(
                organization_id=current_org.organization_id,
                owner_user_id=current_user_id,
                credential_id=credential.id,
                credential_version=credential.modified_at,
                state=request.state,
                provider="microsoft",
                access_token=token_data.get("access_token")
                if isinstance(token_data.get("access_token"), str)
                else None,
                id_token=token_data.get("id_token") if isinstance(token_data.get("id_token"), str) else None,
            )
        except Exception as exc:  # noqa: BLE001 - callback failures may contain provider tokens.
            LOG.warning("Microsoft account reconnect could not be completed", error_type=type(exc).__name__)
            raise HTTPException(
                status_code=503, detail="Account connected, but reconnect could not be completed."
            ) from None
        if reconnect_result is not True:
            raise HTTPException(
                status_code=409, detail="Account connected, but the saved account could not be reconnected."
            )

    try:
        await app.AGENT_FUNCTION.on_integration_connected(
            organization_id=current_org.organization_id,
            provider="microsoft",
            credential_id=credential.id,
            is_reconnect=is_reconnect,
            actor_user_id=current_user_id,
            connected_at=credential.modified_at,
        )
    except Exception:
        LOG.warning(
            "Microsoft integration lifecycle analytics hook failed",
            organization_id=current_org.organization_id,
            credential_id=credential.id,
            exc_info=True,
        )

    email_address = None
    should_resolve_email = True
    if scope_profile == microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL:
        try:
            email_address = await outlook.fetch_primary_account_email(
                access_token=token_data["access_token"],
            )
        except outlook.OutlookAPIError as exc:
            if 400 <= exc.status < 500 and exc.status not in {401, 408, 429}:
                LOG.warning("Graph mail unavailable; falling back to Microsoft identity claims", exc_info=True)
            else:
                LOG.debug(
                    "Skipped Microsoft account email update after transient Graph failure",
                    credential_id=credential.id,
                    exc_info=True,
                )
                should_resolve_email = False
        except Exception:
            LOG.warning("Failed to resolve Microsoft account email", exc_info=True)
            should_resolve_email = False

    if should_resolve_email:
        try:
            if email_address is None:
                # Claims are safe after Graph definitively returns no mail or a non-transient client error.
                id_token = token_data.get("id_token")
                email_address = (
                    microsoft_oauth_service.email_from_id_token(id_token) if isinstance(id_token, str) else None
                )
            if email_address is not None:
                email_address = normalize_email_address(email_address)
                updated = await microsoft_oauth_service.update_email_address(
                    organization_id=current_org.organization_id,
                    credential_id=credential.id,
                    email_address=email_address,
                    only_if_null=False,
                )
                if updated:
                    credential.email_address = email_address
        except Exception:
            LOG.warning("Failed to resolve Microsoft account email", exc_info=True)

    return MicrosoftOAuthCredentialResponse(credential=credential, app_origin=context.consent_app_origin)


@microsoft_oauth_router.get("/oauth/credentials")
async def list_microsoft_oauth_credentials(
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
    current_user_id: Annotated[str | None, Depends(org_auth_service.get_current_user_id_or_none)],
    include_email: bool = False,
    outlook_send_only: bool = False,
    outlook_organize_only: bool = False,
) -> MicrosoftOAuthCredentialListResponse:
    owners: dict[str, bool] | None = None
    if outlook_organize_only or (
        outlook_send_only and SettingsManager.get_settings().WORKFLOW_INTEGRATION_UPDATES_ENABLED
    ):
        owners = await app.AGENT_FUNCTION.outlook_send_visible_owners(current_org.organization_id, current_user_id)

    async def visible_credentials() -> list[MicrosoftOAuthCredentialBase]:
        credentials = await microsoft_oauth_service.get_visible_credentials_for_org(
            organization_id=current_org.organization_id,
            user_id=current_user_id,
        )
        if owners is None:
            return credentials
        return [
            credential if owners[credential.id] else credential.model_copy(update={"state": "error"})
            for credential in credentials
            if credential.id in owners
        ]

    credentials = await visible_credentials()
    if include_email:
        try:
            async with asyncio.timeout(10):
                await _backfill_microsoft_email_addresses(
                    organization_id=current_org.organization_id,
                    credentials=credentials,
                )
        except TimeoutError:
            LOG.warning("Timed out backfilling Microsoft account emails")
        except Exception:
            LOG.warning("Failed to backfill Microsoft account emails", exc_info=True)
        # A rejected refresh during the backfill moves a row to error; re-read so the response shows it.
        credentials = await visible_credentials()
    return MicrosoftOAuthCredentialListResponse(
        credentials=credentials,
        action_fit=(
            {credential.id: action_fits("microsoft", credential.scopes_granted) for credential in credentials}
            if outlook_organize_only or settings.WORKFLOW_INTEGRATION_UPDATES_ENABLED
            else None
        ),
    )


@microsoft_oauth_router.patch("/oauth/credentials/{credential_id}")
async def rename_microsoft_oauth_credential(
    credential_id: str,
    request: UpdateMicrosoftOAuthCredentialRequest,
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
    current_user_id: Annotated[str | None, Depends(org_auth_service.get_current_user_id_or_none)],
    _request_authorization: None = Depends(require_request_actions(frozenset({"microsoft_oauth.update"}))),
) -> MicrosoftOAuthCredentialResponse:
    updated = await microsoft_oauth_service.rename_credential(
        organization_id=current_org.organization_id,
        credential_id=credential_id,
        credential_name=request.credential_name,
        requesting_user_id=current_user_id,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    await record_request_audit_event(
        current_org.organization_id,
        "microsoft_oauth.update",
        "microsoft_oauth_credential",
        credential_id,
        changed_fields=("credential_name",),
    )
    return MicrosoftOAuthCredentialResponse(credential=updated)


@microsoft_oauth_router.delete(
    "/oauth/credentials/{credential_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_microsoft_oauth_credential(
    credential_id: str,
    current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
    current_user_id: Annotated[str | None, Depends(org_auth_service.get_current_user_id_or_none)],
    _request_authorization: None = Depends(require_request_actions(frozenset({"microsoft_oauth.delete"}))),
) -> None:
    revoked = await microsoft_oauth_service.revoke_credential(
        organization_id=current_org.organization_id,
        credential_id=credential_id,
        requesting_user_id=current_user_id,
    )
    if not revoked:
        raise HTTPException(status_code=404, detail="Credential not found")
    await record_request_audit_event(
        current_org.organization_id,
        "microsoft_oauth.delete",
        "microsoft_oauth_credential",
        credential_id,
    )
