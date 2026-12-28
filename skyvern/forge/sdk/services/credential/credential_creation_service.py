from __future__ import annotations

import functools
from asyncio import CancelledError
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from skyvern.exceptions import CredentialFolderNotFound
from skyvern.exceptions import HttpException as SkyvernHttpException
from skyvern.forge import app
from skyvern.forge.agent_functions import record_request_audit_event
from skyvern.forge.sdk.artifact.storage.s3 import S3Storage
from skyvern.forge.sdk.db.id import generate_browser_profile_id
from skyvern.forge.sdk.executor.async_executor import CredentialProfileCreation
from skyvern.forge.sdk.schemas.credentials import (
    CreateCredentialRequest,
    Credential,
    CredentialResponse,
    CredentialType,
    CredentialVaultType,
    CreditCardCredentialResponse,
    NonEmptyPasswordCredential,
    PasswordCredentialResponse,
    SecretCredentialResponse,
    TotpType,
)
from skyvern.forge.sdk.services.bitwarden import BitwardenService
from skyvern.forge.sdk.services.credential.credential_vault_service import CredentialVaultService
from skyvern.forge.sdk.services.credential.custom_credential_vault_service import CustomCredentialConfigurationError
from skyvern.forge.sdk.services.request_principal import enforce_principal_role, get_request_principal
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.webeye.browser_artifacts import BrowserArtifacts

LOG = structlog.get_logger()


async def fetch_credential_item_background(item_id: str) -> None:
    """Fetch a new Bitwarden item early so the next request does not wait for vault sync."""
    try:
        LOG.info("Pre-fetching credential item from Bitwarden in background", item_id=item_id)
        credential_item = await BitwardenService.get_credential_item(item_id)
        LOG.info("Successfully fetched credential item from Bitwarden", item_id=item_id, name=credential_item.name)
    except Exception as e:
        LOG.exception("Failed to fetch credential item from Bitwarden in background", item_id=item_id, error=str(e))


async def validate_credential_browser_profile_id(
    browser_profile_id: str,
    organization_id: str,
    current_credential_id: str | None = None,
) -> None:
    """Only allow linking an unmanaged profile from the same organization that no other credential links."""
    profile = await app.DATABASE.browser_sessions.get_browser_profile(
        profile_id=browser_profile_id, organization_id=organization_id
    )
    if profile is None:
        raise HTTPException(
            status_code=400, detail=f"Browser profile not found, browser_profile_id={browser_profile_id}"
        )
    if profile.is_managed:
        raise HTTPException(
            status_code=400,
            detail="A credential can only link a plain browser profile, not a workflow-managed one.",
        )
    links_by_profile = await app.DATABASE.credentials.get_browser_profile_credential_links(
        {browser_profile_id}, organization_id
    )
    if any(
        credential_id != current_credential_id
        for credential_id, _folder_id in links_by_profile.get(browser_profile_id, [])
    ):
        raise HTTPException(status_code=400, detail="This browser profile is already linked to another credential.")


async def update_credential_or_profile_conflict(**kwargs: Any) -> Credential:
    """Translate the profile-link unique constraint into the same 400 as the pre-write check."""
    try:
        return await app.DATABASE.credentials.update_credential(**kwargs)
    except IntegrityError as exc:
        if "uq_credentials_browser_profile_id" in str(getattr(exc, "orig", exc)):
            raise HTTPException(status_code=400, detail="This browser profile is already linked to another credential.")
        raise


async def get_credential_vault_service(
    vault_type_override: CredentialVaultType | None = None,
    organization_id: str | None = None,
) -> CredentialVaultService:
    """Resolve and, when writing, preflight the configured vault service."""
    settings = SettingsManager.get_settings()
    vault_type = vault_type_override or settings.CREDENTIAL_VAULT_TYPE
    service: CredentialVaultService
    if vault_type == CredentialVaultType.SKYVERN:
        if not settings.is_local_credential_vault_enabled():
            raise HTTPException(status_code=400, detail="Skyvern local credential vault is not enabled")
        if not app.SKYVERN_CREDENTIAL_VAULT_SERVICE:
            raise HTTPException(status_code=400, detail="Skyvern local credential vault is not configured")
        service = app.SKYVERN_CREDENTIAL_VAULT_SERVICE
    elif vault_type == CredentialVaultType.BITWARDEN:
        service = app.BITWARDEN_CREDENTIAL_VAULT_SERVICE
    elif vault_type == CredentialVaultType.AZURE_VAULT:
        if not app.AZURE_CREDENTIAL_VAULT_SERVICE:
            raise HTTPException(status_code=400, detail="Azure Vault credential is not supported")
        service = app.AZURE_CREDENTIAL_VAULT_SERVICE
    elif vault_type == CredentialVaultType.GCP:
        if not app.GCP_CREDENTIAL_VAULT_SERVICE:
            raise HTTPException(status_code=400, detail="GCP credential vault is not supported")
        service = app.GCP_CREDENTIAL_VAULT_SERVICE
    elif vault_type == CredentialVaultType.AWS_SECRETS_MANAGER:
        if not app.AWS_SECRETS_MANAGER_CREDENTIAL_VAULT_SERVICE:
            raise HTTPException(status_code=400, detail="AWS Secrets Manager credential vault is not configured")
        service = app.AWS_SECRETS_MANAGER_CREDENTIAL_VAULT_SERVICE
    elif vault_type == CredentialVaultType.CUSTOM:
        if not app.CUSTOM_CREDENTIAL_VAULT_SERVICE:
            raise HTTPException(status_code=400, detail="Custom credential vault is not configured")
        service = app.CUSTOM_CREDENTIAL_VAULT_SERVICE
    elif vault_type == CredentialVaultType.ONEPASSWORD:
        service = app.ONEPASSWORD_CREDENTIAL_VAULT_SERVICE
    elif vault_type == CredentialVaultType.BITWARDEN_CONNECTED:
        connected_service = app.CREDENTIAL_VAULT_SERVICES.get(vault_type)
        if not connected_service:
            raise HTTPException(status_code=400, detail="Connected Bitwarden vault is not supported")
        service = connected_service
    else:
        raise HTTPException(status_code=400, detail="Credential storage not supported")

    if organization_id is not None:
        try:
            await service.validate_organization_configuration(organization_id)
        except CustomCredentialConfigurationError as e:
            # The vault service already reported this error; avoid double-counting it.
            raise HTTPException(status_code=400, detail=str(e)) from e
    return service


async def delete_unlinked_temporary_test_login_credential(
    credential_id: str, organization_id: str, *, reason: str
) -> None:
    credential = await app.DATABASE.credentials.claim_temporary_test_login_credential_for_deletion(
        credential_id, organization_id
    )
    if credential is None:
        return
    vault_type = credential.vault_type or CredentialVaultType.BITWARDEN
    credential_service = await get_credential_vault_service(vault_type_override=vault_type)
    await credential_service.delete_credential(credential)
    LOG.info(
        "Processed temporary credential cleanup",
        credential_id=credential_id,
        organization_id=organization_id,
        reason=reason,
    )


async def save_new_credential_capture(
    *,
    storage: S3Storage,
    creation: CredentialProfileCreation,
    organization_id: str,
    directory: str,
    writer: str | None,
    test_url: str,
    require_encryption: bool = False,
) -> None:
    credential_id = creation.credential_id
    credential = await app.DATABASE.credentials.get_credential(credential_id, organization_id)
    if (
        credential is None
        or credential.browser_profile_id != creation.expected_browser_profile_id
        or (
            creation.expected_credential_modified_at is not None
            and credential.modified_at != creation.expected_credential_modified_at
        )
    ):
        return

    profile_id = generate_browser_profile_id()
    await storage.store_browser_profile(
        organization_id, profile_id, directory, confirm_creation=True, require_encryption=require_encryption
    )
    rolled_back = False

    def confirm_precommit_rollback() -> None:
        nonlocal rolled_back
        rolled_back = True

    try:
        published = await app.DATABASE.credentials.publish_credential_browser_profile(
            app.DATABASE.browser_sessions,
            credential_id=credential_id,
            organization_id=organization_id,
            expected_browser_profile_id=creation.expected_browser_profile_id,
            expected_credential_modified_at=credential.modified_at,
            profile_id=profile_id,
            source_browser_type=writer,
            test_url=test_url,
            on_confirmed_precommit_failure=confirm_precommit_rollback,
        )
    except BaseException:
        if rolled_back:
            with suppress(Exception, CancelledError):
                await storage.delete_browser_profile(organization_id, profile_id)
        raise
    if not published:
        await storage.delete_browser_profile(organization_id, profile_id)
        return
    LOG.info("Saved new credential browser profile", credential_id=credential_id, browser_profile_id=profile_id)


async def finalize_credential_profile_creation(
    capture: BrowserArtifacts | None,
    *,
    creation: CredentialProfileCreation,
    organization_id: str,
    workflow_run_id: str,
    test_url: str,
) -> None:
    storage = app.STORAGE
    if (
        capture is None
        or not capture._credential_profile_writer
        or not capture.browser_session_dir
        or not isinstance(storage, S3Storage)
    ):
        return
    try:
        await save_new_credential_capture(
            storage=storage,
            creation=creation,
            organization_id=organization_id,
            directory=capture.browser_session_dir,
            writer=capture._credential_profile_writer,
            test_url=test_url,
        )
    except Exception:
        LOG.exception(
            "Failed to create browser profile from credential test",
            credential_id=creation.credential_id,
            workflow_run_id=workflow_run_id,
        )


async def authorize_credential_folder(organization_id: str, folder_id: str | None, action: str) -> None:
    if folder_id is None:
        return
    if await app.DATABASE.credential_folders.get_credential_folder(folder_id, organization_id) is None:
        raise CredentialFolderNotFound(folder_id)
    await app.AGENT_FUNCTION.enforce_credential_folder_access_for_ids(
        get_request_principal(), action, {("folder_id", folder_id)}
    )


async def prepare_credential_create(
    organization_id: str,
    data: CreateCredentialRequest,
    *,
    is_passkey_setup_pending: bool = False,
) -> CredentialVaultService:
    """Validate a create before it touches a vault and resolve its service."""
    is_passkey_setup = (
        data.credential_type == CredentialType.PASSWORD
        and isinstance(data.credential, NonEmptyPasswordCredential)
        and data.credential.totp_type == TotpType.PASSKEY
    )
    if is_passkey_setup != is_passkey_setup_pending:
        raise HTTPException(status_code=400, detail="Passkey credentials must use the passkey setup route")
    if data.folder_id is not None and (data.credential_type != CredentialType.PASSWORD or is_passkey_setup):
        raise HTTPException(status_code=400, detail="folder_id is only supported when creating a password credential")
    await authorize_credential_folder(organization_id, data.folder_id, "credential.create")

    await app.AGENT_FUNCTION.validate_credential_write(
        organization_id=organization_id,
        credential_type=data.credential_type,
        credential=data.credential,
        existing_credential=None,
    )
    if data.browser_profile_id is not None:
        await validate_credential_browser_profile_id(data.browser_profile_id, organization_id)
    return await get_credential_vault_service(
        vault_type_override=data.vault_type,
        organization_id=organization_id,
    )


async def store_new_credential(
    organization_id: str,
    data: CreateCredentialRequest,
    created_by: str | None,
    credential_service: CredentialVaultService,
    background_tasks: BackgroundTasks,
    *,
    is_passkey_setup_pending: bool = False,
) -> Credential:
    try:
        if is_passkey_setup_pending:
            credential = await credential_service.create_credential(
                organization_id=organization_id,
                data=data,
                created_by=created_by,
                is_passkey_setup_pending=True,
            )
        else:
            credential = await credential_service.create_credential(
                organization_id=organization_id,
                data=data,
                created_by=created_by,
            )
    except SkyvernHttpException as e:
        detail = (
            f"Custom credential service returned {e.error_message}"
            if e.error_message
            else f"Custom credential service returned HTTP {e.status_code}"
        )
        raise HTTPException(status_code=502, detail=detail) from e

    await record_request_audit_event(organization_id, "credential.create", "credential", credential.credential_id)
    if credential.vault_type == CredentialVaultType.BITWARDEN:
        background_tasks.add_task(fetch_credential_item_background, credential.item_id)

    pin_provided = "pin_saved_session_ip" in data.model_fields_set
    bpid_provided = "browser_profile_id" in data.model_fields_set
    auto_profile_disabled_provided = "auto_profile_disabled" in data.model_fields_set
    if bpid_provided or pin_provided or auto_profile_disabled_provided:
        profile_update: dict[str, Any] = {"browser_profile_id": data.browser_profile_id} if bpid_provided else {}
        credential = await update_credential_or_profile_conflict(
            credential_id=credential.credential_id,
            organization_id=organization_id,
            **profile_update,
            pin_saved_session_ip=data.pin_saved_session_ip if pin_provided else None,
            auto_profile_disabled=data.auto_profile_disabled if auto_profile_disabled_provided else None,
        )

    background_tasks.add_task(
        app.AGENT_FUNCTION.on_credential_saved,
        organization_id=organization_id,
        credential_id=credential.credential_id,
        credential_type=data.credential_type,
        actor_user_id=created_by,
        vault=credential.vault_type.value if credential.vault_type is not None else None,
    )
    return credential


@dataclass(frozen=True)
class VaultItemImport:
    vault_id: str
    item_id: str
    name: str
    credential_type: CredentialType
    tested_url: str | None


async def authorize_vault_item_reimport(
    organization_id: str, vault_type: CredentialVaultType, item_keys: Sequence[tuple[str, str]]
) -> list[Credential]:
    """The rows these vault items were already imported as, once the requester may update every one."""
    existing = await app.DATABASE.credentials.get_onepassword_credentials(
        organization_id, item_keys=sorted(set(item_keys)), vault_type=vault_type
    )
    if existing:
        await app.AGENT_FUNCTION.enforce_credential_folder_access_for_ids(
            get_request_principal(),
            "credential.update",
            {("credential_id", credential.credential_id) for credential in existing},
        )
    return existing


async def import_vault_items(
    organization_id: str,
    vault_type: CredentialVaultType,
    items: Sequence[VaultItemImport],
    *,
    created_by: str | None,
    folder_id: str | None = None,
    set_folder_on_update: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> list[tuple[Credential, bool]]:
    """Upsert metadata-only rows for vault items, in input order with whether each was created. No vault value is
    read or stored."""
    principal = await enforce_principal_role(get_request_principal(), "credential.create")
    existing = await authorize_vault_item_reimport(
        organization_id, vault_type, [(item.vault_id, item.item_id) for item in items]
    )
    existing_by_key = {(credential.vault_id, credential.item_id): credential for credential in existing}

    async def authorize_upsert(session: AsyncSession, credential_id: str) -> None:
        if folder_id is not None:
            await app.AGENT_FUNCTION.enforce_credential_folder_access_for_ids(
                principal, "credential.create", {("folder_id", folder_id)}, session=session
            )
        references = {("credential_id", credential_id)}
        if set_folder_on_update and folder_id is not None:
            references.add(("folder_id", folder_id))
        await app.AGENT_FUNCTION.enforce_credential_folder_access_for_ids(
            principal,
            "credential.move" if set_folder_on_update else "credential.update",
            references,
            session=session,
        )

    results: list[tuple[Credential, bool] | None] = [None] * len(items)
    pending_effects: list[tuple[str, bool, CredentialType, tuple[str, ...]]] = []
    async with app.DATABASE.credentials.Session() as session:
        for index, item in sorted(enumerate(items), key=lambda indexed: (indexed[1].vault_id, indexed[1].item_id)):
            credential, created = await app.DATABASE.credentials.upsert_onepassword_credential_metadata(
                organization_id=organization_id,
                vault_id=item.vault_id,
                item_id=item.item_id,
                name=item.name,
                credential_type=item.credential_type,
                tested_url=item.tested_url,
                folder_id=folder_id,
                created_by=created_by,
                set_folder_on_update=set_folder_on_update,
                authorize_update=authorize_upsert,
                commit=False,
                vault_type=vault_type,
            )
            changed_fields: tuple[str, ...] = ()
            if not created:
                update_fields = ["name", "credential_type"]
                previous = existing_by_key.get((item.vault_id, item.item_id))
                if set_folder_on_update and previous is not None and previous.folder_id != folder_id:
                    update_fields.append("folder_id")
                changed_fields = tuple(update_fields)
            pending_effects.append((credential.credential_id, created, item.credential_type, changed_fields))
            results[index] = (credential, created)
        await session.commit()

    for credential_id, created, credential_type, changed_fields in pending_effects:
        await record_request_audit_event(
            organization_id,
            "credential.create" if created else "credential.update",
            "credential",
            credential_id,
            changed_fields=changed_fields,
        )
        if not created:
            continue
        saved = functools.partial(
            app.AGENT_FUNCTION.on_credential_saved,
            organization_id=organization_id,
            credential_id=credential_id,
            credential_type=credential_type,
            actor_user_id=created_by,
            vault=vault_type.value,
        )
        if background_tasks is not None:
            background_tasks.add_task(saved)
        else:
            await saved()
    return [result for result in results if result is not None]


def convert_to_response(credential: Credential) -> CredentialResponse:
    """Convert an internal ``Credential`` to a safe API response.

    SECURITY: Copy only non-sensitive metadata. Never include passwords, TOTP secrets, full card numbers, CVVs,
    expiration dates, card holder names, credit card billing/contact fields, credit card metadata, or secret values.
    See the route module docstring for the full security invariant.
    """
    is_onepassword = credential.vault_type == CredentialVaultType.ONEPASSWORD
    if credential.credential_type == CredentialType.PASSWORD:
        credential_response = PasswordCredentialResponse(
            username=credential.username or credential.credential_id,
            totp_type=credential.totp_type,
            totp_identifier=credential.totp_identifier,
            has_totp=bool(credential.has_totp_seed),
        )
        return CredentialResponse(
            credential=credential_response,
            credential_id=credential.credential_id,
            credential_type=credential.credential_type,
            name=credential.name,
            vault_type=credential.vault_type,
            vault_id=credential.vault_id if is_onepassword else None,
            item_id=credential.item_id if is_onepassword else None,
            upstream_missing_at=credential.upstream_missing_at if is_onepassword else None,
            browser_profile_id=credential.browser_profile_id,
            auto_profile_disabled=credential.auto_profile_disabled,
            pin_saved_session_ip=credential.pin_saved_session_ip,
            tested_url=credential.tested_url,
            extra_site_urls=credential.extra_site_urls,
            user_context=credential.user_context,
            save_browser_session_intent=credential.save_browser_session_intent,
            run_sequentially=credential.run_sequentially,
            folder_id=credential.folder_id,
            proxy_location=credential.proxy_location,
            proxy_session_id=credential.proxy_session_id,
            created_by=credential.created_by,
        )
    if credential.credential_type == CredentialType.CREDIT_CARD:
        credential_response = CreditCardCredentialResponse(
            last_four=credential.card_last4 or "****",
            brand=credential.card_brand or "Card Brand",
        )
        return CredentialResponse(
            credential=credential_response,
            credential_id=credential.credential_id,
            credential_type=credential.credential_type,
            name=credential.name,
            vault_type=credential.vault_type,
            vault_id=credential.vault_id if is_onepassword else None,
            item_id=credential.item_id if is_onepassword else None,
            upstream_missing_at=credential.upstream_missing_at if is_onepassword else None,
            browser_profile_id=credential.browser_profile_id,
            auto_profile_disabled=credential.auto_profile_disabled,
            pin_saved_session_ip=credential.pin_saved_session_ip,
            tested_url=credential.tested_url,
            extra_site_urls=credential.extra_site_urls,
            user_context=credential.user_context,
            save_browser_session_intent=credential.save_browser_session_intent,
            run_sequentially=credential.run_sequentially,
            folder_id=credential.folder_id,
            proxy_location=credential.proxy_location,
            proxy_session_id=credential.proxy_session_id,
            created_by=credential.created_by,
        )
    if credential.credential_type == CredentialType.SECRET:
        return CredentialResponse(
            credential=SecretCredentialResponse(secret_label=credential.secret_label),
            credential_id=credential.credential_id,
            credential_type=credential.credential_type,
            name=credential.name,
            vault_type=credential.vault_type,
            vault_id=credential.vault_id if is_onepassword else None,
            item_id=credential.item_id if is_onepassword else None,
            upstream_missing_at=credential.upstream_missing_at if is_onepassword else None,
            browser_profile_id=credential.browser_profile_id,
            auto_profile_disabled=credential.auto_profile_disabled,
            pin_saved_session_ip=credential.pin_saved_session_ip,
            tested_url=credential.tested_url,
            extra_site_urls=credential.extra_site_urls,
            user_context=credential.user_context,
            save_browser_session_intent=credential.save_browser_session_intent,
            run_sequentially=credential.run_sequentially,
            folder_id=credential.folder_id,
            proxy_location=credential.proxy_location,
            proxy_session_id=credential.proxy_session_id,
            created_by=credential.created_by,
        )
    raise HTTPException(status_code=400, detail="Credential type not supported")
