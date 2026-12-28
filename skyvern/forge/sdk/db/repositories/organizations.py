from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Literal, overload

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from skyvern.forge.sdk.core import security
from skyvern.forge.sdk.core.organization_age_cache import remember_organization_created_at
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_alchemy_db import read_retry
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.db.exceptions import NotFoundError
from skyvern.forge.sdk.db.id import generate_org_id
from skyvern.forge.sdk.db.models import (
    OrganizationAuthTokenModel,
    OrganizationModel,
    TaskModel,
    WorkflowRunModel,
)
from skyvern.forge.sdk.db.utils import (
    convert_to_organization,
    convert_to_organization_auth_token,
    rows_with_secret,
)
from skyvern.forge.sdk.encrypt import encryptor
from skyvern.forge.sdk.encrypt.base import DEFAULT_ENCRYPT_METHOD, EncryptMethod
from skyvern.forge.sdk.schemas.organizations import (
    AzureClientSecretCredential,
    AzureOrganizationAuthToken,
    BitwardenCredential,
    BitwardenOrganizationAuthToken,
    Organization,
    OrganizationAuthToken,
    TwilioCredential,
    TwilioOrganizationAuthToken,
)
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.utils.organization_slug import (
    OrganizationSlugCollisionError,
    derive_org_slug,
    is_org_slug_unique_violation,
    iter_org_slug_candidates,
)


def _invalidated_token_values(token_type: OrganizationAuthTokenType) -> dict[str, bool | str]:
    # A caller can still present an old API key or UI session, and the check recognizes it by the value of its row.
    if token_type in (OrganizationAuthTokenType.api, OrganizationAuthTokenType.ui_session):
        return {"valid": False}
    return {"valid": False, "token": "", "encrypted_token": ""}


class OrganizationsRepository(BaseRepository):
    """Database operations for organization and auth-token management."""

    @read_retry()
    @db_operation("get_active_verification_requests", log_errors=False)
    async def get_active_verification_requests(self, organization_id: str) -> list[dict]:
        """Return active 2FA verification requests for an organization.

        Queries both tasks and workflow runs where waiting_for_verification_code=True.
        Used to provide initial state when a WebSocket notification client connects.
        """
        results: list[dict] = []
        async with self.Session() as session:
            # Tasks waiting for verification (exclude finalized tasks)
            finalized_task_statuses = [s.value for s in TaskStatus if s.is_final()]
            task_rows = (
                await session.scalars(
                    select(TaskModel)
                    .filter_by(organization_id=organization_id)
                    .filter_by(waiting_for_verification_code=True)
                    .filter_by(workflow_run_id=None)
                    .filter(TaskModel.status.not_in(finalized_task_statuses))
                    .filter(TaskModel.created_at > datetime.now(timezone.utc) - timedelta(hours=1))
                )
            ).all()
            for t in task_rows:
                results.append(
                    {
                        "task_id": t.task_id,
                        "workflow_run_id": None,
                        "verification_code_identifier": t.verification_code_identifier,
                        "verification_code_polling_started_at": (
                            t.verification_code_polling_started_at.isoformat()
                            if t.verification_code_polling_started_at
                            else None
                        ),
                    }
                )
            # Workflow runs waiting for verification (exclude finalized runs)
            finalized_wr_statuses = [s.value for s in WorkflowRunStatus if s.is_final()]
            wr_rows = (
                await session.scalars(
                    select(WorkflowRunModel)
                    .filter_by(organization_id=organization_id)
                    .filter_by(waiting_for_verification_code=True)
                    .filter(WorkflowRunModel.status.not_in(finalized_wr_statuses))
                    .filter(WorkflowRunModel.created_at > datetime.now(timezone.utc) - timedelta(hours=1))
                )
            ).all()
            for wr in wr_rows:
                results.append(
                    {
                        "task_id": None,
                        "workflow_run_id": wr.workflow_run_id,
                        "verification_code_identifier": wr.verification_code_identifier,
                        "verification_code_polling_started_at": (
                            wr.verification_code_polling_started_at.isoformat()
                            if wr.verification_code_polling_started_at
                            else None
                        ),
                    }
                )
        return results

    @db_operation("get_all_organizations")
    async def get_all_organizations(self) -> list[Organization]:
        async with self.Session() as session:
            organizations = (await session.scalars(select(OrganizationModel))).all()
            return [convert_to_organization(organization) for organization in organizations]

    @db_operation("get_organization")
    async def get_organization(self, organization_id: str) -> Organization | None:
        async with self.Session() as session:
            if organization := (
                await session.scalars(select(OrganizationModel).filter_by(organization_id=organization_id))
            ).first():
                return convert_to_organization(organization)
            else:
                return None

    @db_operation("get_organization_by_domain")
    async def get_organization_by_domain(self, domain: str) -> Organization | None:
        async with self.Session() as session:
            if organization := (await session.scalars(select(OrganizationModel).filter_by(domain=domain))).first():
                return convert_to_organization(organization)
            return None

    @db_operation("create_organization")
    async def create_organization(
        self,
        organization_name: str,
        webhook_callback_url: str | None = None,
        max_steps_per_run: int | None = None,
        max_retries_per_step: int | None = None,
        domain: str | None = None,
        organization_id: str | None = None,
        slug: str | None = None,
        derive_slug: bool = True,
    ) -> Organization:
        resolved_organization_id = organization_id or generate_org_id()
        if slug is None and derive_slug:
            base_slug = derive_org_slug(organization_name, resolved_organization_id)
            slug_candidates: Sequence[str | None] = tuple(iter_org_slug_candidates(base_slug, resolved_organization_id))
        else:
            slug_candidates = (slug,)

        last_collision: IntegrityError | None = None
        async with self.Session() as session:
            for slug_candidate in slug_candidates:
                organization = OrganizationModel(
                    organization_id=resolved_organization_id,
                    organization_name=organization_name,
                    webhook_callback_url=webhook_callback_url,
                    slug=slug_candidate,
                    max_steps_per_run=max_steps_per_run,
                    max_retries_per_step=max_retries_per_step,
                    domain=domain,
                )
                session.add(organization)
                try:
                    await session.commit()
                except IntegrityError as exc:
                    exc.hide_parameters = True
                    await session.rollback()
                    if slug is not None or not derive_slug or not is_org_slug_unique_violation(exc):
                        raise
                    last_collision = exc
                    continue
                await session.refresh(organization)
                return convert_to_organization(organization)

        raise OrganizationSlugCollisionError(
            f"Could not assign a unique slug to organization {resolved_organization_id}"
        ) from last_collision

    @db_operation("set_organization_slug_if_missing", expected_errors=(IntegrityError,))
    async def set_organization_slug_if_missing(
        self, organization_id: str, slug: str, expected_slug: str | None = None
    ) -> Organization:
        """Atomically fill a missing slug, or replace ``expected_slug``, and return the stored winner."""
        slug_matches = (
            OrganizationModel.slug.is_(None) if expected_slug is None else OrganizationModel.slug == expected_slug
        )
        async with self.Session() as session:
            organization = await session.scalar(
                update(OrganizationModel)
                .where(
                    OrganizationModel.organization_id == organization_id,
                    slug_matches,
                )
                .values(slug=slug, modified_at=datetime.now(timezone.utc))
                .returning(OrganizationModel)
            )
            if organization is None:
                organization = await session.scalar(
                    select(OrganizationModel).where(OrganizationModel.organization_id == organization_id)
                )
            if organization is None:
                raise NotFoundError
            try:
                await session.commit()
            except IntegrityError as exc:
                exc.hide_parameters = True
                raise
            await session.refresh(organization)
            return convert_to_organization(organization)

    @db_operation("update_organization")
    async def update_organization(
        self,
        organization_id: str,
        organization_name: str | None = None,
        slug: str | None = None,
        update_slug: bool = False,
        webhook_callback_url: str | None = None,
        max_steps_per_run: int | None = None,
        max_steps_per_workflow_run: int | None = None,
        clear_max_steps_per_workflow_run: bool = False,
        max_retries_per_step: int | None = None,
        artifact_url_expiry_seconds: int | None = None,
        clear_artifact_url_expiry_seconds: bool = False,
        default_llm_key: str | None = None,
        clear_default_llm_key: bool = False,
        default_secondary_llm_key: str | None = None,
        clear_default_secondary_llm_key: bool = False,
    ) -> Organization:
        async with self.Session() as session:
            organization = (
                await session.scalars(select(OrganizationModel).filter_by(organization_id=organization_id))
            ).first()
            if not organization:
                raise NotFoundError
            if organization_name:
                organization.organization_name = organization_name
            if update_slug:
                organization.slug = slug
            # ``is not None`` (not truthy): "" clears the webhook, 0 disables retries.
            if webhook_callback_url is not None:
                organization.webhook_callback_url = webhook_callback_url
            if max_steps_per_run is not None:
                organization.max_steps_per_run = max_steps_per_run
            if clear_max_steps_per_workflow_run:
                organization.max_steps_per_workflow_run = None
            elif max_steps_per_workflow_run is not None:
                organization.max_steps_per_workflow_run = max_steps_per_workflow_run
            if max_retries_per_step is not None:
                organization.max_retries_per_step = max_retries_per_step
            # ``clear_*`` decouples "don't update" (None) from "explicitly clear":
            # callers pass ``clear_artifact_url_expiry_seconds=True`` to reset
            # the value to NULL, falling back to the global default.
            if clear_artifact_url_expiry_seconds:
                organization.artifact_url_expiry_seconds = None
            elif artifact_url_expiry_seconds is not None:
                organization.artifact_url_expiry_seconds = artifact_url_expiry_seconds
            if clear_default_llm_key:
                organization.default_llm_key = None
            elif default_llm_key is not None:
                organization.default_llm_key = default_llm_key
            if clear_default_secondary_llm_key:
                organization.default_secondary_llm_key = None
            elif default_secondary_llm_key is not None:
                organization.default_secondary_llm_key = default_secondary_llm_key
            await session.commit()
            await session.refresh(organization)
            remember_organization_created_at(organization.organization_id, organization.created_at)
            return Organization.model_validate(organization)

    @db_operation("has_valid_org_auth_token")
    async def has_valid_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
    ) -> bool:
        """Check token existence without decrypting its secret payload."""
        async with self.Session() as session:
            token_id = await session.scalar(
                select(OrganizationAuthTokenModel.id)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=token_type)
                .filter_by(valid=True)
                .limit(1)
            )
            return token_id is not None

    @overload
    async def get_valid_org_auth_token(
        self,
        organization_id: str,
        token_type: Literal[
            "api",
            "onepassword_service_account",
            "custom_credential_service",
            "custom_llm",
            "google_oauth_client_config",
            "webhook_headers",
        ],
    ) -> OrganizationAuthToken | None: ...

    @overload
    async def get_valid_org_auth_token(  # type: ignore
        self,
        organization_id: str,
        token_type: Literal["azure_client_secret_credential"],
    ) -> AzureOrganizationAuthToken | None: ...

    @overload
    async def get_valid_org_auth_token(  # type: ignore
        self,
        organization_id: str,
        token_type: Literal["bitwarden_credential"],
    ) -> BitwardenOrganizationAuthToken | None: ...

    @overload
    async def get_valid_org_auth_token(  # type: ignore
        self,
        organization_id: str,
        token_type: Literal["twilio_credential"],
    ) -> TwilioOrganizationAuthToken | None: ...

    @db_operation("get_valid_org_auth_token")
    async def get_valid_org_auth_token(
        self,
        organization_id: str,
        token_type: Literal[
            "api",
            "onepassword_service_account",
            "azure_client_secret_credential",
            "bitwarden_credential",
            "custom_credential_service",
            "custom_llm",
            "google_oauth_client_config",
            "webhook_headers",
            "twilio_credential",
        ],
    ) -> (
        OrganizationAuthToken
        | AzureOrganizationAuthToken
        | BitwardenOrganizationAuthToken
        | TwilioOrganizationAuthToken
        | None
    ):
        async with self.Session() as session:
            query = (
                select(OrganizationAuthTokenModel)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=token_type)
                .filter_by(valid=True)
                .order_by(OrganizationAuthTokenModel.created_at.desc())
            )
            if token_type == OrganizationAuthTokenType.api.value:
                query = query.filter(
                    or_(
                        OrganizationAuthTokenModel.expires_at.is_(None),
                        OrganizationAuthTokenModel.expires_at > func.now(),
                    )
                )
            if token := (await session.scalars(query)).first():
                return await convert_to_organization_auth_token(token, token_type)
            else:
                return None

    async def get_webhook_signing_api_key(self, organization_id: str) -> OrganizationAuthToken | None:
        async with self.Session() as session:
            token = (
                await session.scalars(
                    select(OrganizationAuthTokenModel)
                    .filter_by(organization_id=organization_id)
                    .filter_by(token_type=OrganizationAuthTokenType.api.value)
                    .filter_by(valid=True)
                    .order_by(OrganizationAuthTokenModel.created_at.desc())
                )
            ).first()
            if token is None:
                return None
            return await convert_to_organization_auth_token(token, OrganizationAuthTokenType.api)

    async def resolve_webhook_signing_secret(self, organization_id: str, caller_key: str | None) -> str | None:
        """The secret that signs one webhook: ``caller_key`` (the key that started, canceled or replayed the run, never
        the one that started a Task V2 run), else the newest API key. A subclass that lets an organization choose a
        key can ignore ``caller_key``."""
        if caller_key:
            return caller_key
        signer = await self.get_webhook_signing_api_key(organization_id)
        return signer.token if signer is not None else None

    @db_operation("replace_org_auth_token")
    async def replace_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token: str | AzureClientSecretCredential | BitwardenCredential | TwilioCredential,
        encrypted_method: EncryptMethod | None = None,
    ) -> (
        OrganizationAuthToken
        | AzureOrganizationAuthToken
        | BitwardenOrganizationAuthToken
        | TwilioOrganizationAuthToken
    ):
        """Atomically invalidate existing tokens and create a new one in a single transaction."""
        if token_type is OrganizationAuthTokenType.azure_client_secret_credential:
            if not isinstance(token, AzureClientSecretCredential):
                raise TypeError("Expected AzureClientSecretCredential for this token_type")
            plaintext_token = token.model_dump_json()
        elif token_type is OrganizationAuthTokenType.bitwarden_credential:
            if not isinstance(token, BitwardenCredential):
                raise TypeError("Expected BitwardenCredential for this token_type")
            plaintext_token = token.model_dump_json()
        elif token_type is OrganizationAuthTokenType.twilio_credential:
            if not isinstance(token, TwilioCredential):
                raise TypeError("Expected TwilioCredential for this token_type")
            if encrypted_method is None:
                encrypted_method = DEFAULT_ENCRYPT_METHOD
            elif encrypted_method != DEFAULT_ENCRYPT_METHOD:
                raise ValueError(f"Twilio credentials must use {DEFAULT_ENCRYPT_METHOD.value} encryption")
            plaintext_token = token.model_dump_json()
        else:
            if not isinstance(token, str):
                raise TypeError("Expected str token for this token_type")
            plaintext_token = token

        lifecycle = security.api_key_lifecycle(plaintext_token) if token_type is OrganizationAuthTokenType.api else None

        encrypted_token = ""
        if encrypted_method is not None:
            encrypted_token = await encryptor.encrypt(plaintext_token, encrypted_method)
            plaintext_token = ""

        async with self.Session() as session:
            # Invalidate existing tokens
            await session.execute(
                update(OrganizationAuthTokenModel)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=token_type)
                .filter_by(valid=True)
                .values(**_invalidated_token_values(token_type))
            )
            # Create new token
            auth_token = OrganizationAuthTokenModel(
                organization_id=organization_id,
                token_type=token_type,
                token=plaintext_token,
                encrypted_token=encrypted_token,
                encrypted_method=encrypted_method.value if encrypted_method is not None else "",
                expires_at=lifecycle[0] if lifecycle is not None else None,
                key_lookup_digest=lifecycle[1] if lifecycle is not None else None,
            )
            session.add(auth_token)
            await session.flush()
            await session.refresh(auth_token)
            # After the commit another save can already have emptied this row.
            created = await convert_to_organization_auth_token(auth_token, token_type)
            await session.commit()

        return created

    @db_operation("get_valid_org_auth_tokens")
    async def get_valid_org_auth_tokens(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
    ) -> list[OrganizationAuthToken]:
        async with self.Session() as session:
            tokens = (
                await session.scalars(
                    select(OrganizationAuthTokenModel)
                    .filter_by(organization_id=organization_id)
                    .filter_by(token_type=token_type)
                    .filter_by(valid=True)
                    .order_by(OrganizationAuthTokenModel.created_at.desc())
                )
            ).all()
            return [await convert_to_organization_auth_token(token, token_type) for token in tokens]

    @db_operation("get_org_api_auth_token_by_id")
    async def get_org_api_auth_token_by_id(self, organization_id: str, token_id: str) -> OrganizationAuthToken | None:
        """The API key with this id whether or not it is still valid; the caller checks valid and expires_at."""
        async with self.Session() as session:
            token = await session.scalar(
                select(OrganizationAuthTokenModel)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=OrganizationAuthTokenType.api)
                .filter_by(id=token_id)
            )
            if token is None:
                return None
            return await convert_to_organization_auth_token(token, OrganizationAuthTokenType.api)

    @db_operation("delete_org_auth_tokens")
    async def delete_org_auth_tokens(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token_ids: Sequence[str],
    ) -> None:
        if not token_ids:
            return
        async with self.Session() as session:
            await session.execute(
                delete(OrganizationAuthTokenModel)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=token_type)
                .where(OrganizationAuthTokenModel.id.in_(token_ids))
            )
            await session.commit()

    @db_operation("get_valid_org_auth_tokens_by_type")
    async def get_valid_org_auth_tokens_by_type(
        self,
        token_type: OrganizationAuthTokenType,
    ) -> list[OrganizationAuthToken | AzureOrganizationAuthToken | BitwardenOrganizationAuthToken]:
        async with self.Session() as session:
            tokens = (
                await session.scalars(
                    select(OrganizationAuthTokenModel)
                    .filter_by(token_type=token_type)
                    .filter_by(valid=True)
                    .order_by(OrganizationAuthTokenModel.created_at.desc())
                )
            ).all()
            return [await convert_to_organization_auth_token(token, token_type) for token in tokens]

    @db_operation("validate_org_auth_token")
    async def validate_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token: str,
        valid: bool | None = True,
    ) -> OrganizationAuthToken | None:
        async with self.Session() as session:
            query = (
                select(OrganizationAuthTokenModel)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=token_type)
            )
            if valid is not None:
                query = query.filter_by(valid=valid)
            # Twin rows can share a token; a fixed order keeps every pod resolving the same row ID.
            query = query.order_by(OrganizationAuthTokenModel.created_at.desc(), OrganizationAuthTokenModel.id)
            candidates = (await session.scalars(query)).all()
            # Ciphertext is randomized, so the presented token can only be matched by decrypting each candidate.
            for row in await rows_with_secret(candidates, token):
                return await convert_to_organization_auth_token(row, token_type)
            return None

    @db_operation("create_org_auth_token")
    async def create_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token: str | AzureClientSecretCredential | BitwardenCredential,
        encrypted_method: EncryptMethod | None = None,
    ) -> OrganizationAuthToken | AzureOrganizationAuthToken | BitwardenOrganizationAuthToken:
        if token_type is OrganizationAuthTokenType.twilio_credential:
            raise ValueError("Twilio credentials must use replace_org_auth_token")
        if token_type is OrganizationAuthTokenType.azure_client_secret_credential:
            if not isinstance(token, AzureClientSecretCredential):
                raise TypeError("Expected AzureClientSecretCredential for this token_type")
            plaintext_token = token.model_dump_json()
        elif token_type is OrganizationAuthTokenType.bitwarden_credential:
            if not isinstance(token, BitwardenCredential):
                raise TypeError("Expected BitwardenCredential for this token_type")
            plaintext_token = token.model_dump_json()
        else:
            if not isinstance(token, str):
                raise TypeError("Expected str token for this token_type")
            plaintext_token = token

        lifecycle = security.api_key_lifecycle(plaintext_token) if token_type is OrganizationAuthTokenType.api else None

        encrypted_token = ""

        if encrypted_method is not None:
            encrypted_token = await encryptor.encrypt(plaintext_token, encrypted_method)
            plaintext_token = ""

        async with self.Session() as session:
            auth_token = OrganizationAuthTokenModel(
                organization_id=organization_id,
                token_type=token_type,
                token=plaintext_token,
                encrypted_token=encrypted_token,
                encrypted_method=encrypted_method.value if encrypted_method is not None else "",
                expires_at=lifecycle[0] if lifecycle is not None else None,
                key_lookup_digest=lifecycle[1] if lifecycle is not None else None,
            )
            session.add(auth_token)
            await session.commit()
            await session.refresh(auth_token)

        return await convert_to_organization_auth_token(auth_token, token_type)

    @db_operation("update_org_auth_token")
    async def update_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token_id: str,
        token: str | AzureClientSecretCredential | BitwardenCredential,
        encrypted_method: EncryptMethod | None = None,
    ) -> OrganizationAuthToken | AzureOrganizationAuthToken | BitwardenOrganizationAuthToken:
        if token_type is OrganizationAuthTokenType.twilio_credential:
            raise ValueError("Twilio credentials must use replace_org_auth_token")
        if token_type is OrganizationAuthTokenType.azure_client_secret_credential:
            if not isinstance(token, AzureClientSecretCredential):
                raise TypeError("Expected AzureClientSecretCredential for this token_type")
            plaintext_token = token.model_dump_json()
        elif token_type is OrganizationAuthTokenType.bitwarden_credential:
            if not isinstance(token, BitwardenCredential):
                raise TypeError("Expected BitwardenCredential for this token_type")
            plaintext_token = token.model_dump_json()
        else:
            if not isinstance(token, str):
                raise TypeError("Expected str token for this token_type")
            plaintext_token = token

        encrypted_token = ""
        if encrypted_method is not None:
            encrypted_token = await encryptor.encrypt(plaintext_token, encrypted_method)
            plaintext_token = ""

        async with self.Session() as session:
            # One statement, so a delete at the same time cannot leave a value in a row that is no longer valid.
            auth_token = (
                await session.scalars(
                    update(OrganizationAuthTokenModel)
                    .filter_by(id=token_id)
                    .filter_by(organization_id=organization_id)
                    .filter_by(token_type=token_type)
                    .filter_by(valid=True)
                    .values(
                        token=plaintext_token,
                        encrypted_token=encrypted_token,
                        encrypted_method=encrypted_method.value if encrypted_method is not None else "",
                    )
                    .returning(OrganizationAuthTokenModel)
                )
            ).first()
            if auth_token is None:
                raise NotFoundError("Organization auth token not found")

            updated = await convert_to_organization_auth_token(auth_token, token_type)
            await session.commit()

        return updated

    @db_operation("invalidate_org_auth_tokens")
    async def invalidate_org_auth_tokens(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
    ) -> int:
        """Invalidate all existing tokens of a specific type for an organization; returns how many were valid."""
        async with self.Session() as session:
            result = await session.execute(
                update(OrganizationAuthTokenModel)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=token_type)
                .filter_by(valid=True)
                .values(**_invalidated_token_values(token_type))
            )
            await session.commit()
            return result.rowcount

    @db_operation("invalidate_org_auth_token")
    async def invalidate_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token_id: str,
    ) -> None:
        async with self.Session() as session:
            result = await session.execute(
                update(OrganizationAuthTokenModel)
                .filter_by(id=token_id)
                .filter_by(organization_id=organization_id)
                .filter_by(token_type=token_type)
                .filter_by(valid=True)
                .values(**_invalidated_token_values(token_type))
            )
            if result.rowcount == 0:
                raise NotFoundError("Organization auth token not found")
            await session.commit()
