from __future__ import annotations

import datetime
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import and_, case, false, func, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.models import GmailSendDispatchModel, GoogleOAuthCredentialModel
from skyvern.forge.sdk.encrypt.base import EncryptMethod
from skyvern.forge.sdk.schemas.google_oauth import DEFAULT_CREDENTIAL_NAME, GoogleOAuthCredentialBase
from skyvern.schemas.emails import GmailSendErrorCode

# Credential lifecycle states. Kept as plain strings so DB rows survive code rewrites;
# the CHECK constraint in the migration pins the valid set. The repository owns these
# because the DB schema defines them — service re-exports for callers that previously
# imported through the service module.
STATE_PENDING_CONSENT = "pending_consent"
STATE_ACTIVE = "active"
STATE_REVOKED = "revoked"
STATE_ERROR = "error"

DISPATCH_DISPATCHING = "dispatching"
DISPATCH_ACCEPTED = "accepted"
DISPATCH_FAILED = "failed"


class InvalidConsentNonceError(ValueError):
    """Raised when the OAuth callback nonce is unknown, expired, or already consumed.

    Defined here (not in the service) because ``promote_pending_to_active`` is the
    only place it's raised — keeping it next to the raiser avoids the
    service<->repo circular import that an in-method import previously dodged.
    """


class GmailSendUpgradeUnavailableError(ValueError):
    """Raised when send permission is requested for a connection that has no stored account identity."""


@dataclass(frozen=True)
class PendingConsentContext:
    credential_id: str
    consent_redirect_uri: str | None
    consent_code_verifier: str | None
    state: str = STATE_PENDING_CONSENT
    consent_app_origin: str | None = None
    client_id: str | None = None
    scopes_requested: tuple[str, ...] = ()
    scopes_granted: tuple[str, ...] = ()
    email_address: str | None = None
    google_subject: str | None = None
    is_claim: bool = False


@dataclass(frozen=True)
class GmailSendDispatch:
    gmail_send_dispatch_id: str
    status: str
    modified_at: datetime.datetime
    provider_message_id: str | None = None
    error_code: GmailSendErrorCode | None = None
    provider_status: int | None = None
    provider_reason: str | None = None


def _to_gmail_send_dispatch(model: GmailSendDispatchModel) -> GmailSendDispatch:
    return GmailSendDispatch(
        gmail_send_dispatch_id=model.gmail_send_dispatch_id,
        status=model.status,
        modified_at=model.modified_at,
        provider_message_id=model.provider_message_id,
        error_code=GmailSendErrorCode(model.error_code) if model.error_code else None,
        provider_status=model.provider_status,
        provider_reason=model.provider_reason,
    )


@dataclass(frozen=True)
class ActiveCredentialCiphertext:
    encrypted_refresh_token: str
    encrypted_method: EncryptMethod
    scopes_granted: list[str]
    client_id: str | None = None
    credential_version: datetime.datetime | None = None
    initiating_user_id: str | None = None


@dataclass(frozen=True)
class RevocableCiphertext:
    exists: bool
    encrypted_refresh_token: str | None = None
    encrypted_method: EncryptMethod | None = None
    google_subject: str | None = None
    email_address: str | None = None
    client_id: str | None = None


def _google_project_number(client_id: str | None) -> str | None:
    match = re.match(r"\d+", client_id or "")
    return match.group() if match else None


@dataclass(frozen=True)
class GoogleCredentialAccess:
    organization_id: str
    user_id: str | None
    action: Literal["list", "use", "manage", "claim"]
    shared_credential_ids: Select[tuple[str]] | None = None

    def valid_for(self, organization_id: str, action: Literal["list", "use", "manage", "claim"]) -> bool:
        return bool(
            self.action == action
            and self.organization_id
            and self.organization_id == organization_id
            and (self._has_human_owner() or (action in {"list", "use"} and self.shared_credential_ids is not None))
        )

    def _has_human_owner(self) -> bool:
        return bool(
            self.user_id and self.user_id == self.user_id.strip() and self.user_id != f"{self.organization_id}_user"
        )

    def predicate(self, action: Literal["list", "use", "manage", "claim"]) -> ColumnElement[bool]:
        if not self.valid_for(self.organization_id, action):
            return false()
        if action == "claim":
            if self.shared_credential_ids is None:
                return false()
            return and_(
                GoogleOAuthCredentialModel.organization_id == self.organization_id,
                GoogleOAuthCredentialModel.id.in_(self.shared_credential_ids),
                GoogleOAuthCredentialModel.initiating_user_id.is_(None),
                or_(
                    GoogleOAuthCredentialModel.google_subject.is_not(None),
                    GoogleOAuthCredentialModel.email_address.is_not(None),
                ),
            )
        owner: ColumnElement[bool] = (
            GoogleOAuthCredentialModel.initiating_user_id == self.user_id if self._has_human_owner() else false()
        )
        if action in {"list", "use"} and self.shared_credential_ids is not None:
            owner = or_(owner, GoogleOAuthCredentialModel.id.in_(self.shared_credential_ids))
        return and_(GoogleOAuthCredentialModel.organization_id == self.organization_id, owner)


class GoogleOAuthRepository(BaseRepository):
    """All DB access for Google OAuth credentials. Owns session lifecycle."""

    def _can_create(self, organization_id: str, access: GoogleCredentialAccess | None) -> bool:
        return access is None or access.valid_for(organization_id, "manage")

    def _access_filter(
        self,
        organization_id: str,
        access: GoogleCredentialAccess | None,
        action: Literal["list", "use", "manage", "claim"],
    ) -> ColumnElement[bool]:
        if access is None:
            return true()
        if not access.valid_for(organization_id, action):
            return false()
        return access.predicate(action)

    @db_operation("insert_pending_credential")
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
        client_id: str | None = None,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> GoogleOAuthCredentialBase:
        if not self._can_create(organization_id, access):
            raise PermissionError("Google credential access denied")
        async with self.Session() as session:
            model = GoogleOAuthCredentialModel(
                id=credential_id,
                organization_id=organization_id,
                credential_name=credential_name,
                provider="google",
                state=STATE_PENDING_CONSENT,
                scopes_requested=scopes_requested,
                scopes_granted=[],
                consent_nonce=consent_nonce,
                consent_redirect_uri=consent_redirect_uri,
                consent_expires_at=consent_expires_at,
                consent_app_origin=consent_app_origin,
                consent_code_verifier=consent_code_verifier,
                client_id=client_id,
                initiating_user_id=access.user_id if access else None,
            )
            session.add(model)
            await session.flush()
            result = GoogleOAuthCredentialBase.model_validate(model, from_attributes=True)
            await session.commit()
            return result

    @db_operation("load_pending_by_nonce")
    async def load_pending_by_nonce(
        self,
        organization_id: str,
        nonce: str,
        now: datetime.datetime | None = None,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> PendingConsentContext | None:
        # Reject expired rows here so the route layer doesn't burn Google's one-time
        # auth code on a doomed exchange — promote_pending_to_active would catch the
        # stale nonce, but only after the code has already been consumed.
        cutoff = now if now is not None else datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        async with self.Session() as session:
            # A consent nonce lives on a fresh ``pending_consent`` row (first connect) or on an
            # existing ``active``/``error`` row that is being re-authorized in place. The nonce is
            # globally unique while set, so matching nonce + org + unexpired identifies the row in
            # either case; a successful promotion (or revoke) nulls the nonce afterward.
            stmt = select(
                GoogleOAuthCredentialModel.id,
                GoogleOAuthCredentialModel.consent_redirect_uri,
                GoogleOAuthCredentialModel.consent_code_verifier,
                GoogleOAuthCredentialModel.state,
                GoogleOAuthCredentialModel.consent_app_origin,
                GoogleOAuthCredentialModel.client_id,
                GoogleOAuthCredentialModel.scopes_requested,
                GoogleOAuthCredentialModel.scopes_granted,
                GoogleOAuthCredentialModel.email_address,
                GoogleOAuthCredentialModel.google_subject,
            ).where(
                GoogleOAuthCredentialModel.consent_nonce == nonce,
                GoogleOAuthCredentialModel.organization_id == organization_id,
                GoogleOAuthCredentialModel.state.in_([STATE_PENDING_CONSENT, STATE_ACTIVE, STATE_ERROR]),
                GoogleOAuthCredentialModel.consent_expires_at >= cutoff,
                self._access_filter(
                    organization_id, access, "claim" if access and access.action == "claim" else "manage"
                ),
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
                client_id=row[5],
                scopes_requested=tuple(row[6] or ()),
                scopes_granted=tuple(row[7] or ()),
                email_address=row[8],
                google_subject=row[9],
                is_claim=access is not None and access.action == "claim",
            )

    @db_operation("get_credential")
    async def get_credential(
        self, organization_id: str, credential_id: str, *, access: GoogleCredentialAccess | None = None
    ) -> GoogleOAuthCredentialBase | None:
        async with self.Session() as session:
            row = (
                await session.execute(
                    select(GoogleOAuthCredentialModel).where(
                        GoogleOAuthCredentialModel.id == credential_id,
                        GoogleOAuthCredentialModel.organization_id == organization_id,
                        self._access_filter(organization_id, access, access.action if access else "list"),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return GoogleOAuthCredentialBase.model_validate(row, from_attributes=True)

    @db_operation("get_authorized_credential")
    async def get_authorized_credential(
        self, organization_id: str, credential_id: str, *, access: GoogleCredentialAccess
    ) -> tuple[GoogleOAuthCredentialBase, bool] | None:
        shared = (
            GoogleOAuthCredentialModel.id.in_(access.shared_credential_ids)
            if access.shared_credential_ids is not None
            else false()
        )
        async with self.Session() as session:
            row = (
                await session.execute(
                    select(GoogleOAuthCredentialModel, shared).where(
                        GoogleOAuthCredentialModel.id == credential_id,
                        GoogleOAuthCredentialModel.organization_id == organization_id,
                        self._access_filter(organization_id, access, access.action),
                    )
                )
            ).one_or_none()
            if row is None:
                return None
            return GoogleOAuthCredentialBase.model_validate(row[0], from_attributes=True), bool(row[1])

    @db_operation("begin_reauthorization", expected_errors=(GmailSendUpgradeUnavailableError,))
    async def begin_reauthorization(
        self,
        credential_id: str,
        organization_id: str,
        consent_nonce: str,
        consent_redirect_uri: str,
        consent_expires_at: datetime.datetime,
        consent_code_verifier: str,
        now: datetime.datetime,
        consent_app_origin: str | None = None,
        client_id: str | None = None,
        requested_scopes: list[str] | None = None,
        fallback_scopes: list[str] | None = None,
        adjust_scopes: Callable[[GoogleOAuthCredentialBase, list[str]], list[str]] | None = None,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> GoogleOAuthCredentialBase | None:
        """Stamp a fresh consent challenge onto an existing connectable row so re-auth
        preserves the credential id.

        The row's live ``encrypted_refresh_token`` and ``state`` are left untouched, so any
        workflow referencing this credential keeps working until the callback promotes it with
        the new token. Only ``active``/``error`` rows are re-authorizable; returns None otherwise.
        """
        async with self.Session() as session:
            stmt = (
                select(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.id == credential_id,
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    GoogleOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                    self._access_filter(
                        organization_id, access, "claim" if access and access.action == "claim" else "manage"
                    ),
                )
                .with_for_update()
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            scopes = list(
                requested_scopes
                if requested_scopes is not None
                else row.scopes_requested or row.scopes_granted or fallback_scopes or []
            )
            if adjust_scopes is not None:
                scopes = adjust_scopes(GoogleOAuthCredentialBase.model_validate(row, from_attributes=True), scopes)
            row.scopes_requested = scopes
            row.consent_nonce = consent_nonce
            row.consent_redirect_uri = consent_redirect_uri
            row.consent_expires_at = consent_expires_at
            row.consent_code_verifier = consent_code_verifier
            row.consent_app_origin = consent_app_origin
            row.client_id = client_id
            row.modified_at = now
            await session.flush()
            result = GoogleOAuthCredentialBase.model_validate(row, from_attributes=True)
            await session.commit()
            return result

    @db_operation("mark_needs_reconnect")
    async def mark_needs_reconnect(
        self,
        organization_id: str,
        credential_id: str,
        now: datetime.datetime,
        expected_version: datetime.datetime | None = None,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> str | None:
        """Flip an active credential to ``error`` after its refresh token is rejected upstream.

        No-op when the row is no longer active or changed after the failing refresh loaded it.
        """
        async with self.Session() as session:
            filters = [
                GoogleOAuthCredentialModel.id == credential_id,
                GoogleOAuthCredentialModel.organization_id == organization_id,
                GoogleOAuthCredentialModel.state == STATE_ACTIVE,
                self._access_filter(organization_id, access, "use"),
            ]
            if expected_version is not None:
                filters.append(GoogleOAuthCredentialModel.modified_at == expected_version)
            stmt = (
                update(GoogleOAuthCredentialModel)
                .where(*filters)
                .values(state=STATE_ERROR, modified_at=now)
                .returning(GoogleOAuthCredentialModel.id)
            )
            flipped = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
            return flipped

    @db_operation("mark_active_mismatched_client_as_error")
    async def mark_active_mismatched_client_as_error(
        self,
        organization_id: str,
        new_client_id: str | None,
        now: datetime.datetime,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> list[str]:
        async with self.Session() as session:
            filters = [
                GoogleOAuthCredentialModel.organization_id == organization_id,
                GoogleOAuthCredentialModel.state == STATE_ACTIVE,
                GoogleOAuthCredentialModel.client_id.is_not(None),
                self._access_filter(organization_id, access, "manage"),
            ]
            if new_client_id is not None:
                filters.append(GoogleOAuthCredentialModel.client_id != new_client_id)
            stmt = (
                update(GoogleOAuthCredentialModel)
                .where(*filters)
                .values(
                    state=STATE_ERROR,
                    modified_at=now,
                )
                .returning(GoogleOAuthCredentialModel.id)
            )
            flipped = list((await session.execute(stmt)).scalars().all())
            await session.commit()
            return flipped

    @db_operation("count_active_mismatched_client")
    async def count_active_mismatched_client(
        self, organization_id: str, new_client_id: str | None, *, access: GoogleCredentialAccess | None = None
    ) -> int:
        filters = [
            GoogleOAuthCredentialModel.organization_id == organization_id,
            GoogleOAuthCredentialModel.state == STATE_ACTIVE,
            GoogleOAuthCredentialModel.client_id.is_not(None),
            self._access_filter(organization_id, access, "manage"),
        ]
        if new_client_id is not None:
            filters.append(GoogleOAuthCredentialModel.client_id != new_client_id)
        async with self.Session() as session:
            return int(
                await session.scalar(select(func.count()).select_from(GoogleOAuthCredentialModel).where(*filters)) or 0
            )

    @db_operation("list_active_mismatched_client_ids")
    async def list_active_mismatched_client_ids(
        self, organization_id: str, new_client_id: str | None, *, access: GoogleCredentialAccess | None = None
    ) -> list[str]:
        filters = [
            GoogleOAuthCredentialModel.organization_id == organization_id,
            GoogleOAuthCredentialModel.state == STATE_ACTIVE,
            GoogleOAuthCredentialModel.client_id.is_not(None),
            self._access_filter(organization_id, access, "manage"),
        ]
        if new_client_id is not None:
            filters.append(GoogleOAuthCredentialModel.client_id != new_client_id)
        async with self.Session() as session:
            return list((await session.scalars(select(GoogleOAuthCredentialModel.id).where(*filters))).all())

    async def _record_shared(self, session: AsyncSession, organization_id: str, credential_id: str) -> None:
        """Open-source builds have no personal accounts, so there is no sharing to record."""

    @db_operation("promote_pending_to_active")
    async def promote_pending_to_active(
        self,
        organization_id: str,
        nonce: str,
        encrypted_refresh_token: str,
        encrypted_method: EncryptMethod,
        scopes_granted: list[str],
        now: datetime.datetime,
        initiating_user_id: str | None = None,
        google_subject: str | None = None,
        email_address: str | None = None,
        *,
        credential_id: str | None = None,
        access: GoogleCredentialAccess | None = None,
        default_name: str | None = None,
        share: bool = False,
    ) -> GoogleOAuthCredentialBase:
        if access is not None and initiating_user_id != access.user_id:
            raise InvalidConsentNonceError("Unknown or already consumed OAuth consent nonce")
        claim = access is not None and access.action == "claim"
        if claim and (not google_subject or not email_address):
            raise InvalidConsentNonceError("Unknown or already consumed OAuth consent nonce")
        claim_identity = (
            or_(
                GoogleOAuthCredentialModel.google_subject == google_subject,
                and_(
                    GoogleOAuthCredentialModel.google_subject.is_(None),
                    func.lower(func.trim(GoogleOAuthCredentialModel.email_address)) == email_address,
                ),
            )
            if claim
            else true()
        )
        async with self.Session() as session:
            # Promotes both a first-connect row (``pending_consent``) and an in-place re-auth of an
            # existing ``active``/``error`` row: whichever row currently holds this nonce receives the
            # new refresh token and is (re)set to ``active``, preserving the credential id so workflows
            # keep referencing the same connection.
            stmt = (
                update(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.consent_nonce == nonce,
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    GoogleOAuthCredentialModel.id == credential_id if credential_id is not None else true(),
                    GoogleOAuthCredentialModel.state.in_([STATE_PENDING_CONSENT, STATE_ACTIVE, STATE_ERROR]),
                    GoogleOAuthCredentialModel.consent_expires_at >= now,
                    self._access_filter(organization_id, access, "claim" if claim else "manage"),
                    claim_identity,
                )
                .values(
                    state=STATE_ACTIVE,
                    encrypted_refresh_token=encrypted_refresh_token,
                    encrypted_method=encrypted_method.value,
                    scopes_granted=scopes_granted,
                    email_address=func.coalesce(email_address, GoogleOAuthCredentialModel.email_address),
                    google_subject=func.coalesce(google_subject, GoogleOAuthCredentialModel.google_subject),
                    initiating_user_id=(
                        initiating_user_id if access is None or claim else GoogleOAuthCredentialModel.initiating_user_id
                    ),
                    consent_nonce=None,
                    consent_redirect_uri=None,
                    consent_expires_at=None,
                    consent_code_verifier=None,
                    consent_app_origin=None,
                    modified_at=now,
                )
                .returning(GoogleOAuthCredentialModel)
            )
            if default_name is not None:
                names = await session.scalars(
                    select(GoogleOAuthCredentialModel.credential_name).where(
                        GoogleOAuthCredentialModel.organization_id == organization_id,
                        GoogleOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                    )
                )
                taken = {name.strip().casefold() for name in names}
                candidate = default_name
                suffix = 2
                while candidate.strip().casefold() in taken:
                    candidate = f"{default_name} {suffix}"
                    suffix += 1
                stmt = stmt.values(
                    credential_name=case(
                        (GoogleOAuthCredentialModel.credential_name == DEFAULT_CREDENTIAL_NAME, candidate),
                        else_=GoogleOAuthCredentialModel.credential_name,
                    )
                )
            promoted = (await session.execute(stmt)).scalar_one_or_none()
            if promoted is None:
                fallback = (
                    await session.execute(
                        select(GoogleOAuthCredentialModel).where(
                            GoogleOAuthCredentialModel.consent_nonce == nonce,
                            GoogleOAuthCredentialModel.organization_id == organization_id,
                            GoogleOAuthCredentialModel.id == credential_id if credential_id is not None else true(),
                            self._access_filter(organization_id, access, "claim" if claim else "manage"),
                            claim_identity,
                        )
                    )
                ).scalar_one_or_none()
                # A successful promotion (or revoke) nulls the nonce, so a missing row means the
                # nonce is unknown or already consumed. A row that still holds the nonce but failed
                # the UPDATE only failed the expiry guard.
                if fallback is None:
                    raise InvalidConsentNonceError("Unknown or already consumed OAuth consent nonce")
                raise InvalidConsentNonceError("OAuth consent nonce expired")
            result = GoogleOAuthCredentialBase.model_validate(promoted, from_attributes=True)
            if share:
                await self._record_shared(session, organization_id, result.id)
                result.is_shared = True
            await session.commit()
            return result

    @db_operation("list_active_for_org")
    async def list_active_for_org(
        self, organization_id: str, *, access: GoogleCredentialAccess | None = None
    ) -> list[GoogleOAuthCredentialBase]:
        async with self.Session() as session:
            stmt = (
                select(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    GoogleOAuthCredentialModel.state == STATE_ACTIVE,
                    self._access_filter(organization_id, access, "list"),
                )
                .order_by(GoogleOAuthCredentialModel.created_at.desc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [GoogleOAuthCredentialBase.model_validate(r, from_attributes=True) for r in rows]

    @db_operation("list_for_org")
    async def list_for_org(
        self, organization_id: str, *, access: GoogleCredentialAccess | None = None
    ) -> list[GoogleOAuthCredentialBase]:
        """Return every credential row for the organization, regardless of state."""
        async with self.Session() as session:
            stmt = (
                select(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    self._access_filter(organization_id, access, "list"),
                )
                .order_by(GoogleOAuthCredentialModel.created_at.desc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [GoogleOAuthCredentialBase.model_validate(r, from_attributes=True) for r in rows]

    @db_operation("list_visible_for_org")
    async def list_visible_for_org(
        self, organization_id: str, *, access: GoogleCredentialAccess | None = None
    ) -> list[GoogleOAuthCredentialBase]:
        async with self.Session() as session:
            stmt = (
                select(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    GoogleOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                    self._access_filter(organization_id, access, "list"),
                )
                .order_by(GoogleOAuthCredentialModel.created_at.desc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [GoogleOAuthCredentialBase.model_validate(r, from_attributes=True) for r in rows]

    @db_operation("list_hidden_for_org")
    async def list_hidden_for_org(
        self, organization_id: str, *, access: GoogleCredentialAccess
    ) -> list[GoogleOAuthCredentialBase]:
        async with self.Session() as session:
            stmt = select(GoogleOAuthCredentialModel).where(
                GoogleOAuthCredentialModel.organization_id == organization_id,
                GoogleOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                # A row with no owner makes the filter NULL, and NOT NULL would drop it.
                self._access_filter(organization_id, access, "list").is_not(True),
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [GoogleOAuthCredentialBase.model_validate(r, from_attributes=True) for r in rows]

    @db_operation("load_active_ciphertext")
    async def load_active_ciphertext(
        self,
        organization_id: str,
        credential_id: str,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> ActiveCredentialCiphertext | None:
        async with self.Session() as session:
            stmt = select(
                GoogleOAuthCredentialModel.encrypted_refresh_token,
                GoogleOAuthCredentialModel.encrypted_method,
                GoogleOAuthCredentialModel.scopes_granted,
                GoogleOAuthCredentialModel.client_id,
                GoogleOAuthCredentialModel.modified_at,
                GoogleOAuthCredentialModel.initiating_user_id,
            ).where(
                GoogleOAuthCredentialModel.id == credential_id,
                GoogleOAuthCredentialModel.organization_id == organization_id,
                GoogleOAuthCredentialModel.state == STATE_ACTIVE,
                self._access_filter(organization_id, access, "use"),
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                return None
            ciphertext, method, scopes, client_id, credential_version, initiating_user_id = row
            if not ciphertext or not method:
                return None
            return ActiveCredentialCiphertext(
                encrypted_refresh_token=ciphertext,
                encrypted_method=EncryptMethod(method),
                scopes_granted=list(scopes or []),
                client_id=client_id,
                credential_version=credential_version,
                initiating_user_id=initiating_user_id,
            )

    @db_operation("load_ciphertext_for_revoke")
    async def load_ciphertext_for_revoke(
        self,
        organization_id: str,
        credential_id: str,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> RevocableCiphertext:
        async with self.Session() as session:
            stmt = select(
                GoogleOAuthCredentialModel.encrypted_refresh_token,
                GoogleOAuthCredentialModel.encrypted_method,
                GoogleOAuthCredentialModel.google_subject,
                GoogleOAuthCredentialModel.email_address,
                GoogleOAuthCredentialModel.client_id,
            ).where(
                GoogleOAuthCredentialModel.id == credential_id,
                GoogleOAuthCredentialModel.organization_id == organization_id,
                GoogleOAuthCredentialModel.state != STATE_REVOKED,
                self._access_filter(organization_id, access, "manage"),
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                return RevocableCiphertext(exists=False)
            ciphertext, method, google_subject, email_address, client_id = row
            if not ciphertext or not method:
                return RevocableCiphertext(exists=True)
            return RevocableCiphertext(
                exists=True,
                encrypted_refresh_token=ciphertext,
                encrypted_method=EncryptMethod(method),
                google_subject=google_subject,
                email_address=email_address,
                client_id=client_id,
            )

    @db_operation("has_other_active_connection")
    async def has_other_active_connection(
        self,
        credential_id: str,
        *,
        google_subject: str | None,
        email_address: str | None,
        client_id: str | None,
    ) -> bool:
        """Whether another active connection uses the same Google account and Google Cloud project. Takes no caller
        access on purpose: Google revokes such connections together, in every organization."""
        same_account: list[ColumnElement[bool]] = []
        if google_subject:
            same_account.append(GoogleOAuthCredentialModel.google_subject == google_subject)
        if email_address:
            same_address = (
                func.lower(func.trim(GoogleOAuthCredentialModel.email_address)) == email_address.strip().lower()
            )
            same_account.append(
                and_(GoogleOAuthCredentialModel.google_subject.is_(None), same_address)
                if google_subject
                else same_address
            )
        if not same_account:
            return False
        async with self.Session() as session:
            client_ids = await session.scalars(
                select(GoogleOAuthCredentialModel.client_id).where(
                    GoogleOAuthCredentialModel.id != credential_id,
                    GoogleOAuthCredentialModel.state == STATE_ACTIVE,
                    or_(*same_account),
                )
            )
            project = _google_project_number(client_id)
            # A client id that names no project may belong to any.
            return any(project is None or _google_project_number(other) in {None, project} for other in client_ids)

    @db_operation("rename_active")
    async def rename_active(
        self,
        organization_id: str,
        credential_id: str,
        credential_name: str,
        now: datetime.datetime,
        *,
        access: GoogleCredentialAccess | None = None,
    ) -> GoogleOAuthCredentialBase | None:
        async with self.Session() as session:
            stmt = (
                update(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.id == credential_id,
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    GoogleOAuthCredentialModel.state.in_([STATE_ACTIVE, STATE_ERROR]),
                    self._access_filter(organization_id, access, "manage"),
                )
                .values(credential_name=credential_name, modified_at=now)
                .returning(GoogleOAuthCredentialModel)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                # No-match path: skip commit (nothing to persist) and let the
                # session context manager close cleanly. Postgres has no row
                # lock to release because the WHERE filtered out every row.
                return None
            result = GoogleOAuthCredentialBase.model_validate(row, from_attributes=True)
            await session.commit()
            return result

    @db_operation("update_active_refresh_token")
    async def update_active_refresh_token(
        self,
        *,
        organization_id: str,
        credential_id: str,
        encrypted_refresh_token: str,
        encrypted_method: EncryptMethod,
        now: datetime.datetime,
        expected_encrypted_refresh_token: str,
        access: GoogleCredentialAccess | None = None,
    ) -> bool:
        async with self.Session() as session:
            stmt = (
                update(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.id == credential_id,
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    GoogleOAuthCredentialModel.state == STATE_ACTIVE,
                    GoogleOAuthCredentialModel.encrypted_refresh_token == expected_encrypted_refresh_token,
                    self._access_filter(organization_id, access, "use"),
                )
                .values(
                    encrypted_refresh_token=encrypted_refresh_token,
                    encrypted_method=encrypted_method.value,
                    modified_at=now,
                )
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
        expected_version: datetime.datetime | None = None,
        access: GoogleCredentialAccess | None = None,
    ) -> bool:
        async with self.Session() as session:
            filters = [
                GoogleOAuthCredentialModel.id == credential_id,
                GoogleOAuthCredentialModel.organization_id == organization_id,
                GoogleOAuthCredentialModel.state == STATE_ACTIVE,
                self._access_filter(organization_id, access, "use"),
            ]
            if only_if_null:
                filters.append(GoogleOAuthCredentialModel.email_address.is_(None))
            if expected_version is not None:
                filters.append(GoogleOAuthCredentialModel.modified_at == expected_version)
            # modified_at is the refresh-token optimistic-lock version and email enrichment must not advance it.
            stmt = (
                update(GoogleOAuthCredentialModel)
                .where(*filters)
                .values(
                    email_address=email_address,
                    modified_at=GoogleOAuthCredentialModel.modified_at,
                )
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
        access: GoogleCredentialAccess | None = None,
    ) -> str | None:
        async with self.Session() as session:
            stmt = (
                update(GoogleOAuthCredentialModel)
                .where(
                    GoogleOAuthCredentialModel.id == credential_id,
                    GoogleOAuthCredentialModel.organization_id == organization_id,
                    GoogleOAuthCredentialModel.state != STATE_REVOKED,
                    self._access_filter(organization_id, access, "manage"),
                )
                .values(
                    state=STATE_REVOKED,
                    encrypted_refresh_token=None,
                    encrypted_method=None,
                    email_address=None,
                    google_subject=None,
                    consent_nonce=None,
                    consent_redirect_uri=None,
                    consent_expires_at=None,
                    consent_code_verifier=None,
                    consent_app_origin=None,
                    modified_at=now,
                )
                .returning(GoogleOAuthCredentialModel.id)
            )
            revoked_id = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
            return revoked_id

    @db_operation("get_gmail_send_dispatch")
    async def get_gmail_send_dispatch(self, workflow_run_id: str, execution_key: str) -> GmailSendDispatch | None:
        async with self.Session() as session:
            row = (
                await session.execute(
                    select(GmailSendDispatchModel).where(
                        GmailSendDispatchModel.workflow_run_id == workflow_run_id,
                        GmailSendDispatchModel.execution_key == execution_key,
                    )
                )
            ).scalar_one_or_none()
            return _to_gmail_send_dispatch(row) if row is not None else None

    @db_operation("get_gmail_send_run_id")
    async def get_gmail_send_run_id(
        self,
        *,
        organization_id: str,
        provider_message_id: str,
        email_address: str,
    ) -> str | None:
        """The run whose accepted Gmail send produced this message from this mailbox, through any connection in the
        organization. Takes no caller access on purpose: the match is organization-wide, not one person's."""
        async with self.Session() as session:
            return (
                await session.execute(
                    select(GmailSendDispatchModel.workflow_run_id)
                    .join(
                        GoogleOAuthCredentialModel,
                        and_(
                            GoogleOAuthCredentialModel.id == GmailSendDispatchModel.credential_id,
                            GoogleOAuthCredentialModel.organization_id == GmailSendDispatchModel.organization_id,
                        ),
                    )
                    .where(
                        GmailSendDispatchModel.organization_id == organization_id,
                        GmailSendDispatchModel.provider_message_id == provider_message_id,
                        GmailSendDispatchModel.status == DISPATCH_ACCEPTED,
                        func.lower(GoogleOAuthCredentialModel.email_address) == func.lower(email_address),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()

    @db_operation("claim_gmail_send_dispatch")
    async def claim_gmail_send_dispatch(
        self,
        *,
        organization_id: str,
        workflow_run_id: str,
        execution_key: str,
        block_label: str,
        credential_id: str,
    ) -> GmailSendDispatch | None:
        """Take the one send claim for this execution; None means another execution already holds it."""
        async with self.Session() as session:
            model = GmailSendDispatchModel(
                organization_id=organization_id,
                workflow_run_id=workflow_run_id,
                execution_key=execution_key,
                block_label=block_label,
                credential_id=credential_id,
                status=DISPATCH_DISPATCHING,
            )
            session.add(model)
            try:
                await session.flush()
                claimed = _to_gmail_send_dispatch(model)
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return None
            return claimed

    @db_operation("reclaim_failed_gmail_send_dispatch")
    async def reclaim_failed_gmail_send_dispatch(
        self, *, gmail_send_dispatch_id: str, observed_modified_at: datetime.datetime, credential_id: str
    ) -> bool:
        """Take back a rejected send for one more attempt; False when the row changed since it was read."""
        async with self.Session() as session:
            result = await session.execute(
                update(GmailSendDispatchModel)
                .where(
                    GmailSendDispatchModel.gmail_send_dispatch_id == gmail_send_dispatch_id,
                    GmailSendDispatchModel.status == DISPATCH_FAILED,
                    GmailSendDispatchModel.modified_at == observed_modified_at,
                )
                .values(
                    status=DISPATCH_DISPATCHING,
                    credential_id=credential_id,
                    provider_message_id=None,
                    error_code=None,
                    provider_status=None,
                    provider_reason=None,
                    modified_at=naive_utc_now(),
                )
            )
            await session.commit()
            return result.rowcount > 0

    @db_operation("finalize_gmail_send_dispatch")
    async def finalize_gmail_send_dispatch(
        self,
        *,
        gmail_send_dispatch_id: str,
        status: str,
        provider_message_id: str | None = None,
        error_code: GmailSendErrorCode | None = None,
        provider_status: int | None = None,
        provider_reason: str | None = None,
    ) -> bool:
        async with self.Session() as session:
            result = await session.execute(
                update(GmailSendDispatchModel)
                .where(
                    GmailSendDispatchModel.gmail_send_dispatch_id == gmail_send_dispatch_id,
                    GmailSendDispatchModel.status == DISPATCH_DISPATCHING,
                )
                .values(
                    status=status,
                    provider_message_id=provider_message_id,
                    error_code=error_code.value if error_code else None,
                    provider_status=provider_status,
                    provider_reason=provider_reason,
                )
            )
            await session.commit()
            return result.rowcount > 0
