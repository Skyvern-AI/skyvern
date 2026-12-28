from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from skyvern.exceptions import CredentialFolderNotFound
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.exceptions import CredentialSitesChangedError, NotFoundError
from skyvern.forge.sdk.db.models import (
    BrowserProfileModel,
    CredentialFolderModel,
    CredentialModel,
    OrganizationBitwardenCollectionModel,
    TOTPCodeModel,
)
from skyvern.forge.sdk.db.repositories.proxy_pin_update import apply_proxy_pin_to_model, normalize_proxy_pin_for_create
from skyvern.forge.sdk.db.utils import deserialize_proxy_location, serialize_proxy_location
from skyvern.forge.sdk.schemas.credentials import (
    Credential,
    CredentialType,
    CredentialVaultType,
    TotpType,
)
from skyvern.forge.sdk.schemas.organization_bitwarden_collections import OrganizationBitwardenCollection
from skyvern.forge.sdk.workflow.models.credential_release import normalize_extra_site_urls, saved_site_urls
from skyvern.schemas.proxy_pinning import generate_proxy_session_id, should_generate_proxy_session_id
from skyvern.schemas.runs import ProxyLocation, ProxyLocationInput
from skyvern.utils.email_validation import (
    EMAIL_IDENTIFIER_TRIM_CHARS,
    SAFE_EMAIL_ADDRESS_PATTERN,
    normalize_identifier_if_email,
)
from skyvern.utils.phone_validation import (
    looks_like_phone_identifier,
    normalize_identifier,
    phone_identifier_candidates,
)
from skyvern.utils.strings import canonical_uuid_or_original, is_uuid

if TYPE_CHECKING:
    from skyvern.forge.sdk.db.repositories.browser_sessions import BrowserSessionsRepository

_UNSET = object()


def _phone_identifier_aliases(identifier: str) -> set[str]:
    aliases = set(phone_identifier_candidates(identifier))
    normalized = normalize_identifier(identifier)
    if normalized.startswith("+1") and len(normalized) == 12:
        aliases.add(normalized[2:])
    digits = "".join(character for character in identifier if character.isdigit())
    if len(digits) == 10:
        aliases.add(f"+1{digits}")
    return aliases


def _totp_identifiers_match(left: str, right: str) -> bool:
    if normalize_identifier(left) == normalize_identifier(right):
        return True
    return (
        looks_like_phone_identifier(left)
        and looks_like_phone_identifier(right)
        and bool(_phone_identifier_aliases(left) & _phone_identifier_aliases(right))
    )


async def _sync_auto_created_profile_pin(
    session: AsyncSession, credential: CredentialModel, previous_proxy_session_id: str | None
) -> None:
    """Runs read the fixed IP from the linked profile first, so an auto-created profile's copy must follow the login."""
    if not credential.browser_profile_id or credential.proxy_session_id == previous_proxy_session_id:
        return
    await session.execute(
        update(BrowserProfileModel)
        .where(
            BrowserProfileModel.browser_profile_id == credential.browser_profile_id,
            BrowserProfileModel.organization_id == credential.organization_id,
            BrowserProfileModel.deleted_at.is_(None),
            BrowserProfileModel.proxy_session_id == previous_proxy_session_id,
            # Only auto-created profiles carry the login's id in their name; hand-linked ones keep their own IP.
            BrowserProfileModel.name.endswith(f"({credential.credential_id})", autoescape=True),
        )
        .values(proxy_location=credential.proxy_location, proxy_session_id=credential.proxy_session_id)
    )


def _drop_extra_sites_on_tested_site(credential: CredentialModel) -> None:
    if credential.extra_site_urls:
        credential.extra_site_urls = (
            normalize_extra_site_urls(credential.tested_url, credential.extra_site_urls) or None
        )


class CredentialRepository(BaseRepository):
    """Database operations for credential and Bitwarden collection management."""

    @db_operation("get_credential_ids_by_vault_item_ids")
    async def get_credential_ids_by_vault_item_ids(
        self,
        organization_id: str,
        vault_item_ids: set[tuple[str, str | None, str]],
    ) -> dict[tuple[str, str | None, str], set[str]]:
        if not vault_item_ids:
            return {}
        bitwarden_types = {CredentialVaultType.BITWARDEN.value, CredentialVaultType.BITWARDEN_CONNECTED.value}

        def normalize_item_id(vault_type: str, item_id: str) -> str:
            if vault_type in bitwarden_types:
                return canonical_uuid_or_original(item_id)
            return item_id.lower() if vault_type == CredentialVaultType.AZURE_VAULT.value else item_id

        requested: dict[tuple[str, str | None, str], set[tuple[str, str | None, str]]] = {}
        item_filters = []
        for vault_type, vault_id, item_id in vault_item_ids:
            canonical_id = normalize_item_id(vault_type, item_id)
            requested.setdefault((vault_type, vault_id, canonical_id), set()).add((vault_type, vault_id, item_id))
            vault_type_filters = [CredentialModel.vault_type == vault_type]
            if vault_type == CredentialVaultType.BITWARDEN.value:
                vault_type_filters.append(CredentialModel.vault_type.is_(None))
            if vault_type in bitwarden_types and is_uuid(item_id):
                # UUID equivalence, not spelling, determines the saved Bitwarden item.
                stored = func.lower(CredentialModel.item_id)
                for marker in ("-", "{", "}", "urn:uuid:"):
                    stored = func.replace(stored, marker, "")
                item_filter = stored == canonical_id.replace("-", "")
            elif vault_type == CredentialVaultType.AZURE_VAULT.value:
                item_filter = func.lower(CredentialModel.item_id) == canonical_id
            else:
                item_filter = CredentialModel.item_id == item_id
            item_filters.append(
                and_(
                    or_(*vault_type_filters),
                    CredentialModel.vault_id == vault_id
                    if vault_id is not None
                    else CredentialModel.vault_id.is_(None),
                    item_filter,
                )
            )
        async with self.Session() as session:
            rows = (
                await session.execute(
                    select(
                        CredentialModel.vault_type,
                        CredentialModel.vault_id,
                        CredentialModel.item_id,
                        CredentialModel.credential_id,
                    ).where(
                        CredentialModel.organization_id == organization_id,
                        CredentialModel.deleted_at.is_(None),
                        or_(*item_filters),
                    )
                )
            ).all()
        result: dict[tuple[str, str | None, str], set[str]] = {}
        for vault_type, vault_id, item_id, credential_id in rows:
            if item_id and credential_id:
                normalized_vault_type = vault_type or CredentialVaultType.BITWARDEN.value
                canonical_id = normalize_item_id(normalized_vault_type, item_id)
                for requested_item in requested.get((normalized_vault_type, vault_id, canonical_id), ()):
                    result.setdefault(requested_item, set()).add(credential_id)
        return result

    @db_operation("create_credential", expected_errors=(CredentialFolderNotFound,))
    async def create_credential(
        self,
        organization_id: str,
        name: str,
        vault_type: CredentialVaultType,
        item_id: str,
        credential_type: CredentialType,
        username: str | None,
        totp_type: str,
        card_last4: str | None,
        card_brand: str | None,
        totp_identifier: str | None = None,
        has_totp_seed: bool = False,
        secret_label: str | None = None,
        tested_url: str | None = None,
        proxy_location: ProxyLocationInput = None,
        proxy_session_id: str | None = None,
        created_by: str | None = None,
        vault_id: str | None = None,
        is_passkey_setup_pending: bool | None = None,
        folder_id: str | None = None,
        authorize_create: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> Credential:
        proxy_location, proxy_session_id = normalize_proxy_pin_for_create(
            proxy_location=proxy_location,
            proxy_session_id=proxy_session_id,
        )
        serialized_proxy_location = serialize_proxy_location(proxy_location)
        async with self.Session() as session:
            if folder_id is not None:
                folder = await session.scalar(
                    select(CredentialFolderModel)
                    .where(
                        CredentialFolderModel.folder_id == folder_id,
                        CredentialFolderModel.organization_id == organization_id,
                    )
                    .with_for_update()
                )
                if folder is None or folder.deleted_at is not None:
                    raise CredentialFolderNotFound(folder_id)
                if authorize_create is not None:
                    await authorize_create(session)
            credential = CredentialModel(
                organization_id=organization_id,
                name=name,
                vault_type=vault_type,
                vault_id=vault_id,
                item_id=item_id,
                credential_type=credential_type,
                username=username,
                totp_type=totp_type,
                has_totp_seed=has_totp_seed,
                totp_identifier=totp_identifier,
                card_last4=card_last4,
                card_brand=card_brand,
                secret_label=secret_label,
                tested_url=tested_url,
                proxy_location=serialized_proxy_location,
                proxy_session_id=proxy_session_id,
                created_by=created_by,
                is_passkey_setup_pending=is_passkey_setup_pending,
                folder_id=folder_id,
            )
            session.add(credential)
            await session.flush()
            if should_generate_proxy_session_id(proxy_location) and credential.proxy_session_id is None:
                credential.proxy_session_id = generate_proxy_session_id(credential.credential_id)
            await session.commit()
            await session.refresh(credential)
            return Credential.model_validate(credential)

    @db_operation("get_onepassword_credentials")
    async def get_onepassword_credentials(
        self,
        organization_id: str,
        *,
        folder_id: str | None = None,
        folder_id_is_null: bool = False,
        item_keys: Sequence[tuple[str, str]] | None = None,
        limit: int | None = None,
        vault_type: CredentialVaultType = CredentialVaultType.ONEPASSWORD,
    ) -> list[Credential]:
        if item_keys is not None and not item_keys:
            return []
        async with self.Session() as session:
            query = (
                select(CredentialModel)
                .where(
                    CredentialModel.organization_id == organization_id,
                    CredentialModel.vault_type == vault_type.value,
                    CredentialModel.vault_id.is_not(None),
                    CredentialModel.item_id.is_not(None),
                    CredentialModel.deleted_at.is_(None),
                )
                .order_by(CredentialModel.created_at)
            )
            if folder_id_is_null:
                query = query.where(CredentialModel.folder_id.is_(None))
            elif folder_id is not None:
                query = query.where(CredentialModel.folder_id == folder_id)
            if item_keys is not None:
                query = query.where(
                    or_(
                        *(
                            and_(CredentialModel.vault_id == vault_id, CredentialModel.item_id == item_id)
                            for vault_id, item_id in item_keys
                        )
                    )
                )
            if limit is not None:
                query = query.limit(limit)
            credentials = (await session.scalars(query)).all()
            return [Credential.model_validate(credential) for credential in credentials]

    @db_operation("upsert_onepassword_credential_metadata")
    async def upsert_onepassword_credential_metadata(
        self,
        organization_id: str,
        vault_id: str,
        item_id: str,
        name: str,
        credential_type: CredentialType,
        tested_url: str | None,
        folder_id: str | None,
        created_by: str | None,
        set_folder_on_update: bool = True,
        authorize_update: Callable[[AsyncSession, str], Awaitable[None]] | None = None,
        commit: bool = True,
        vault_type: CredentialVaultType = CredentialVaultType.ONEPASSWORD,
    ) -> tuple[Credential, bool]:
        async with self.Session() as session:
            insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
            result = await session.execute(
                insert(CredentialModel)
                .values(
                    organization_id=organization_id,
                    vault_type=vault_type.value,
                    vault_id=vault_id,
                    item_id=item_id,
                    name=name,
                    credential_type=credential_type.value,
                    username=None,
                    totp_type="none",
                    has_totp_seed=False,
                    tested_url=tested_url,
                    folder_id=folder_id,
                    created_by=created_by,
                    upstream_missing_at=None,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        CredentialModel.organization_id,
                        CredentialModel.vault_id,
                        CredentialModel.item_id,
                    ],
                    index_where=and_(CredentialModel.vault_id.is_not(None), CredentialModel.deleted_at.is_(None)),
                )
            )
            created = result.rowcount == 1
            credential = await session.scalar(
                select(CredentialModel)
                .where(
                    CredentialModel.organization_id == organization_id,
                    CredentialModel.vault_type == vault_type.value,
                    CredentialModel.vault_id == vault_id,
                    CredentialModel.item_id == item_id,
                    CredentialModel.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if credential is None:
                raise RuntimeError("1Password credential upsert did not return a credential row")
            if authorize_update is not None:
                await authorize_update(session, credential.credential_id)
            if not created:
                credential.name = name
                credential.credential_type = credential_type.value
                if set_folder_on_update:
                    credential.folder_id = folder_id
                credential.upstream_missing_at = None
            if commit:
                await session.commit()
                await session.refresh(credential)
            else:
                await session.flush()
            return Credential.model_validate(credential), created

    @db_operation("update_onepassword_credential_metadata")
    async def update_onepassword_credential_metadata(
        self,
        credential_id: str,
        organization_id: str,
        authorized_folder_id: str | None,
        name: str,
        credential_type: CredentialType,
    ) -> bool:
        async with self.Session() as session:
            result = await session.execute(
                update(CredentialModel)
                .where(
                    CredentialModel.credential_id == credential_id,
                    CredentialModel.organization_id == organization_id,
                    CredentialModel.vault_type == CredentialVaultType.ONEPASSWORD.value,
                    CredentialModel.folder_id.is_not_distinct_from(authorized_folder_id),
                    CredentialModel.deleted_at.is_(None),
                )
                .values(
                    name=name,
                    credential_type=credential_type.value,
                    upstream_missing_at=None,
                    modified_at=naive_utc_now(),
                )
                .returning(CredentialModel.credential_id)
            )
            updated = result.scalar_one_or_none() is not None
            await session.commit()
            return updated

    @db_operation("set_onepassword_credentials_stale")
    async def set_onepassword_credentials_stale(
        self,
        organization_id: str,
        credential_folders: Sequence[tuple[str, str | None]],
        *,
        stale: bool,
    ) -> set[str]:
        if not credential_folders:
            return set()
        async with self.Session() as session:
            result = await session.execute(
                update(CredentialModel)
                .where(
                    CredentialModel.organization_id == organization_id,
                    CredentialModel.vault_type == CredentialVaultType.ONEPASSWORD.value,
                    CredentialModel.deleted_at.is_(None),
                    or_(
                        *(
                            and_(
                                CredentialModel.credential_id == credential_id,
                                CredentialModel.folder_id.is_not_distinct_from(folder_id),
                            )
                            for credential_id, folder_id in credential_folders
                        )
                    ),
                )
                .values(
                    upstream_missing_at=naive_utc_now() if stale else None,
                    modified_at=naive_utc_now(),
                )
                .returning(CredentialModel.credential_id)
            )
            updated_ids = set(result.scalars())
            await session.commit()
            return updated_ids

    @db_operation("get_credentials_by_browser_profile_id")
    async def get_credentials_by_browser_profile_id(
        self, browser_profile_id: str, organization_id: str
    ) -> list[Credential]:
        async with self.Session() as session:
            credentials = (
                await session.scalars(
                    select(CredentialModel)
                    .filter_by(browser_profile_id=browser_profile_id)
                    .filter_by(organization_id=organization_id)
                    .filter(CredentialModel.deleted_at.is_(None))
                )
            ).all()
            return [Credential.model_validate(c) for c in credentials]

    @db_operation("get_credential_ids_by_browser_profile_ids")
    async def get_credential_ids_by_browser_profile_ids(
        self, browser_profile_ids: set[str] | None, organization_id: str
    ) -> dict[str, set[str]]:
        links_by_profile = await self.get_browser_profile_credential_links(browser_profile_ids, organization_id)
        return {
            profile_id: {credential_id for credential_id, _ in links} for profile_id, links in links_by_profile.items()
        }

    @db_operation("get_browser_profile_credential_links")
    async def get_browser_profile_credential_links(
        self, browser_profile_ids: set[str] | None, organization_id: str
    ) -> dict[str, list[tuple[str, str | None]]]:
        if browser_profile_ids == set():
            return {}
        async with self.Session() as session:
            query = select(
                CredentialModel.browser_profile_id,
                CredentialModel.credential_id,
                CredentialModel.folder_id,
            ).where(
                CredentialModel.browser_profile_id.is_not(None),
                CredentialModel.organization_id == organization_id,
            )
            if browser_profile_ids is not None:
                query = query.where(CredentialModel.browser_profile_id.in_(browser_profile_ids))
            rows = (await session.execute(query)).all()
        links_by_profile: dict[str, list[tuple[str, str | None]]] = {}
        for browser_profile_id, credential_id, folder_id in rows:
            if browser_profile_id is not None:
                links_by_profile.setdefault(browser_profile_id, []).append((credential_id, folder_id))
        return links_by_profile

    @db_operation("get_credential_ids_by_totp_identifiers")
    async def get_credential_ids_by_totp_identifiers(
        self, totp_identifiers: set[str], organization_id: str
    ) -> dict[str, set[str]]:
        if not totp_identifiers:
            return {}
        normalized_identifiers = {normalize_identifier(value) for value in totp_identifiers}
        phone_identifiers = {
            normalize_identifier(value) for value in totp_identifiers if looks_like_phone_identifier(value)
        }
        phone_identifiers_by_candidate: dict[str, set[str]] = {}
        for identifier in phone_identifiers:
            candidates = phone_identifier_candidates(identifier)
            # Keep the national alias authorization-only; OTP retrieval must not match ambiguous bare rows.
            if identifier.startswith("+1") and len(identifier) == 12:
                candidates.append(identifier[2:])
            for candidate in candidates:
                phone_identifiers_by_candidate.setdefault(candidate, set()).add(identifier)
        email_identifiers = {
            identifier
            for value in totp_identifiers
            if SAFE_EMAIL_ADDRESS_PATTERN.fullmatch(identifier := normalize_identifier_if_email(value))
        }
        async with self.Session() as session:
            identifier_filters = [CredentialModel.totp_identifier.in_(totp_identifiers)]
            if email_identifiers:
                trim = func.btrim if session.bind.dialect.name == "postgresql" else func.trim
                identifier_filters.append(
                    func.lower(trim(CredentialModel.totp_identifier, EMAIL_IDENTIFIER_TRIM_CHARS)).in_(
                        email_identifiers
                    )
                )
            rows = (
                await session.execute(
                    select(CredentialModel.totp_identifier, CredentialModel.credential_id).where(
                        or_(*identifier_filters),
                        CredentialModel.organization_id == organization_id,
                    )
                )
            ).all()
            if phone_identifiers:
                # Legacy credentials may use punctuation that the OTP ingestion normalizer removes.
                rows.extend(
                    (
                        await session.execute(
                            select(CredentialModel.totp_identifier, CredentialModel.credential_id).where(
                                CredentialModel.organization_id == organization_id,
                                CredentialModel.totp_identifier.is_not(None),
                            )
                        )
                    ).all()
                )
        credential_ids_by_identifier: dict[str, set[str]] = {}
        for totp_identifier, credential_id in rows:
            if totp_identifier is None:
                continue
            normalized = normalize_identifier(totp_identifier)
            matches = {normalized} if normalized in normalized_identifiers else set()
            if looks_like_phone_identifier(totp_identifier):
                for candidate in phone_identifier_candidates(totp_identifier):
                    matches.update(phone_identifiers_by_candidate.get(candidate, set()))
            for identifier in matches:
                credential_ids_by_identifier.setdefault(identifier, set()).add(credential_id)
        return credential_ids_by_identifier

    @db_operation("link_browser_profile_if_unset")
    async def link_browser_profile_if_unset(
        self, credential_id: str, organization_id: str, browser_profile_id: str
    ) -> str | None:
        """Atomically link a browser profile only if the credential has none yet. Returns the WINNING
        profile id — the one just set if we won the race, or the existing one if a concurrent first
        login already linked a different profile. None means the credential is gone. Lets the auto-create
        path drop its orphan and adopt the winner instead of clobbering it (last-writer-wins)."""
        async with self.Session() as session:
            result = await session.execute(
                update(CredentialModel)
                .where(CredentialModel.credential_id == credential_id)
                .where(CredentialModel.organization_id == organization_id)
                .where(CredentialModel.deleted_at.is_(None))
                .where(CredentialModel.browser_profile_id.is_(None))
                .values(browser_profile_id=browser_profile_id)
            )
            await session.commit()
            if result.rowcount == 1:
                return browser_profile_id
            credential = (
                await session.scalars(
                    select(CredentialModel)
                    .filter_by(credential_id=credential_id)
                    .filter_by(organization_id=organization_id)
                    .filter(CredentialModel.deleted_at.is_(None))
                )
            ).first()
            return credential.browser_profile_id if credential else None

    @db_operation("claim_temporary_test_login_credential_for_deletion")
    async def claim_temporary_test_login_credential_for_deletion(
        self, credential_id: str, organization_id: str
    ) -> Credential | None:
        """Soft-delete an eligible credential and return its vault metadata to the cleanup owner."""
        prefix = "_test_login_"
        async with self.Session() as session:
            query = (
                update(CredentialModel)
                .where(
                    CredentialModel.credential_id == credential_id,
                    CredentialModel.organization_id == organization_id,
                    CredentialModel.deleted_at.is_(None),
                    CredentialModel.is_test_login_temporary.is_(True),
                    CredentialModel.browser_profile_id.is_(None),
                    func.substr(CredentialModel.name, 1, len(prefix)) == prefix,
                )
                .values(deleted_at=naive_utc_now())
                .returning(CredentialModel)
            )
            row = (await session.scalars(query)).one_or_none()
            credential = Credential.model_validate(row) if row is not None else None
            await session.commit()
            return credential

    @db_operation("publish_credential_browser_profile")
    async def publish_credential_browser_profile(
        self,
        browser_sessions: BrowserSessionsRepository,
        *,
        credential_id: str,
        organization_id: str,
        expected_browser_profile_id: str | None,
        expected_credential_modified_at: datetime,
        profile_id: str,
        source_browser_type: str | None,
        test_url: str,
        on_confirmed_precommit_failure: Callable[[], None],
    ) -> bool:
        async with self.Session() as session:
            try:
                credential = await session.scalar(
                    update(CredentialModel)
                    .where(
                        CredentialModel.credential_id == credential_id,
                        CredentialModel.organization_id == organization_id,
                        CredentialModel.deleted_at.is_(None),
                        CredentialModel.browser_profile_id == expected_browser_profile_id,
                        CredentialModel.modified_at == to_naive_utc(expected_credential_modified_at),
                    )
                    .values(browser_profile_id=profile_id, tested_url=test_url)
                    .returning(CredentialModel)
                )
                if credential is None:
                    return False
                _drop_extra_sites_on_tested_site(credential)
                await browser_sessions.create_browser_profile(
                    organization_id=organization_id,
                    name=f"Profile - {credential.name} ({credential_id})",
                    description=f"Browser profile from credential test for {credential.name}",
                    source_browser_type=source_browser_type,
                    proxy_location=deserialize_proxy_location(credential.proxy_location),
                    proxy_session_id=credential.proxy_session_id,
                    browser_profile_id=profile_id,
                    session=session,
                )
            except BaseException:
                # Signal reclamation after rollback and preserve the publication error on cleanup failure.
                with suppress(Exception, CancelledError):
                    await session.rollback()
                    on_confirmed_precommit_failure()
                raise
            # Once commit starts, an error or cancellation can leave a durable profile.
            await session.commit()
            return True

    @db_operation("get_credential")
    async def get_credential(self, credential_id: str, organization_id: str) -> Credential | None:
        async with self.Session() as session:
            credential = (
                await session.scalars(
                    select(CredentialModel)
                    .filter_by(credential_id=credential_id)
                    .filter_by(organization_id=organization_id)
                    .filter(CredentialModel.deleted_at.is_(None))
                )
            ).first()
            if credential:
                return Credential.model_validate(credential)
            return None

    @db_operation("get_credentials_by_ids")
    async def get_credentials_by_ids(
        self,
        credential_ids: list[str],
        organization_id: str,
        allowed_folder_ids: set[str] | None = None,
        include_deleted: bool = False,
    ) -> list[Credential]:
        if not credential_ids:
            return []
        async with self.Session() as session:
            query = (
                select(CredentialModel)
                .filter(CredentialModel.credential_id.in_(credential_ids))
                .filter_by(organization_id=organization_id)
            )
            if not include_deleted:
                query = query.filter(CredentialModel.deleted_at.is_(None))
            if allowed_folder_ids is not None:
                query = query.filter(
                    or_(CredentialModel.folder_id.is_(None), CredentialModel.folder_id.in_(allowed_folder_ids))
                )
            credentials = (await session.scalars(query)).all()
            return [Credential.model_validate(credential) for credential in credentials]

    @db_operation("count_credentials")
    async def count_credentials(self, organization_id: str, allowed_folder_ids: set[str] | None = None) -> int:
        async with self.Session() as session:
            query = (
                select(func.count())
                .select_from(CredentialModel)
                .filter_by(organization_id=organization_id)
                .filter(CredentialModel.deleted_at.is_(None))
            )
            if allowed_folder_ids is not None:
                query = query.filter(
                    or_(CredentialModel.folder_id.is_(None), CredentialModel.folder_id.in_(allowed_folder_ids))
                )
            return int(await session.scalar(query) or 0)

    @db_operation("get_credentials")
    async def get_credentials(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        vault_type: str | None = None,
        credential_type: str | None = None,
        search: str | None = None,
        folder_id: str | None = None,
        allowed_folder_ids: set[str] | None = None,
    ) -> list[Credential]:
        async with self.Session() as session:
            query = (
                select(CredentialModel)
                .filter_by(organization_id=organization_id)
                .filter(CredentialModel.deleted_at.is_(None))
            )
            if vault_type is not None:
                query = query.filter(CredentialModel.vault_type == vault_type)
            if credential_type is not None:
                query = query.filter(CredentialModel.credential_type == credential_type)
            if folder_id is not None:
                query = query.filter(CredentialModel.folder_id == folder_id)
            if allowed_folder_ids is not None:
                query = query.filter(
                    or_(CredentialModel.folder_id.is_(None), CredentialModel.folder_id.in_(allowed_folder_ids))
                )
            if search:
                # Escape LIKE wildcards so a literal % or _ in the query narrows rather than broadens.
                escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                search_pattern = f"%{escaped}%"
                query = query.filter(
                    or_(
                        CredentialModel.credential_id == search.strip(),
                        CredentialModel.name.ilike(search_pattern, escape="\\"),
                        CredentialModel.username.ilike(search_pattern, escape="\\"),
                        CredentialModel.secret_label.ilike(search_pattern, escape="\\"),
                        CredentialModel.card_brand.ilike(search_pattern, escape="\\"),
                        CredentialModel.card_last4.ilike(search_pattern, escape="\\"),
                    )
                )
            credentials = (
                await session.scalars(
                    query.order_by(CredentialModel.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
                )
            ).all()
            return [Credential.model_validate(credential) for credential in credentials]

    @db_operation("update_credential", expected_errors=(CredentialSitesChangedError,))
    async def update_credential(
        self,
        credential_id: str,
        organization_id: str,
        name: str | None = None,
        browser_profile_id: str | None | object = _UNSET,
        pin_saved_session_ip: bool | None = None,
        tested_url: str | None = None,
        extra_site_urls: list[str] | None = None,
        expected_site_urls: list[str] | None = None,
        user_context: str | None = None,
        save_browser_session_intent: bool | None = None,
        auto_profile_disabled: bool | None = None,
        run_sequentially: bool | None = None,
        proxy_location: ProxyLocationInput | object = _UNSET,
        proxy_session_id: str | None | object = _UNSET,
        rotate_proxy_session_id: bool = False,
        is_test_login_temporary: bool | None = None,
        is_passkey_setup_pending: bool | None = None,
    ) -> Credential:
        """``expected_site_urls`` makes the write conditional on the row's saved sites, read under a row lock."""
        async with self.Session() as session:
            query = (
                select(CredentialModel)
                .filter_by(credential_id=credential_id)
                .filter_by(organization_id=organization_id)
                .filter(CredentialModel.deleted_at.is_(None))
                .with_for_update()
            )
            credential = (await session.scalars(query)).first()
            if not credential:
                raise NotFoundError(f"Credential {credential_id} not found")
            if expected_site_urls is not None and expected_site_urls != saved_site_urls(
                credential.tested_url, credential.extra_site_urls or []
            ):
                raise CredentialSitesChangedError(credential_id)
            if name is not None:
                credential.name = name
            # Sentinel-gated so an explicit None unlinks (user picks Auto after attaching a profile),
            # while an omitted value (_UNSET) leaves the link untouched.
            if browser_profile_id is not _UNSET:
                credential.browser_profile_id = cast("str | None", browser_profile_id)
            if pin_saved_session_ip is not None:
                credential.pin_saved_session_ip = pin_saved_session_ip
            if tested_url is not None:
                credential.tested_url = tested_url
            if extra_site_urls is not None:
                credential.extra_site_urls = extra_site_urls or None
            if tested_url:
                _drop_extra_sites_on_tested_site(credential)
            if user_context is not None:
                credential.user_context = user_context
            if save_browser_session_intent is not None:
                credential.save_browser_session_intent = save_browser_session_intent
            if auto_profile_disabled is not None:
                credential.auto_profile_disabled = auto_profile_disabled
            if run_sequentially is not None:
                credential.run_sequentially = run_sequentially
            if is_test_login_temporary is not None:
                credential.is_test_login_temporary = is_test_login_temporary
            if is_passkey_setup_pending is not None:
                credential.is_passkey_setup_pending = is_passkey_setup_pending
            previous_proxy_session_id = credential.proxy_session_id
            apply_proxy_pin_to_model(
                credential,
                entity_id=credential_id,
                proxy_location=proxy_location,
                proxy_session_id=proxy_session_id,
                unset=_UNSET,
                rotate_proxy_session_id=rotate_proxy_session_id,
            )
            # The IP pin holds a stable IP via a sticky proxy session. When the pin is turned on but no
            # proxy session is provisioned (pin set without a residential-ISP proxy), mint one now so
            # pin=true is not a silent no-op when a run is later seeded from this credential's profile.
            if pin_saved_session_ip and not credential.proxy_session_id:
                credential.proxy_location = serialize_proxy_location(ProxyLocation.RESIDENTIAL_ISP)
                credential.proxy_session_id = generate_proxy_session_id(credential_id)
            await _sync_auto_created_profile_pin(session, credential, previous_proxy_session_id)
            await session.commit()
            await session.refresh(credential)
            return Credential.model_validate(credential)

    @db_operation("update_credential_vault_data")
    async def update_credential_vault_data(
        self,
        credential_id: str,
        organization_id: str,
        item_id: str,
        name: str,
        credential_type: CredentialType,
        username: str | None = None,
        totp_type: str = "none",
        totp_identifier: str | None = None,
        has_totp_seed: bool | None = None,
        card_last4: str | None = None,
        card_brand: str | None = None,
        secret_label: str | None = None,
        tested_url: str | None = None,
        proxy_location: ProxyLocationInput | object = _UNSET,
        proxy_session_id: str | None | object = _UNSET,
        rotate_proxy_session_id: bool = False,
    ) -> Credential:
        async with self.Session() as session:
            credential = (
                await session.scalars(
                    select(CredentialModel)
                    .filter_by(credential_id=credential_id)
                    .filter_by(organization_id=organization_id)
                    .filter(CredentialModel.deleted_at.is_(None))
                    .with_for_update()
                )
            ).first()
            if not credential:
                raise NotFoundError(f"Credential {credential_id} not found")
            old_totp_identifier = credential.totp_identifier
            if isinstance(old_totp_identifier, str) and (
                totp_identifier is None or not _totp_identifiers_match(old_totp_identifier, totp_identifier)
            ):
                other_identifiers = (
                    await session.scalars(
                        select(CredentialModel.totp_identifier).where(
                            CredentialModel.organization_id == organization_id,
                            CredentialModel.credential_id != credential_id,
                            CredentialModel.totp_identifier.is_not(None),
                        )
                    )
                ).all()
                if not any(_totp_identifiers_match(old_totp_identifier, other) for other in other_identifiers):
                    if SAFE_EMAIL_ADDRESS_PATTERN.fullmatch(old_totp_identifier.strip()):
                        trim = func.btrim if session.bind.dialect.name == "postgresql" else func.trim
                        identifier_filter = func.lower(
                            trim(TOTPCodeModel.totp_identifier, EMAIL_IDENTIFIER_TRIM_CHARS)
                        ) == normalize_identifier(old_totp_identifier)
                    elif looks_like_phone_identifier(old_totp_identifier):
                        identifier_filter = TOTPCodeModel.totp_identifier.in_(
                            {old_totp_identifier, *_phone_identifier_aliases(old_totp_identifier)}
                        )
                    else:
                        identifier_filter = TOTPCodeModel.totp_identifier == old_totp_identifier
                    # Remove cached codes before their workflow context can make them appear unlinked.
                    await session.execute(
                        delete(TOTPCodeModel).where(
                            TOTPCodeModel.organization_id == organization_id,
                            identifier_filter,
                            or_(
                                TOTPCodeModel.task_id.is_not(None),
                                TOTPCodeModel.workflow_id.is_not(None),
                                TOTPCodeModel.workflow_run_id.is_not(None),
                            ),
                        )
                    )
            credential.item_id = item_id
            credential.name = name
            credential.credential_type = credential_type
            credential.username = username
            credential.totp_type = totp_type
            if credential.is_test_login_temporary is True:
                credential.is_test_login_temporary = False
            if credential.is_passkey_setup_pending is True and (
                credential_type != CredentialType.PASSWORD or totp_type != TotpType.PASSKEY
            ):
                credential.is_passkey_setup_pending = False
            credential.totp_identifier = totp_identifier
            if has_totp_seed is not None:
                credential.has_totp_seed = has_totp_seed
            credential.card_last4 = card_last4
            credential.card_brand = card_brand
            credential.secret_label = secret_label
            if tested_url is not None:
                credential.tested_url = tested_url
            if tested_url:
                _drop_extra_sites_on_tested_site(credential)
            previous_proxy_session_id = credential.proxy_session_id
            apply_proxy_pin_to_model(
                credential,
                entity_id=credential_id,
                proxy_location=proxy_location,
                proxy_session_id=proxy_session_id,
                unset=_UNSET,
                rotate_proxy_session_id=rotate_proxy_session_id,
            )
            await _sync_auto_created_profile_pin(session, credential, previous_proxy_session_id)
            await session.commit()
            await session.refresh(credential)
            return Credential.model_validate(credential)

    @db_operation("delete_credential")
    async def delete_credential(self, credential_id: str, organization_id: str) -> None:
        async with self.Session() as session:
            credential = (
                await session.scalars(
                    select(CredentialModel)
                    .filter_by(credential_id=credential_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first()
            if not credential:
                raise NotFoundError(f"Credential {credential_id} not found")
            credential.deleted_at = datetime.now(timezone.utc)
            await session.commit()
            await session.refresh(credential)
            return None

    @db_operation("create_organization_bitwarden_collection")
    async def create_organization_bitwarden_collection(
        self,
        organization_id: str,
        collection_id: str,
    ) -> OrganizationBitwardenCollection:
        async with self.Session() as session:
            organization_bitwarden_collection = OrganizationBitwardenCollectionModel(
                organization_id=organization_id, collection_id=collection_id
            )
            session.add(organization_bitwarden_collection)
            await session.commit()
            await session.refresh(organization_bitwarden_collection)
            return OrganizationBitwardenCollection.model_validate(organization_bitwarden_collection)

    @db_operation("get_organization_bitwarden_collection")
    async def get_organization_bitwarden_collection(
        self,
        organization_id: str,
    ) -> OrganizationBitwardenCollection | None:
        async with self.Session() as session:
            organization_bitwarden_collection = (
                await session.scalars(
                    select(OrganizationBitwardenCollectionModel)
                    .filter_by(organization_id=organization_id)
                    .filter_by(deleted_at=None)
                )
            ).first()
            if organization_bitwarden_collection:
                return OrganizationBitwardenCollection.model_validate(organization_bitwarden_collection)
            return None
