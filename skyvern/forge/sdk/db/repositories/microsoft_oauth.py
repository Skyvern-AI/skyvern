from __future__ import annotations

import datetime
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

import structlog
from sqlalchemy import Select, and_, false, func, not_, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.models import MicrosoftOAuthCredentialModel, OutlookSendDispatchModel
from skyvern.forge.sdk.encrypt.base import EncryptMethod
from skyvern.forge.sdk.schemas.microsoft_oauth import MicrosoftOAuthCredentialBase
from skyvern.forge.sdk.services.request_principal import synthetic_user_id
from skyvern.schemas.emails import GmailSendErrorCode
from skyvern.utils.run_data_scrub import scrub_run_text

LOG = structlog.get_logger()

STATE_PENDING_CONSENT = "pending_consent"
STATE_ACTIVE = "active"
STATE_REVOKED = "revoked"
STATE_ERROR = "error"


@dataclass(frozen=True)
class OutlookSendDispatch:
    id: str
    status: str
    modified_at: datetime.datetime
    error_code: GmailSendErrorCode | None
    provider_status: int | None


def _outlook_dispatch(model: OutlookSendDispatchModel) -> OutlookSendDispatch:
    return OutlookSendDispatch(
        id=model.outlook_send_dispatch_id,
        status=model.status,
        modified_at=model.modified_at,
        error_code=GmailSendErrorCode(model.error_code) if model.error_code else None,
        provider_status=model.provider_status,
    )


def _has_scope(scopes: list[str] | None, expected: str) -> bool:
    return any(isinstance(scope, str) and scope.rsplit("/", 1)[-1] == expected for scope in scopes or [])


def _is_powerbi_connection(scopes_requested: list[str] | None, scopes_granted: list[str] | None) -> bool:
    return _has_scope(scopes_requested, "Dataset.Read.All") or _has_scope(scopes_granted, "Dataset.Read.All")


def _identifying_scope(
    scopes_requested: list[str] | None, scopes_granted: list[str] | None, base_scopes: Mapping[str, list[str]]
) -> str:
    """The scope naming the product a connection was made for. The request decides, since Microsoft can grant more."""
    if _is_powerbi_connection(scopes_requested, scopes_granted):
        return "Dataset.Read.All"
    for scopes in (scopes_requested, scopes_granted):
        for identifying_scope in base_scopes:
            if _has_scope(scopes, identifying_scope):
                return identifying_scope
    return "Mail.Read"


def _can_manage_credential(
    scopes_requested: list[str] | None,
    scopes_granted: list[str] | None,
    owner_user_id: str | None,
    organization_id: str,
    user_id: str | None,
) -> bool:
    return not _is_powerbi_connection(scopes_requested, scopes_granted) or (
        user_id is not None and user_id != f"{organization_id}_user" and user_id == owner_user_id
    )


class InvalidConsentNonceError(ValueError):
    pass


class ReconnectIdentityUnavailableError(ValueError):
    pass


class IncompatibleScopeProfileError(ValueError):
    pass


class PowerBIReconnectAccessDenied(PermissionError):
    pass


class MicrosoftAccountOwnerRequired(PermissionError):
    pass


class SharedAccountScopeDenied(PermissionError):
    pass


@dataclass(frozen=True)
class MicrosoftCredentialAccess:
    """Covers every Microsoft account except Power BI, which keeps its own owner check."""

    organization_id: str
    user_id: str | None
    action: Literal["list", "use", "manage"]
    shared_credential_ids: Select[tuple[str]] | None = None

    def has_person(self) -> bool:
        return bool(
            self.user_id and self.user_id == self.user_id.strip() and self.user_id != f"{self.organization_id}_user"
        )

    def predicate(self) -> ColumnElement[bool]:
        allowed: ColumnElement[bool] = (
            MicrosoftOAuthCredentialModel.initiating_user_id == self.user_id if self.has_person() else false()
        )
        if self.action in {"list", "use"} and self.shared_credential_ids is not None:
            allowed = or_(allowed, MicrosoftOAuthCredentialModel.id.in_(self.shared_credential_ids))
        return and_(MicrosoftOAuthCredentialModel.organization_id == self.organization_id, allowed)


@dataclass(frozen=True)
class PendingConsentContext:
    credential_id: str
    consent_redirect_uri: str | None
    consent_code_verifier: str | None
    state: str = STATE_PENDING_CONSENT
    consent_app_origin: str | None = None
    scopes_requested: list[str] | None = None
    scopes_granted: list[str] | None = None
    tenant_id: str | None = None
    object_id: str | None = None


@dataclass(frozen=True)
class ActiveCredentialCiphertext:
    encrypted_refresh_token: str
    encrypted_method: str | None
    scopes_granted: list[str]
    scopes_requested: list[str] = field(default_factory=list)
    initiating_user_id: str | None = None
    connection_id: str | None = None


@dataclass(frozen=True)
class ActiveCredentialAccess:
    scopes_requested: list[str]
    scopes_granted: list[str]
    initiating_user_id: str | None
    connection_id: str | None


@dataclass(frozen=True)
class RevocableCiphertext:
    exists: bool
    encrypted_refresh_token: str | None = None
    encrypted_method: str | None = None


@dataclass(frozen=True)
class ActiveCustodyConnection:
    scopes_granted: list[str]
    tenant_id: str | None
    object_id: str | None
    initiating_user_id: str | None
    connection_id: str | None
    custody_mode: str | None
    modified_at: datetime.datetime


class MicrosoftOAuthRepository(BaseRepository):
    def _can_create(self, organization_id: str, access: MicrosoftCredentialAccess | None) -> bool:
        return access is None or (access.organization_id == organization_id and access.has_person())

    def _access_filter(
        self,
        organization_id: str,
        access: MicrosoftCredentialAccess | None,
        action: Literal["list", "use", "manage"],
    ) -> ColumnElement[bool]:
        if access is None:
            return true()
        if access.organization_id != organization_id or access.action != action:
            return false()
        return access.predicate()

    def _has_sharing_row(self, organization_id: str) -> ColumnElement[bool]:
        return false()

    def _in_personal_workspace(self, organization_id: str) -> ColumnElement[bool]:
        return false()

    def _recorded_owner(self, organization_id: str) -> ColumnElement[str | None]:
        # An account connected with an organization API key holds the organization's synthetic user, which is no person.
        return func.nullif(
            func.nullif(MicrosoftOAuthCredentialModel.initiating_user_id, ""), synthetic_user_id(organization_id)
        )

    async def _record_shared(self, session: AsyncSession, organization_id: str, credential_id: str) -> None:
        raise NotImplementedError

    @db_operation("get_outlook_send_dispatch")
    async def get_outlook_send_dispatch(self, workflow_run_id: str, execution_key: str) -> OutlookSendDispatch | None:
        async with self.Session() as session:
            row = (
                await session.execute(
                    select(OutlookSendDispatchModel).where(
                        OutlookSendDispatchModel.workflow_run_id == workflow_run_id,
                        OutlookSendDispatchModel.execution_key == execution_key,
                    )
                )
            ).scalar_one_or_none()
            return _outlook_dispatch(row) if row is not None else None

    @db_operation("claim_outlook_send_dispatch")
    async def claim_outlook_send_dispatch(
        self,
        *,
        organization_id: str,
        workflow_run_id: str,
        redaction_workflow_run_id: str,
        execution_key: str,
        block_label: str,
        credential_id: str,
    ) -> OutlookSendDispatch | None:
        async with self.Session() as session:
            row = OutlookSendDispatchModel(
                organization_id=organization_id,
                workflow_run_id=workflow_run_id,
                execution_key=execution_key,
                block_label=scrub_run_text(block_label, redaction_workflow_run_id),
                credential_id=credential_id,
                status="dispatching",
            )
            session.add(row)
            try:
                await session.flush()
                result = _outlook_dispatch(row)
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return None
            return result

    @db_operation("reclaim_failed_outlook_send_dispatch")
    async def reclaim_failed_outlook_send_dispatch(
        self, *, dispatch_id: str, observed_modified_at: datetime.datetime, credential_id: str
    ) -> bool:
        async with self.Session() as session:
            result = await session.execute(
                update(OutlookSendDispatchModel)
                .where(
                    OutlookSendDispatchModel.outlook_send_dispatch_id == dispatch_id,
                    OutlookSendDispatchModel.status == "failed",
                    OutlookSendDispatchModel.modified_at == observed_modified_at,
                )
                .values(status="dispatching", credential_id=credential_id, error_code=None, provider_status=None)
            )
            await session.commit()
            return result.rowcount > 0

    @db_operation("finalize_outlook_send_dispatch")
    async def finalize_outlook_send_dispatch(
        self, *, dispatch_id: str, status: str, error_code: GmailSendErrorCode | None, provider_status: int | None
    ) -> bool:
        async with self.Session() as session:
            result = await session.execute(
                update(OutlookSendDispatchModel)
                .where(
                    OutlookSendDispatchModel.outlook_send_dispatch_id == dispatch_id,
                    OutlookSendDispatchModel.status == "dispatching",
                )
                .values(
                    status=status, error_code=error_code.value if error_code else None, provider_status=provider_status
                )
            )
            await session.commit()
            return result.rowcount > 0

    @db_operation("insert_pending_credential", expected_errors=(MicrosoftAccountOwnerRequired,))
    async def insert_pending_credential(
        self,
        credential_id: str,
        organization_id: str,
        credential_name: str,
        scopes_requested: list[str],
        consent_nonce: str,
        consent_redirect_uri: str,
        consent_expires_at: datetime.datetime,
        consent_code_verifier: str,
        consent_app_origin: str | None = None,
        *,
        access: MicrosoftCredentialAccess | None = None,
    ) -> MicrosoftOAuthCredentialBase:
        if not _is_powerbi_connection(scopes_requested, []) and not self._can_create(organization_id, access):
            raise MicrosoftAccountOwnerRequired("Sign in to connect a Microsoft account")
        async with self.Session() as session:
            model = MicrosoftOAuthCredentialModel(
                id=credential_id,
                organization_id=organization_id,
                credential_name=credential_name,
                state=STATE_PENDING_CONSENT,
                scopes_requested=scopes_requested,
                scopes_granted=[],
                consent_nonce=consent_nonce,
                consent_redirect_uri=consent_redirect_uri,
                consent_expires_at=consent_expires_at,
                consent_app_origin=consent_app_origin,
                consent_code_verifier=consent_code_verifier,
            )
            session.add(model)
            await session.flush()
            result = MicrosoftOAuthCredentialBase.model_validate(model, from_attributes=True)
            await session.commit()
            return result

    @db_operation("load_pending_by_nonce")
    async def load_pending_by_nonce(
        self,
        organization_id: str,
        nonce: str,
        now: datetime.datetime | None = None,
    ) -> PendingConsentContext | None:
        cutoff = now if now is not None else datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        async with self.Session() as session:
            stmt = select(
                MicrosoftOAuthCredentialModel.id,
                MicrosoftOAuthCredentialModel.consent_redirect_uri,
                MicrosoftOAuthCredentialModel.consent_code_verifier,
                MicrosoftOAuthCredentialModel.state,
                MicrosoftOAuthCredentialModel.consent_app_origin,
                MicrosoftOAuthCredentialModel.scopes_requested,
                MicrosoftOAuthCredentialModel.scopes_granted,
                MicrosoftOAuthCredentialModel.tenant_id,
                MicrosoftOAuthCredentialModel.object_id,
            ).where(
                MicrosoftOAuthCredentialModel.consent_nonce == nonce,
                MicrosoftOAuthCredentialModel.organization_id == organization_id,
                MicrosoftOAuthCredentialModel.state.in_([STATE_PENDING_CONSENT, STATE_ACTIVE, STATE_ERROR]),
                MicrosoftOAuthCredentialModel.consent_expires_at >= cutoff,
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                return None
            return PendingConsentContext(
                credential_id=row[0],
                consent_redirect_uri=row[1],
                consent_code_verifier=row[2],
                state=row[3],
                consent_app_origin=row[4],
                scopes_requested=list(row[5] or []),
                scopes_granted=list(row[6] or []),
                tenant_id=row[7],
                object_id=row[8],
            )

    @db_operation(
        "begin_reauthorization",
        expected_errors=(
            ReconnectIdentityUnavailableError,
            IncompatibleScopeProfileError,
            PowerBIReconnectAccessDenied,
            MicrosoftAccountOwnerRequired,
            SharedAccountScopeDenied,
        ),
    )
    async def begin_reauthorization(
        self,
        credential_id: str,
        organization_id: str,
        consent_nonce: str,
        consent_redirect_uri: str,
        consent_expires_at: datetime.datetime,
        consent_code_verifier: str,
        now: datetime.datetime,
        base_scopes: Mapping[str, list[str]],
        requested_scopes: list[str] | None = None,
        consent_app_origin: str | None = None,
        requesting_user_id: str | None = None,
        *,
        access: MicrosoftCredentialAccess | None = None,
        can_share: bool = True,
    ) -> MicrosoftOAuthCredentialBase | None:
        has_sharing_row = self._has_sharing_row(organization_id)
        # Anyone may reconnect a shared account that has no recorded owner, and becomes its owner.
        may_reconnect = or_(
            self._access_filter(organization_id, access, "manage"),
            and_(self._recorded_owner(organization_id).is_(None), has_sharing_row),
        )
        async with self.Session() as session:
            found = (
                await session.execute(
                    select(
                        MicrosoftOAuthCredentialModel,
                        may_reconnect.label("may_reconnect"),
                        and_(has_sharing_row, not_(self._in_personal_workspace(organization_id))).label("is_shared"),
                    )
                    .where(
                        MicrosoftOAuthCredentialModel.id == credential_id,
                        MicrosoftOAuthCredentialModel.organization_id == organization_id,
                        MicrosoftOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                    )
                    .with_for_update(of=MicrosoftOAuthCredentialModel)
                )
            ).one_or_none()
            if found is None:
                return None
            row, allowed, is_shared = found
            existing_is_powerbi = _is_powerbi_connection(row.scopes_requested, row.scopes_granted)
            if not existing_is_powerbi:
                if not self._can_create(organization_id, access):
                    raise MicrosoftAccountOwnerRequired("Sign in to reconnect a Microsoft account")
                if not allowed:
                    return None
            if not row.tenant_id or not row.object_id:
                raise ReconnectIdentityUnavailableError(
                    "This Microsoft connection has no recorded account identity. Create a new connection instead."
                )

            own_scope = _identifying_scope(row.scopes_requested, row.scopes_granted, base_scopes)
            profile_scopes = requested_scopes or base_scopes[own_scope]
            if _identifying_scope(profile_scopes, None, base_scopes) != own_scope:
                raise IncompatibleScopeProfileError(
                    "This Microsoft account was connected for a different app. Connect it again as a separate account."
                )
            if not _can_manage_credential(
                row.scopes_requested,
                row.scopes_granted,
                row.initiating_user_id,
                organization_id,
                requesting_user_id,
            ):
                raise PowerBIReconnectAccessDenied("Only the owner can reconnect this Power BI connection")

            granted_scopes = list(row.scopes_granted or [])
            if (
                is_shared
                and not can_share
                and any(
                    _has_scope(profile_scopes, scope) and not _has_scope(granted_scopes, scope)
                    for scope in ("Mail.Send", "Mail.ReadWrite")
                )
            ):
                raise SharedAccountScopeDenied(
                    "Make this account personal first, then enable sending."
                    if _has_scope(profile_scopes, "Mail.Send") and not _has_scope(granted_scopes, "Mail.Send")
                    else "Make this account personal first, then enable email organization."
                )
            if existing_is_powerbi:
                # Credential reads reject a Power BI row whose requested scopes include anything outside the profile.
                profile_by_name = {scope.rsplit("/", 1)[-1]: scope for scope in base_scopes[own_scope]}
                granted_scopes = [
                    profile_by_name[scope.rsplit("/", 1)[-1]]
                    for scope in granted_scopes
                    if scope.rsplit("/", 1)[-1] in profile_by_name
                ]
            else:
                # Requesting another product's scope would make this row that product's connection.
                granted_scopes = [
                    scope
                    for scope in granted_scopes
                    if scope.rsplit("/", 1)[-1] == own_scope or scope.rsplit("/", 1)[-1] not in base_scopes
                ]
            merged_by_name = {scope.rsplit("/", 1)[-1]: scope for scope in granted_scopes}
            for scope in profile_scopes:
                merged_by_name.setdefault(scope.rsplit("/", 1)[-1], scope)

            # Like Google, an abandoned consent leaves this widened request; reads go by scopes_granted.
            row.scopes_requested = list(merged_by_name.values())
            row.consent_nonce = consent_nonce
            row.consent_redirect_uri = consent_redirect_uri
            row.consent_expires_at = consent_expires_at
            row.consent_code_verifier = consent_code_verifier
            row.consent_app_origin = consent_app_origin
            row.modified_at = now
            await session.flush()
            result = MicrosoftOAuthCredentialBase.model_validate(row, from_attributes=True)
            await session.commit()
            return result

    @db_operation("promote_pending_to_active")
    async def promote_pending_to_active(
        self,
        organization_id: str,
        nonce: str,
        encrypted_refresh_token: str,
        encrypted_method: EncryptMethod,
        scopes_granted: list[str],
        initiating_user_id: str | None,
        tenant_id: str | None,
        object_id: str | None,
        now: datetime.datetime,
        *,
        share: bool = False,
    ) -> MicrosoftOAuthCredentialBase:
        async with self.Session() as session:
            existing_owner = self._recorded_owner(organization_id)
            stmt = (
                update(MicrosoftOAuthCredentialModel)
                .where(
                    MicrosoftOAuthCredentialModel.consent_nonce == nonce,
                    MicrosoftOAuthCredentialModel.organization_id == organization_id,
                    MicrosoftOAuthCredentialModel.state.in_([STATE_PENDING_CONSENT, STATE_ACTIVE, STATE_ERROR]),
                    MicrosoftOAuthCredentialModel.consent_expires_at >= now,
                )
                .values(
                    state=STATE_ACTIVE,
                    encrypted_refresh_token=encrypted_refresh_token,
                    encrypted_method=encrypted_method.value,
                    scopes_granted=scopes_granted,
                    tenant_id=tenant_id or MicrosoftOAuthCredentialModel.tenant_id,
                    object_id=object_id or MicrosoftOAuthCredentialModel.object_id,
                    initiating_user_id=func.coalesce(existing_owner, initiating_user_id),
                    connection_id=MicrosoftOAuthCredentialModel.id,
                    consent_nonce=None,
                    consent_redirect_uri=None,
                    consent_expires_at=None,
                    consent_code_verifier=None,
                    consent_app_origin=None,
                    modified_at=now,
                )
                .returning(MicrosoftOAuthCredentialModel)
            )
            promoted = (await session.execute(stmt)).scalar_one_or_none()
            if promoted is None:
                fallback = (
                    await session.execute(
                        select(MicrosoftOAuthCredentialModel).where(
                            MicrosoftOAuthCredentialModel.consent_nonce == nonce,
                            MicrosoftOAuthCredentialModel.organization_id == organization_id,
                        )
                    )
                ).scalar_one_or_none()
                if fallback is None:
                    raise InvalidConsentNonceError("Unknown OAuth consent nonce")
                if fallback.state not in [STATE_PENDING_CONSENT, STATE_ACTIVE, STATE_ERROR]:
                    raise InvalidConsentNonceError("OAuth consent nonce already consumed")
                raise InvalidConsentNonceError("OAuth consent nonce expired")
            result = MicrosoftOAuthCredentialBase.model_validate(promoted, from_attributes=True)
            if share:
                await self._record_shared(session, organization_id, result.id)
                result.is_shared = True
            await session.commit()
            LOG.info(
                "Promoted pending Microsoft OAuth credential",
                credential_id=result.id,
                organization_id=organization_id,
            )
            return result

    @db_operation("list_active_for_org")
    async def list_active_for_org(
        self, organization_id: str, user_id: str | None = None, *, access: MicrosoftCredentialAccess | None = None
    ) -> list[MicrosoftOAuthCredentialBase]:
        return await self._list_for_org_in_states(organization_id, [STATE_ACTIVE], user_id, access)

    @db_operation("list_visible_for_org")
    async def list_visible_for_org(
        self, organization_id: str, user_id: str | None = None, *, access: MicrosoftCredentialAccess | None = None
    ) -> list[MicrosoftOAuthCredentialBase]:
        return await self._list_for_org_in_states(organization_id, [STATE_ACTIVE, STATE_ERROR], user_id, access)

    async def _list_for_org_in_states(
        self,
        organization_id: str,
        states: list[str],
        user_id: str | None,
        access: MicrosoftCredentialAccess | None,
    ) -> list[MicrosoftOAuthCredentialBase]:
        async with self.Session() as session:
            rows = (
                await session.execute(
                    select(
                        MicrosoftOAuthCredentialModel,
                        self._access_filter(organization_id, access, "list").label("allowed"),
                        self._has_sharing_row(organization_id).label("has_sharing_row"),
                        self._in_personal_workspace(organization_id).label("in_personal_workspace"),
                    )
                    .where(
                        MicrosoftOAuthCredentialModel.organization_id == organization_id,
                        MicrosoftOAuthCredentialModel.state.in_(states),
                    )
                    .order_by(MicrosoftOAuthCredentialModel.created_at.desc())
                )
            ).all()
        credentials: list[MicrosoftOAuthCredentialBase] = []
        for row, allowed, has_sharing_row, in_personal_workspace in rows:
            if _is_powerbi_connection(row.scopes_requested, row.scopes_granted):
                if _can_manage_credential(
                    row.scopes_requested, row.scopes_granted, row.initiating_user_id, organization_id, user_id
                ):
                    credentials.append(MicrosoftOAuthCredentialBase.model_validate(row, from_attributes=True))
                continue
            if not allowed:
                continue
            credential = MicrosoftOAuthCredentialBase.model_validate(row, from_attributes=True)
            credential.is_shared = bool(access is None or has_sharing_row or in_personal_workspace)
            credential.can_make_personal = bool(
                has_sharing_row
                and not in_personal_workspace
                and access
                and access.user_id
                and access.user_id == credential.initiating_user_id
            )
            credentials.append(credential)
        return credentials

    @db_operation("list_for_org")
    async def list_for_org(self, organization_id: str) -> list[MicrosoftOAuthCredentialBase]:
        """Return every credential row for the organization, regardless of state."""
        async with self.Session() as session:
            stmt = (
                select(MicrosoftOAuthCredentialModel)
                .where(MicrosoftOAuthCredentialModel.organization_id == organization_id)
                .order_by(MicrosoftOAuthCredentialModel.created_at.desc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [MicrosoftOAuthCredentialBase.model_validate(r, from_attributes=True) for r in rows]

    @db_operation("load_active_ciphertext")
    async def load_active_ciphertext(
        self,
        organization_id: str,
        credential_id: str,
    ) -> ActiveCredentialCiphertext | None:
        async with self.Session() as session:
            stmt = select(
                MicrosoftOAuthCredentialModel.encrypted_refresh_token,
                MicrosoftOAuthCredentialModel.encrypted_method,
                MicrosoftOAuthCredentialModel.scopes_granted,
                MicrosoftOAuthCredentialModel.scopes_requested,
                MicrosoftOAuthCredentialModel.initiating_user_id,
                MicrosoftOAuthCredentialModel.connection_id,
            ).where(
                MicrosoftOAuthCredentialModel.id == credential_id,
                MicrosoftOAuthCredentialModel.organization_id == organization_id,
                MicrosoftOAuthCredentialModel.state == STATE_ACTIVE,
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                return None
            ciphertext, method, scopes, requested_scopes, initiating_user_id, connection_id = row
            if not ciphertext:
                return None
            return ActiveCredentialCiphertext(
                encrypted_refresh_token=ciphertext,
                encrypted_method=method,
                scopes_granted=list(scopes or []),
                scopes_requested=list(requested_scopes or []),
                initiating_user_id=initiating_user_id,
                connection_id=connection_id,
            )

    @db_operation("load_active_access_metadata")
    async def load_active_access_metadata(
        self,
        organization_id: str,
        credential_id: str,
    ) -> ActiveCredentialAccess | None:
        async with self.Session() as session:
            row = await session.execute(
                select(
                    MicrosoftOAuthCredentialModel.scopes_requested,
                    MicrosoftOAuthCredentialModel.scopes_granted,
                    MicrosoftOAuthCredentialModel.initiating_user_id,
                    MicrosoftOAuthCredentialModel.connection_id,
                ).where(
                    MicrosoftOAuthCredentialModel.id == credential_id,
                    MicrosoftOAuthCredentialModel.organization_id == organization_id,
                    MicrosoftOAuthCredentialModel.state == STATE_ACTIVE,
                    MicrosoftOAuthCredentialModel.encrypted_refresh_token.is_not(None),
                    MicrosoftOAuthCredentialModel.encrypted_refresh_token != "",
                )
            )
            values = row.one_or_none()
            if values is None:
                return None
            requested, granted, initiating_user_id, connection_id = values
            return ActiveCredentialAccess(
                scopes_requested=list(requested or []),
                scopes_granted=list(granted or []),
                initiating_user_id=initiating_user_id,
                connection_id=connection_id,
            )

    @db_operation("can_manage_credential")
    async def can_manage_credential(
        self,
        organization_id: str,
        credential_id: str,
        user_id: str | None,
        *,
        access: MicrosoftCredentialAccess | None = None,
    ) -> bool:
        async with self.Session() as session:
            row = await session.execute(
                select(
                    MicrosoftOAuthCredentialModel.scopes_requested,
                    MicrosoftOAuthCredentialModel.scopes_granted,
                    MicrosoftOAuthCredentialModel.initiating_user_id,
                    self._access_filter(organization_id, access, "manage").label("allowed"),
                ).where(
                    MicrosoftOAuthCredentialModel.id == credential_id,
                    MicrosoftOAuthCredentialModel.organization_id == organization_id,
                    MicrosoftOAuthCredentialModel.state != STATE_REVOKED,
                )
            )
            values = row.one_or_none()
            if values is None:
                return False
            requested, granted, owner_user_id, allowed = values
            if not _is_powerbi_connection(requested, granted):
                return bool(allowed)
            return _can_manage_credential(requested, granted, owner_user_id, organization_id, user_id)

    async def _account_access(
        self, organization_id: str, credential_id: str, access: MicrosoftCredentialAccess
    ) -> tuple[MicrosoftOAuthCredentialBase, bool, bool] | None:
        shared = (
            MicrosoftOAuthCredentialModel.id.in_(access.shared_credential_ids)
            if access.shared_credential_ids is not None
            else false()
        )
        async with self.Session() as session:
            found = (
                await session.execute(
                    select(
                        MicrosoftOAuthCredentialModel,
                        self._access_filter(organization_id, access, access.action).label("allowed"),
                        shared.label("shared"),
                    ).where(
                        MicrosoftOAuthCredentialModel.id == credential_id,
                        MicrosoftOAuthCredentialModel.organization_id == organization_id,
                        MicrosoftOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                    )
                )
            ).one_or_none()
            if found is None or _is_powerbi_connection(found[0].scopes_requested, found[0].scopes_granted):
                return None
            return (
                MicrosoftOAuthCredentialBase.model_validate(found[0], from_attributes=True),
                bool(found[1]),
                bool(found[2]),
            )

    @db_operation("get_authorized_credential")
    async def get_authorized_credential(
        self, organization_id: str, credential_id: str, *, access: MicrosoftCredentialAccess
    ) -> tuple[MicrosoftOAuthCredentialBase, bool] | None:
        """The account and whether the whole organization may use it, when ``access`` allows it. Never Power BI."""
        found = await self._account_access(organization_id, credential_id, access)
        return (found[0], found[2]) if found is not None and found[1] else None

    @db_operation("is_hidden")
    async def is_hidden(self, organization_id: str, credential_id: str, *, access: MicrosoftCredentialAccess) -> bool:
        found = await self._account_access(organization_id, credential_id, access)
        return found is not None and not found[1]

    @db_operation("load_active_custody_connection")
    async def load_active_custody_connection(
        self, organization_id: str, connection_id: str
    ) -> ActiveCustodyConnection | None:
        async with self.Session() as session:
            row = await session.execute(
                select(
                    MicrosoftOAuthCredentialModel.scopes_granted,
                    MicrosoftOAuthCredentialModel.tenant_id,
                    MicrosoftOAuthCredentialModel.object_id,
                    MicrosoftOAuthCredentialModel.initiating_user_id,
                    MicrosoftOAuthCredentialModel.connection_id,
                    MicrosoftOAuthCredentialModel.custody_mode,
                    MicrosoftOAuthCredentialModel.modified_at,
                ).where(
                    MicrosoftOAuthCredentialModel.id == connection_id,
                    MicrosoftOAuthCredentialModel.organization_id == organization_id,
                    MicrosoftOAuthCredentialModel.state == STATE_ACTIVE,
                )
            )
            values = row.one_or_none()
            if values is None:
                return None
            scopes, tenant_id, object_id, initiator, bound_connection, custody_mode, modified_at = values
            if bound_connection not in (None, connection_id) or custody_mode not in (None, "cloud_held"):
                return None
            return ActiveCustodyConnection(
                scopes_granted=list(scopes or []),
                tenant_id=tenant_id,
                object_id=object_id,
                initiating_user_id=initiator,
                connection_id=bound_connection,
                custody_mode=custody_mode,
                modified_at=modified_at,
            )

    @db_operation("load_ciphertext_for_revoke")
    async def load_ciphertext_for_revoke(
        self,
        organization_id: str,
        credential_id: str,
    ) -> RevocableCiphertext:
        async with self.Session() as session:
            stmt = select(
                MicrosoftOAuthCredentialModel.encrypted_refresh_token,
                MicrosoftOAuthCredentialModel.encrypted_method,
            ).where(
                MicrosoftOAuthCredentialModel.id == credential_id,
                MicrosoftOAuthCredentialModel.organization_id == organization_id,
                MicrosoftOAuthCredentialModel.state != STATE_REVOKED,
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                return RevocableCiphertext(exists=False)
            ciphertext, method = row
            if not ciphertext:
                return RevocableCiphertext(exists=True)
            return RevocableCiphertext(
                exists=True,
                encrypted_refresh_token=ciphertext,
                encrypted_method=method,
            )

    @db_operation("rename_active")
    async def rename_active(
        self,
        organization_id: str,
        credential_id: str,
        credential_name: str,
        now: datetime.datetime,
    ) -> MicrosoftOAuthCredentialBase | None:
        async with self.Session() as session:
            stmt = (
                update(MicrosoftOAuthCredentialModel)
                .where(
                    MicrosoftOAuthCredentialModel.id == credential_id,
                    MicrosoftOAuthCredentialModel.organization_id == organization_id,
                    MicrosoftOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                )
                .values(credential_name=credential_name, modified_at=now)
                .returning(MicrosoftOAuthCredentialModel)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            result = MicrosoftOAuthCredentialBase.model_validate(row, from_attributes=True)
            await session.commit()
            return result

    @db_operation("update_active_refresh_token")
    async def update_active_refresh_token(
        self,
        *,
        organization_id: str,
        credential_id: str,
        encrypted_refresh_token: str | None = None,
        encrypted_method: EncryptMethod | None = None,
        tenant_id: str | None = None,
        object_id: str | None = None,
        initiating_user_id: str | None = None,
        connection_id: str | None = None,
        custody_mode: str | None = None,
        now: datetime.datetime,
        touch_modified_at: bool = True,
        expected_encrypted_refresh_token: str | None = None,
    ) -> bool:
        values: dict[str, object] = {"modified_at": now} if touch_modified_at else {}
        if encrypted_refresh_token is not None:
            if encrypted_method is None:
                raise ValueError("encrypted method is required with a refresh token")
            if expected_encrypted_refresh_token is None:
                raise ValueError("expected encrypted refresh token is required for token updates")
            if not touch_modified_at:
                raise ValueError("token updates must advance modified_at")
            values.update(
                encrypted_refresh_token=encrypted_refresh_token,
                encrypted_method=encrypted_method.value,
            )
        metadata = (
            ("tenant_id", tenant_id),
            ("object_id", object_id),
            ("initiating_user_id", initiating_user_id),
            ("connection_id", connection_id),
            ("custody_mode", custody_mode),
        )
        for name, value in metadata:
            if value is not None:
                values[name] = func.coalesce(getattr(MicrosoftOAuthCredentialModel, name), value)
        if not touch_modified_at and not any(value is not None for _, value in metadata):
            return False
        conditions = [
            MicrosoftOAuthCredentialModel.id == credential_id,
            MicrosoftOAuthCredentialModel.organization_id == organization_id,
            MicrosoftOAuthCredentialModel.state == STATE_ACTIVE,
        ]
        if not touch_modified_at:
            conditions.append(
                or_(
                    *(
                        getattr(MicrosoftOAuthCredentialModel, name).is_(None)
                        for name, value in metadata
                        if value is not None
                    )
                )
            )
        if expected_encrypted_refresh_token is not None:
            conditions.append(MicrosoftOAuthCredentialModel.encrypted_refresh_token == expected_encrypted_refresh_token)
        async with self.Session() as session:
            stmt = update(MicrosoftOAuthCredentialModel).where(*conditions).values(**values)
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount > 0

    @db_operation("mark_needs_reconnect")
    async def mark_needs_reconnect(
        self,
        *,
        organization_id: str,
        credential_id: str,
        expected_encrypted_refresh_token: str,
        now: datetime.datetime,
    ) -> bool:
        """Flip an active credential to ``error`` after Microsoft rejects its refresh token.

        No-op when the row was reconnected or rotated after the failing refresh loaded it.
        """
        async with self.Session() as session:
            stmt = (
                update(MicrosoftOAuthCredentialModel)
                .where(
                    MicrosoftOAuthCredentialModel.id == credential_id,
                    MicrosoftOAuthCredentialModel.organization_id == organization_id,
                    MicrosoftOAuthCredentialModel.state == STATE_ACTIVE,
                    MicrosoftOAuthCredentialModel.encrypted_refresh_token == expected_encrypted_refresh_token,
                )
                .values(state=STATE_ERROR, modified_at=now)
            )
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount > 0

    @db_operation("update_email_address")
    async def update_email_address(
        self,
        *,
        organization_id: str,
        credential_id: str,
        email_address: str,
        only_if_null: bool,
    ) -> bool:
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        async with self.Session() as session:
            filters = [
                MicrosoftOAuthCredentialModel.id == credential_id,
                MicrosoftOAuthCredentialModel.organization_id == organization_id,
                MicrosoftOAuthCredentialModel.state == STATE_ACTIVE,
            ]
            if only_if_null:
                filters.append(MicrosoftOAuthCredentialModel.email_address.is_(None))
            stmt = (
                update(MicrosoftOAuthCredentialModel)
                .where(*filters)
                .values(email_address=email_address, modified_at=now)
            )
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount > 0

    @db_operation("mark_revoked_and_scrub")
    async def mark_revoked_and_scrub(
        self,
        organization_id: str,
        credential_id: str,
        now: datetime.datetime,
        *,
        only_if: ColumnElement[bool] | None = None,
    ) -> str | None:
        async with self.Session() as session:
            stmt = (
                update(MicrosoftOAuthCredentialModel)
                .where(
                    MicrosoftOAuthCredentialModel.id == credential_id,
                    MicrosoftOAuthCredentialModel.organization_id == organization_id,
                    MicrosoftOAuthCredentialModel.state != STATE_REVOKED,
                    true() if only_if is None else only_if,
                )
                .values(
                    state=STATE_REVOKED,
                    encrypted_refresh_token=None,
                    encrypted_method=None,
                    email_address=None,
                    consent_nonce=None,
                    consent_redirect_uri=None,
                    consent_expires_at=None,
                    consent_code_verifier=None,
                    consent_app_origin=None,
                    modified_at=now,
                )
                .returning(MicrosoftOAuthCredentialModel.id)
            )
            revoked_id = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
            return revoked_id
