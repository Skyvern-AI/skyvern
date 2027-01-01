from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import cast

import structlog
from sqlalchemy import Select, Update, and_, case, delete, desc, exists, func, or_, select, union, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from skyvern.config import settings
from skyvern.constants import EMBER_RUN_CREATOR
from skyvern.exceptions import (
    BrowserProfileNotFound,
    BrowserSessionAlreadyEndedError,
    BrowserSessionAlreadyOccupiedError,
    WorkflowAttemptDispatchSuperseded,
)
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_alchemy_db import read_retry
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.exceptions import NotFoundError
from skyvern.forge.sdk.db.id import generate_browser_profile_id
from skyvern.forge.sdk.db.models import (
    BrowserProfileModel,
    BrowserRecordingModel,
    CredentialModel,
    DebugSessionModel,
    EmbedTokenRedemptionModel,
    OrganizationEmbedSettingsModel,
    PersistentBrowserSessionModel,
    TaskModel,
    TaskV2Model,
    WorkflowModel,
    WorkflowRunAttemptModel,
    WorkflowRunModel,
)
from skyvern.forge.sdk.db.repositories.proxy_pin_update import apply_proxy_pin_to_model, normalize_proxy_pin_for_create
from skyvern.forge.sdk.db.repositories.workflow_runs import (
    _folder_access_filter,
    _hidden_workflow_ids,
    lock_workflow_run_for_dispatch,
)
from skyvern.forge.sdk.db.utils import (
    browser_settings_receipt_replaceable,
    escape_like_term,
    serialize_proxy_location,
)
from skyvern.forge.sdk.schemas.browser_profiles import (
    BrowserProfile,
    BrowserProfileUsage,
    BrowserProfileUsageCredential,
    BrowserProfileUsageWorkflow,
)
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    EXTERNAL_CDP_BROWSER_VENDOR,
    FINAL_STATUSES,
    SESSION_RETIREMENT_RUNNABLE_TYPE,
    BeforeSessionCommit,
    Extensions,
    PersistentBrowserSession,
    PersistentBrowserSessionStatus,
    PersistentBrowserType,
    is_final_status,
    resolve_terminal_status,
)
from skyvern.forge.sdk.services.stream_embed_token import EmbedPolicy
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.browser_session_kind import EMBER_PRESTART_RUNNABLE_TYPE
from skyvern.schemas.browser_settings import BrowserSettings, BrowserSettingsReceipt, requested_timezone_id
from skyvern.schemas.proxy_pinning import (
    fixed_ip_fits_location,
    generate_proxy_session_id,
    parse_proxy_location_input,
)
from skyvern.schemas.runs import ProxyLocation, ProxyLocationInput

LOG = structlog.get_logger()
_UNSET = object()

# The status column is plain text; bind the final statuses as their string values for SQL predicates.
_FINAL_STATUS_VALUES = tuple(status.value for status in FINAL_STATUSES)

# A vendor-held row has an upstream endpoint but no client-facing address, and stays off customer-facing surfaces.
# Self-hosted routed rows, pre-routing rows and the caller's own registered external browsers all stay visible.
_VISIBLE_TO_CUSTOMER = or_(
    PersistentBrowserSessionModel.upstream_cdp_url.is_(None),
    PersistentBrowserSessionModel.browser_address.isnot(None),
    PersistentBrowserSessionModel.browser_vendor == EXTERNAL_CDP_BROWSER_VENDOR,
)
_NOT_EXTERNAL_CDP = PersistentBrowserSessionModel.browser_vendor.is_distinct_from(EXTERNAL_CDP_BROWSER_VENDOR)


def release_browser_session_update(
    session_id: str,
    organization_id: str,
    *,
    expected_runnable_id: str,
    expected_runnable_generation_id: str | None,
    observed_last_activity_at: datetime | None,
    allow_retirement_release: bool,
    current_target_id: str | None | object = _UNSET,
) -> Update:
    model = PersistentBrowserSessionModel
    statement = update(model).where(
        model.persistent_browser_session_id == session_id,
        model.organization_id == organization_id,
        model.deleted_at.is_(None),
        model.runnable_id == expected_runnable_id,
    )
    if not allow_retirement_release:
        statement = statement.where(model.runnable_type.is_distinct_from(SESSION_RETIREMENT_RUNNABLE_TYPE))
    if expected_runnable_generation_id is not None:
        statement = statement.where(model.runnable_generation_id == expected_runnable_generation_id)
    if observed_last_activity_at is not None:
        statement = statement.where(
            model.last_activity_at.is_not_distinct_from(to_naive_utc(observed_last_activity_at))
        )
    values: dict[str, object] = {
        "runnable_type": None,
        "runnable_id": None,
        "runnable_generation_id": None,
        "download_run_id": None,
    }
    if current_target_id is not _UNSET:
        values["current_target_id"] = current_target_id
    return statement.values(**values)


def clear_terminal_session_fields(row: PersistentBrowserSessionModel) -> None:
    """A registration's upstream carries the caller's CDP credential, which must not outlive it."""
    row.download_run_id = None
    if row.browser_vendor == EXTERNAL_CDP_BROWSER_VENDOR:
        row.upstream_cdp_url = None


def session_end_within_time_limit(row: PersistentBrowserSessionModel, ended_at: datetime) -> datetime:
    """``ended_at``, but no later than the session's own time limit and never before its start."""
    if row.started_at is None or row.timeout_minutes is None:
        return ended_at
    return max(row.started_at, min(ended_at, row.started_at + timedelta(minutes=row.timeout_minutes)))


def complete_browser_session_row(
    row: PersistentBrowserSessionModel, close_reason: str | None = None, *, end_within_time_limit: bool = False
) -> bool:
    """Apply the normal completed outcome to a locked row. The caller commits."""
    if row.completed_at is not None:
        return False
    now = naive_utc_now()
    row.completed_at = session_end_within_time_limit(row, now) if end_within_time_limit else now
    row.close_reason = row.close_reason or close_reason
    row.status = resolve_terminal_status("completed", row.close_reason)
    clear_terminal_session_fields(row)
    return True


def archive_browser_session_row(row: PersistentBrowserSessionModel) -> bool:
    address = row.browser_address
    if not address or "::closed::" in address:
        return False
    row.browser_address = f"{address}::closed::{uuid.uuid4().hex}"
    return True


# Longer than a registration probe can run: a 10 s connect plus a detach bounded by BROWSER_CLOSE_TIMEOUT (180 s).
_ABANDONED_RESERVATION_AGE = timedelta(minutes=5)


async def _take_advisory_xact_lock(session: AsyncSession, key: str) -> None:
    bind = session.get_bind()
    if bind.dialect.name not in {"postgresql", "postgres"}:
        return
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(key))))


def _managed_browser_profile_query(
    organization_id: str, workflow_permanent_id: str, browser_profile_key_digest: str
) -> Select[tuple[BrowserProfileModel]]:
    return (
        select(BrowserProfileModel)
        .filter_by(
            organization_id=organization_id,
            workflow_permanent_id=workflow_permanent_id,
            browser_profile_key_digest=browser_profile_key_digest,
            is_managed=True,
        )
        .filter(BrowserProfileModel.deleted_at.is_(None))
    )


def unattributed_ember_session(organization_id: str) -> ColumnElement[bool]:
    """A Copilot browser that names no workflow and that no run, task, debug session, recording, binding or managed
    profile ties to one: it predates the record of the workflow it authors, so whose browser it is cannot be known."""
    browser = PersistentBrowserSessionModel
    session_id = browser.persistent_browser_session_id
    return and_(
        # NULL-safe: a plain session has no creator, and NOT of a NULL comparison would hide it from every list.
        browser.created_by.is_not_distinct_from(EMBER_RUN_CREATOR),
        browser.created_for_workflow_permanent_id.is_(None),
        browser.created_for_workflow_run_id.is_(None),
        browser.bound_workflow_permanent_id.is_(None),
        ~exists().where(
            BrowserProfileModel.organization_id == organization_id,
            BrowserProfileModel.browser_profile_id == browser.browser_profile_id,
            BrowserProfileModel.workflow_permanent_id.is_not(None),
        ),
        # A link counts only when it names a workflow: a standalone task with no workflow run attributes nothing.
        *(
            ~exists().where(model.organization_id == organization_id, column == session_id, workflow.is_not(None))
            for model, column, workflow in (
                (WorkflowRunModel, WorkflowRunModel.browser_session_id, WorkflowRunModel.workflow_permanent_id),
                (TaskV2Model, TaskV2Model.browser_session_id, TaskV2Model.workflow_permanent_id),
                (DebugSessionModel, DebugSessionModel.browser_session_id, DebugSessionModel.workflow_permanent_id),
                (
                    BrowserRecordingModel,
                    BrowserRecordingModel.browser_session_id,
                    BrowserRecordingModel.workflow_permanent_id,
                ),
            )
        ),
        *(
            ~exists().where(
                model.organization_id == organization_id,
                column == session_id,
                run_column == WorkflowRunModel.workflow_run_id,
                WorkflowRunModel.organization_id == organization_id,
                WorkflowRunModel.workflow_permanent_id.is_not(None),
            )
            for model, column, run_column in (
                (TaskModel, TaskModel.browser_session_id, TaskModel.workflow_run_id),
                (TaskV2Model, TaskV2Model.browser_session_id, TaskV2Model.workflow_run_id),
                (
                    WorkflowRunAttemptModel,
                    WorkflowRunAttemptModel.pinned_browser_session_id,
                    WorkflowRunAttemptModel.workflow_run_id,
                ),
            )
        ),
    )


async def _session_folder_filter(organization_id: str) -> ColumnElement[bool] | None:
    """Hide sessions a hidden workflow ran, debugged or recorded in; they hold that workflow's browser and recordings."""
    hidden = await _hidden_workflow_ids(organization_id)
    if hidden is None:
        return None
    if not hidden:
        # Restrictions exist but hide no workflow from this caller: only the unattributed rule applies, as in authorize.
        return ~unattributed_ember_session(organization_id)
    session_id = PersistentBrowserSessionModel.persistent_browser_session_id
    bound = PersistentBrowserSessionModel.bound_workflow_permanent_id
    created_for = PersistentBrowserSessionModel.created_for_workflow_permanent_id
    return and_(
        or_(bound.is_(None), bound.not_in(hidden)),
        # A Copilot chat's own browser belongs to the workflow being authored. One from before that was recorded is
        # judged by whatever else links it, and hidden only when nothing does.
        or_(created_for.is_(None), created_for.not_in(hidden)),
        ~unattributed_ember_session(organization_id),
        # A session being provisioned for a run belongs to that run before the run row records it.
        ~exists().where(
            WorkflowRunModel.organization_id == organization_id,
            WorkflowRunModel.workflow_run_id == PersistentBrowserSessionModel.created_for_workflow_run_id,
            WorkflowRunModel.workflow_permanent_id.in_(hidden),
        ),
        # A session seeded from a hidden workflow's managed profile holds that workflow's login.
        ~exists().where(
            BrowserProfileModel.organization_id == organization_id,
            BrowserProfileModel.browser_profile_id == PersistentBrowserSessionModel.browser_profile_id,
            BrowserProfileModel.workflow_permanent_id.in_(hidden),
        ),
        *(
            ~exists().where(
                model.organization_id == organization_id,
                model.browser_session_id == session_id,
                model.workflow_permanent_id.in_(hidden),
            )
            for model in (WorkflowRunModel, DebugSessionModel, BrowserRecordingModel, TaskV2Model)
        ),
        # A retry can move the run to a new session while its earlier tasks keep the old one, and a Task V2 may
        # record only its workflow run.
        *(
            ~exists().where(
                task.organization_id == organization_id,
                task.browser_session_id == session_id,
                task.workflow_run_id == WorkflowRunModel.workflow_run_id,
                WorkflowRunModel.workflow_permanent_id.in_(hidden),
            )
            for task in (TaskModel, TaskV2Model)
        ),
        # A retry or failed dispatch can leave the session pinned only on the run's attempt.
        ~exists().where(
            WorkflowRunAttemptModel.organization_id == organization_id,
            WorkflowRunAttemptModel.pinned_browser_session_id == session_id,
            WorkflowRunAttemptModel.workflow_run_id == WorkflowRunModel.workflow_run_id,
            WorkflowRunModel.workflow_permanent_id.in_(hidden),
        ),
    )


def browser_cell_download_drain_failure_update(session_id: str, organization_id: str) -> Update:
    # Keep an open session eligible for reaping while making an already closed session failed.
    return (
        update(PersistentBrowserSessionModel)
        .where(PersistentBrowserSessionModel.persistent_browser_session_id == session_id)
        .where(PersistentBrowserSessionModel.organization_id == organization_id)
        .where(PersistentBrowserSessionModel.deleted_at.is_(None))
        .values(
            close_reason=BrowserSessionCloseReason.download_drain_failed,
            status=case(
                (PersistentBrowserSessionModel.completed_at.is_not(None), PersistentBrowserSessionStatus.failed),
                else_=PersistentBrowserSessionModel.status,
            ),
        )
    )


class BrowserSessionsRepository(BaseRepository):
    """Database operations for browser profiles and persistent browser sessions."""

    def _session_from_row(self, row: PersistentBrowserSessionModel) -> PersistentBrowserSession:
        # Every session read goes through here so a subclass can derive fields the row stores in reduced form.
        return PersistentBrowserSession.model_validate(row)

    @db_operation("get_embed_policy")
    async def get_embed_policy(self, organization_id: str) -> EmbedPolicy:
        async with self.Session() as session:
            row = await session.get(OrganizationEmbedSettingsModel, organization_id)
            if row is None:
                return EmbedPolicy()
            return EmbedPolicy(
                allowed_browsing_hosts=list(row.allowed_browsing_hosts or []),
                allow_file_uploads=bool(row.allow_file_uploads),
            )

    @db_operation("set_embed_policy")
    async def set_embed_policy(self, organization_id: str, policy: EmbedPolicy) -> EmbedPolicy:
        now = naive_utc_now()
        values = {
            "allowed_browsing_hosts": policy.allowed_browsing_hosts,
            "allow_file_uploads": policy.allow_file_uploads,
        }
        async with self.Session() as session:
            insert = sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert
            stmt = insert(OrganizationEmbedSettingsModel).values(
                organization_id=organization_id, created_at=now, modified_at=now, **values
            )
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[OrganizationEmbedSettingsModel.organization_id],
                    set_={**values, "modified_at": now},
                )
            )
            await session.commit()
            return policy

    @db_operation("redeem_embed_token")
    async def redeem_embed_token(self, *, token_id: str, organization_id: str, expires_at: datetime) -> bool:
        """Record a single-use token as spent; False when it was already spent."""
        now = naive_utc_now()
        async with self.Session() as session:
            # The margin keeps a row past the token's own expiry check, so a replay at the expiry instant still collides.
            swept_before = now - timedelta(minutes=1)
            await session.execute(
                delete(EmbedTokenRedemptionModel).where(EmbedTokenRedemptionModel.expires_at < swept_before)
            )
            session.add(
                EmbedTokenRedemptionModel(
                    token_id=token_id,
                    organization_id=organization_id,
                    expires_at=to_naive_utc(expires_at),
                    created_at=now,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return False
            return True

    @db_operation("create_browser_profile")
    async def create_browser_profile(
        self,
        organization_id: str,
        name: str,
        description: str | None = None,
        source_browser_type: str | None = None,
        proxy_location: ProxyLocationInput = None,
        proxy_session_id: str | None = None,
        *,
        browser_profile_id: str | None = None,
        workflow_permanent_id: str | None = None,
        source_browser_session_id: str | None = None,
        source_workflow_run_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> BrowserProfile:
        async with nullcontext(session) if session is not None else self.Session() as connection:
            browser_profile_id = browser_profile_id or generate_browser_profile_id()
            proxy_location, proxy_session_id = normalize_proxy_pin_for_create(
                proxy_location=proxy_location,
                proxy_session_id=proxy_session_id,
                entity_id=browser_profile_id,
            )
            browser_profile = BrowserProfileModel(
                browser_profile_id=browser_profile_id,
                organization_id=organization_id,
                name=name,
                description=description,
                source_browser_type=source_browser_type,
                proxy_location=serialize_proxy_location(proxy_location),
                proxy_session_id=proxy_session_id,
                workflow_permanent_id=workflow_permanent_id,
                source_browser_session_id=source_browser_session_id,
                source_workflow_run_id=source_workflow_run_id,
            )
            connection.add(browser_profile)
            if session is None:
                await connection.commit()
            else:
                await connection.flush()
            await connection.refresh(browser_profile)
            return BrowserProfile.model_validate(browser_profile)

    @db_operation("commit_created_browser_profile_writer")
    async def commit_created_browser_profile_writer(
        self,
        *,
        profile_id: str,
        organization_id: str,
        source_browser_type: str,
        source_workflow_run_id: str,
        source_browser_session_id: str | None,
    ) -> BrowserProfile:
        async with self.Session() as session:
            row = await session.scalar(
                update(BrowserProfileModel)
                .filter_by(
                    browser_profile_id=profile_id,
                    organization_id=organization_id,
                    source_workflow_run_id=source_workflow_run_id,
                    source_browser_session_id=source_browser_session_id,
                    source_browser_type=None,
                    deleted_at=None,
                )
                .values(source_browser_type=source_browser_type)
                .returning(BrowserProfileModel)
            )
            if row is None:
                raise BrowserProfileNotFound(profile_id=profile_id, organization_id=organization_id)
            profile = BrowserProfile.model_validate(row)
            await session.commit()
            return profile

    @db_operation("delete_unwritten_workflow_browser_profile")
    async def delete_unwritten_workflow_browser_profile(
        self,
        *,
        profile_id: str,
        organization_id: str,
        source_workflow_run_id: str,
        source_browser_session_id: str | None,
    ) -> bool:
        async with self.Session() as session:
            removed = await session.scalar(
                delete(BrowserProfileModel)
                .filter_by(
                    browser_profile_id=profile_id,
                    organization_id=organization_id,
                    source_workflow_run_id=source_workflow_run_id,
                    source_browser_session_id=source_browser_session_id,
                    source_browser_type=None,
                    deleted_at=None,
                )
                .returning(BrowserProfileModel.browser_profile_id)
            )
            await session.commit()
            return removed is not None

    @db_operation("get_browser_session_workflow_permanent_ids")
    async def get_browser_session_workflow_permanent_ids(
        self, *, organization_id: str, browser_session_id: str
    ) -> frozenset[str]:
        """Every workflow a session's browser state came from, by the same links the session folder rule counts."""
        browser = PersistentBrowserSessionModel
        run = WorkflowRunModel
        this_session = and_(
            browser.organization_id == organization_id, browser.persistent_browser_session_id == browser_session_id
        )
        sources = [
            select(browser.bound_workflow_permanent_id.label("wpid")).where(this_session),
            select(browser.created_for_workflow_permanent_id.label("wpid")).where(this_session),
            select(run.workflow_permanent_id.label("wpid")).where(
                this_session,
                run.organization_id == organization_id,
                run.workflow_run_id == browser.created_for_workflow_run_id,
            ),
            select(BrowserProfileModel.workflow_permanent_id.label("wpid")).where(
                this_session,
                BrowserProfileModel.organization_id == organization_id,
                BrowserProfileModel.browser_profile_id == browser.browser_profile_id,
            ),
            *(
                select(model.workflow_permanent_id.label("wpid")).where(
                    model.organization_id == organization_id, model.browser_session_id == browser_session_id
                )
                for model in (WorkflowRunModel, DebugSessionModel, BrowserRecordingModel, TaskV2Model)
            ),
            *(
                select(run.workflow_permanent_id.label("wpid")).where(
                    task.organization_id == organization_id,
                    task.browser_session_id == browser_session_id,
                    run.organization_id == organization_id,
                    run.workflow_run_id == task.workflow_run_id,
                )
                for task in (TaskModel, TaskV2Model)
            ),
            select(run.workflow_permanent_id.label("wpid")).where(
                WorkflowRunAttemptModel.organization_id == organization_id,
                WorkflowRunAttemptModel.pinned_browser_session_id == browser_session_id,
                run.organization_id == organization_id,
                run.workflow_run_id == WorkflowRunAttemptModel.workflow_run_id,
            ),
        ]
        async with self.Session() as session:
            rows = await session.scalars(union(*sources))
            return frozenset(workflow_permanent_id for workflow_permanent_id in rows if workflow_permanent_id)

    @db_operation("get_browser_profile_sources")
    async def get_browser_profile_sources(
        self, *, organization_id: str, browser_profile_ids: set[str]
    ) -> dict[str, tuple[str | None, str | None]]:
        """(source session, source run) for each profile that was saved from one."""
        if not browser_profile_ids:
            return {}
        async with self.Session() as session:
            rows = await session.execute(
                select(
                    BrowserProfileModel.browser_profile_id,
                    BrowserProfileModel.source_browser_session_id,
                    BrowserProfileModel.source_workflow_run_id,
                ).where(
                    BrowserProfileModel.organization_id == organization_id,
                    BrowserProfileModel.browser_profile_id.in_(browser_profile_ids),
                    or_(
                        BrowserProfileModel.source_browser_session_id.is_not(None),
                        BrowserProfileModel.source_workflow_run_id.is_not(None),
                    ),
                )
            )
            return {profile_id: (session_id, run_id) for profile_id, session_id, run_id in rows.all()}

    @db_operation("get_browser_session_seed_profile_ids")
    async def get_browser_session_seed_profile_ids(
        self, *, organization_id: str, browser_session_ids: set[str]
    ) -> dict[str, str]:
        """The profile each session was started from, for sessions started from one."""
        if not browser_session_ids:
            return {}
        async with self.Session() as session:
            rows = await session.execute(
                select(
                    PersistentBrowserSessionModel.persistent_browser_session_id,
                    PersistentBrowserSessionModel.browser_profile_id,
                ).where(
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.persistent_browser_session_id.in_(browser_session_ids),
                    PersistentBrowserSessionModel.browser_profile_id.is_not(None),
                )
            )
            return {browser_session_id: browser_profile_id for browser_session_id, browser_profile_id in rows.all()}

    @db_operation("get_browser_profile_source_seed_ids")
    async def get_browser_profile_source_seed_ids(
        self, *, organization_id: str, browser_session_id: str | None, workflow_run_id: str | None
    ) -> set[str]:
        """Profiles the source session or run was seeded from; their state is part of what the source holds."""
        seeds: list[Select[tuple[str | None]]] = []
        if browser_session_id:
            seeds.append(
                select(PersistentBrowserSessionModel.browser_profile_id).where(
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.persistent_browser_session_id == browser_session_id,
                )
            )
        if workflow_run_id:
            seeds.append(
                select(WorkflowRunModel.browser_profile_id).where(
                    WorkflowRunModel.organization_id == organization_id,
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                )
            )
        if not seeds:
            return set()
        async with self.Session() as session:
            rows = await session.scalars(union(*seeds))
            return {browser_profile_id for browser_profile_id in rows.all() if browser_profile_id}

    async def is_browser_profile_access_scoped(self, *, organization_id: str, profile: BrowserProfile) -> bool:
        """Whether a profile carries a workflow's or a source's access rules beyond the organization."""
        if profile.workflow_permanent_id is not None:
            return True
        sources = await self.get_browser_profile_sources(
            organization_id=organization_id, browser_profile_ids={profile.browser_profile_id}
        )
        return profile.browser_profile_id in sources

    @db_operation("get_or_create_managed_browser_profile")
    async def get_or_create_managed_browser_profile(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        browser_profile_key_digest: str,
        name: str,
    ) -> tuple[BrowserProfile, bool]:
        digest = browser_profile_key_digest or ""
        async with self.Session() as session:
            query = _managed_browser_profile_query(organization_id, workflow_permanent_id, digest)
            browser_profile = (await session.scalars(query)).first()
            if browser_profile:
                return BrowserProfile.model_validate(browser_profile), False

            browser_profile = BrowserProfileModel(
                browser_profile_id=generate_browser_profile_id(),
                organization_id=organization_id,
                name=name,
                is_managed=True,
                workflow_permanent_id=workflow_permanent_id,
                browser_profile_key_digest=digest,
            )
            session.add(browser_profile)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                browser_profile = (await session.scalars(query)).first()
                if browser_profile:
                    return BrowserProfile.model_validate(browser_profile), False
                raise
            await session.refresh(browser_profile)
            return BrowserProfile.model_validate(browser_profile), True

    @db_operation("get_managed_browser_profile")
    async def get_managed_browser_profile(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        browser_profile_key_digest: str,
    ) -> BrowserProfile | None:
        async with self.Session() as session:
            query = _managed_browser_profile_query(organization_id, workflow_permanent_id, browser_profile_key_digest)
            browser_profile = (await session.scalars(query)).first()
            return BrowserProfile.model_validate(browser_profile) if browser_profile else None

    @db_operation("get_browser_profile")
    async def get_browser_profile(
        self,
        profile_id: str,
        organization_id: str,
        include_deleted: bool = False,
    ) -> BrowserProfile | None:
        async with self.Session() as session:
            query = (
                select(BrowserProfileModel)
                .filter_by(browser_profile_id=profile_id)
                .filter_by(organization_id=organization_id)
            )
            if not include_deleted:
                query = query.filter(BrowserProfileModel.deleted_at.is_(None))

            browser_profile = (await session.scalars(query)).first()
            if not browser_profile:
                return None
            return BrowserProfile.model_validate(browser_profile)

    @db_operation("list_managed_browser_profiles_for_workflow")
    async def list_managed_browser_profiles_for_workflow(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        include_deleted: bool = False,
    ) -> list[BrowserProfile]:
        async with self.Session() as session:
            query = select(BrowserProfileModel).filter_by(
                organization_id=organization_id,
                workflow_permanent_id=workflow_permanent_id,
                is_managed=True,
            )
            if not include_deleted:
                query = query.filter(BrowserProfileModel.deleted_at.is_(None))
            browser_profiles = await session.scalars(query)
            return [BrowserProfile.model_validate(profile) for profile in browser_profiles.all()]

    @db_operation("list_browser_profiles")
    async def list_browser_profiles(
        self,
        organization_id: str,
        include_deleted: bool = False,
        page: int = 1,
        page_size: int = 10,
        search_key: str | None = None,
        managed: bool | None = None,
        exclude_search_profile_ids: set[str] | None = None,
    ) -> list[BrowserProfile]:
        if page < 1:
            raise ValueError(f"Page must be greater than 0, got {page}")
        db_page = page - 1
        # Managed profiles are keyed to one workflow (ADR 0006) and hold its logged-in state.
        folder_filter = await _folder_access_filter(organization_id, BrowserProfileModel.workflow_permanent_id)
        async with self.Session() as session:
            query = select(BrowserProfileModel).filter_by(organization_id=organization_id)
            if folder_filter is not None:
                query = query.filter(folder_filter)
            if not include_deleted:
                query = query.filter(BrowserProfileModel.deleted_at.is_(None))
            if managed is not None:
                query = query.filter(BrowserProfileModel.is_managed.is_(managed))
            if search_key:
                search_like = f"%{escape_like_term(search_key)}%"
                query = query.filter(
                    or_(
                        BrowserProfileModel.name.ilike(search_like, escape="\\"),
                        BrowserProfileModel.description.ilike(search_like, escape="\\"),
                    )
                )
                if exclude_search_profile_ids:
                    query = query.filter(BrowserProfileModel.browser_profile_id.notin_(exclude_search_profile_ids))
            # The id tie-break only needs to be deterministic so pagination stays
            # stable when created_at collides; it isn't meant to encode recency.
            query = (
                query.order_by(desc(BrowserProfileModel.created_at), desc(BrowserProfileModel.browser_profile_id))
                .limit(page_size)
                .offset(db_page * page_size)
            )
            browser_profiles = await session.scalars(query)
            profiles = [BrowserProfile.model_validate(profile) for profile in browser_profiles.all()]

            # One batched reverse-lookup for the whole page so the UI can render the credential-login role
            # without a per-row usage fetch (which fanned out one 3-table join per row on every list load).
            if profiles:
                credential_rows = await session.execute(
                    select(
                        CredentialModel.browser_profile_id,
                        CredentialModel.credential_id,
                        CredentialModel.name,
                    ).where(
                        CredentialModel.browser_profile_id.in_([p.browser_profile_id for p in profiles]),
                        CredentialModel.organization_id == organization_id,
                        CredentialModel.deleted_at.is_(None),
                    )
                )
                credential_by_profile: dict[str, tuple[str, str]] = {}
                for browser_profile_id, credential_id, name in credential_rows.all():
                    credential_by_profile.setdefault(browser_profile_id, (credential_id, name))
                for profile in profiles:
                    linked_credential = credential_by_profile.get(profile.browser_profile_id)
                    if linked_credential is not None:
                        profile.linked_credential_id, profile.linked_credential_name = linked_credential

            return profiles

    @read_retry()
    @db_operation("get_browser_profile_usage")
    async def get_browser_profile_usage(
        self,
        profile_id: str,
        organization_id: str,
        recent_window_days: int = 30,
    ) -> BrowserProfileUsage:
        """Who depends on this profile: workflows that pin it, credentials that link it, and how many
        runs it has seeded lately. Powers the Refresh/Delete used-by confirmation and the list-row badges."""
        folder_filter = await _folder_access_filter(organization_id, WorkflowModel.workflow_permanent_id)
        run_folder_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
        async with self.Session() as session:
            latest_versions = (
                select(
                    WorkflowModel.workflow_permanent_id.label("wpid"),
                    func.max(WorkflowModel.version).label("max_version"),
                )
                .where(
                    WorkflowModel.organization_id == organization_id,
                    WorkflowModel.deleted_at.is_(None),
                )
                .group_by(WorkflowModel.workflow_permanent_id)
                .subquery()
            )
            workflows_query = (
                select(WorkflowModel.workflow_permanent_id, WorkflowModel.title)
                .join(
                    latest_versions,
                    and_(
                        WorkflowModel.workflow_permanent_id == latest_versions.c.wpid,
                        WorkflowModel.version == latest_versions.c.max_version,
                    ),
                )
                .where(
                    WorkflowModel.organization_id == organization_id,
                    WorkflowModel.browser_profile_id == profile_id,
                    *([folder_filter] if folder_filter is not None else []),
                )
            )
            workflow_rows = (await session.execute(workflows_query)).all()
            workflows = [
                BrowserProfileUsageWorkflow(workflow_permanent_id=wpid, title=title, via="browser_profile_id")
                for wpid, title in workflow_rows
            ]
            # SKY-12643 adds workflows.seed_browser_profile_id (the both-checked quadrant). Until it merges
            # that column doesn't exist, so only browser_profile_id usage is reported; drop this guard and
            # add the via="seed_browser_profile_id" branch once 12643 lands (STOP-signal-3 integrate step).
            if hasattr(WorkflowModel, "seed_browser_profile_id"):
                seed_query = (
                    select(WorkflowModel.workflow_permanent_id, WorkflowModel.title)
                    .join(
                        latest_versions,
                        and_(
                            WorkflowModel.workflow_permanent_id == latest_versions.c.wpid,
                            WorkflowModel.version == latest_versions.c.max_version,
                        ),
                    )
                    .where(
                        WorkflowModel.organization_id == organization_id,
                        WorkflowModel.seed_browser_profile_id == profile_id,
                        *([folder_filter] if folder_filter is not None else []),
                    )
                )
                # A workflow can hold the same profile in both columns (lossless both-set encoding), so emit
                # a per-role entry for each rather than deduping the seed relationship away.
                for wpid, title in (await session.execute(seed_query)).all():
                    workflows.append(
                        BrowserProfileUsageWorkflow(
                            workflow_permanent_id=wpid, title=title, via="seed_browser_profile_id"
                        )
                    )

            credential_rows = (
                await session.execute(
                    select(CredentialModel.credential_id, CredentialModel.name).where(
                        CredentialModel.browser_profile_id == profile_id,
                        CredentialModel.organization_id == organization_id,
                        CredentialModel.deleted_at.is_(None),
                    )
                )
            ).all()
            credentials = [
                BrowserProfileUsageCredential(credential_id=credential_id, name=name)
                for credential_id, name in credential_rows
            ]

            recent_cutoff = naive_utc_now() - timedelta(days=recent_window_days)
            recent_seeded_run_count = (
                await session.execute(
                    select(func.count())
                    .select_from(WorkflowRunModel)
                    .where(
                        WorkflowRunModel.browser_profile_id == profile_id,
                        WorkflowRunModel.organization_id == organization_id,
                        WorkflowRunModel.created_at >= recent_cutoff,
                        *([run_folder_filter] if run_folder_filter is not None else []),
                    )
                )
            ).scalar_one()

            return BrowserProfileUsage(
                workflows=workflows,
                credentials=credentials,
                recent_seeded_run_count=recent_seeded_run_count,
            )

    @db_operation("delete_browser_profile")
    async def delete_browser_profile(
        self,
        profile_id: str,
        organization_id: str,
    ) -> list[str]:
        """Soft-delete a profile and detach any credentials linking it in ONE transaction, so a mid-failure
        can't leave the profile deleted with a credential still holding the dangling bp_ id (which a retry
        would never re-clear, since the second delete 404s on the already-deleted profile). Returns the
        credential ids that were detached."""
        async with self.Session() as session:
            query = (
                select(BrowserProfileModel)
                .filter_by(browser_profile_id=profile_id)
                .filter_by(organization_id=organization_id)
                .filter(BrowserProfileModel.deleted_at.is_(None))
            )
            browser_profile = (await session.scalars(query)).first()
            if not browser_profile:
                raise BrowserProfileNotFound(profile_id=profile_id, organization_id=organization_id)
            browser_profile.deleted_at = naive_utc_now()

            linked_credentials = (
                await session.scalars(
                    select(CredentialModel).filter_by(browser_profile_id=profile_id, organization_id=organization_id)
                )
            ).all()
            cleared_credential_ids = [credential.credential_id for credential in linked_credentials]
            for credential in linked_credentials:
                credential.browser_profile_id = None

            await session.commit()
            return cleared_credential_ids

    @db_operation("has_live_browser_profile_references")
    async def has_live_browser_profile_references(
        self,
        profile_id: str,
        organization_id: str,
        exclude_credential_id: str | None = None,
    ) -> bool:
        """True if any LIVE owner still seeds from this profile: another non-deleted credential, a
        non-deleted workflow, an in-flight workflow run (nonterminal status), or an active persistent
        session. Terminal/historical workflow runs are ignored — every profile that ran accumulates those.
        Guards credential-delete reaping so a shared/pinned/in-use profile is never deleted out from under a live owner."""
        async with self.Session() as session:
            cred_query = (
                select(CredentialModel.browser_profile_id)
                .filter(CredentialModel.browser_profile_id == profile_id)
                .filter(CredentialModel.organization_id == organization_id)
                .filter(CredentialModel.deleted_at.is_(None))
            )
            if exclude_credential_id is not None:
                cred_query = cred_query.filter(CredentialModel.credential_id != exclude_credential_id)
            if (await session.scalars(cred_query.limit(1))).first() is not None:
                return True

            workflow_query = (
                select(WorkflowModel.browser_profile_id)
                .filter(WorkflowModel.browser_profile_id == profile_id)
                .filter(WorkflowModel.organization_id == organization_id)
                .filter(WorkflowModel.deleted_at.is_(None))
                .limit(1)
            )
            if (await session.scalars(workflow_query)).first() is not None:
                return True

            # In-flight runs seeded from this profile (matches ix_workflow_runs_nonterminal_status);
            # terminal runs are historical and must NOT block, or the guard would never fire.
            run_query = (
                select(WorkflowRunModel.browser_profile_id)
                .filter(WorkflowRunModel.browser_profile_id == profile_id)
                .filter(WorkflowRunModel.organization_id == organization_id)
                .filter(
                    WorkflowRunModel.status.in_(
                        (
                            WorkflowRunStatus.created,
                            WorkflowRunStatus.queued,
                            WorkflowRunStatus.running,
                            WorkflowRunStatus.paused,
                        )
                    )
                )
                .limit(1)
            )
            if (await session.scalars(run_query)).first() is not None:
                return True

            # A NULL status is a nascent session, not a terminal one — treat it as active so it blocks.
            session_query = (
                select(PersistentBrowserSessionModel.browser_profile_id)
                .filter(PersistentBrowserSessionModel.browser_profile_id == profile_id)
                .filter(PersistentBrowserSessionModel.organization_id == organization_id)
                .filter(
                    or_(
                        PersistentBrowserSessionModel.status.is_(None),
                        PersistentBrowserSessionModel.status.not_in(FINAL_STATUSES),
                    )
                )
                .limit(1)
            )
            if (await session.scalars(session_query)).first() is not None:
                return True

        return False

    @db_operation("hard_delete_browser_profile")
    async def hard_delete_browser_profile(
        self,
        profile_id: str,
        organization_id: str,
    ) -> None:
        async with self.Session() as session:
            query = (
                select(BrowserProfileModel)
                .filter_by(browser_profile_id=profile_id)
                .filter_by(organization_id=organization_id)
            )
            browser_profile = (await session.scalars(query)).first()
            if not browser_profile:
                raise BrowserProfileNotFound(profile_id=profile_id, organization_id=organization_id)
            await session.delete(browser_profile)
            await session.commit()

    @db_operation("update_browser_profile")
    async def update_browser_profile(
        self,
        profile_id: str,
        organization_id: str,
        name: str | None = None,
        description: str | None = None,
        proxy_location: ProxyLocationInput | object = _UNSET,
        proxy_session_id: str | None | object = _UNSET,
        rotate_proxy_session_id: bool = False,
    ) -> BrowserProfile:
        async with self.Session() as session:
            query = (
                select(BrowserProfileModel)
                .filter_by(browser_profile_id=profile_id)
                .filter_by(organization_id=organization_id)
                .filter(BrowserProfileModel.deleted_at.is_(None))
            )
            browser_profile = (await session.scalars(query)).first()
            if not browser_profile:
                raise BrowserProfileNotFound(profile_id=profile_id, organization_id=organization_id)

            if name is not None:
                browser_profile.name = name
            if description is not None:
                browser_profile.description = description
            apply_proxy_pin_to_model(
                browser_profile,
                entity_id=profile_id,
                proxy_location=proxy_location,
                proxy_session_id=proxy_session_id,
                unset=_UNSET,
                rotate_proxy_session_id=rotate_proxy_session_id,
            )

            await session.commit()
            await session.refresh(browser_profile)
            return BrowserProfile.model_validate(browser_profile)

    @db_operation("touch_browser_profile")
    async def touch_browser_profile(self, profile_id: str, organization_id: str) -> None:
        async with self.Session() as session:
            query = (
                select(BrowserProfileModel)
                .filter_by(browser_profile_id=profile_id)
                .filter_by(organization_id=organization_id)
                .filter(BrowserProfileModel.deleted_at.is_(None))
            )
            browser_profile = (await session.scalars(query)).first()
            if not browser_profile:
                raise BrowserProfileNotFound(profile_id=profile_id, organization_id=organization_id)
            browser_profile.modified_at = naive_utc_now()
            await session.commit()

    @db_operation("mark_verified_login")
    async def mark_verified_login(self, profile_id: str, organization_id: str, when: datetime | None = None) -> None:
        """Stamp the verified-login timestamp used by the living-profile concurrency guard (a
        healthy-run write is skipped when this is newer than the writer's seed snapshot)."""
        async with self.Session() as session:
            query = (
                select(BrowserProfileModel)
                .filter_by(browser_profile_id=profile_id)
                .filter_by(organization_id=organization_id)
                .filter(BrowserProfileModel.deleted_at.is_(None))
            )
            browser_profile = (await session.scalars(query)).first()
            if not browser_profile:
                raise BrowserProfileNotFound(profile_id=profile_id, organization_id=organization_id)
            stamp = when or naive_utc_now()
            browser_profile.last_verified_login_at = stamp
            browser_profile.modified_at = stamp
            await session.commit()

    @db_operation("get_active_persistent_browser_sessions")
    async def get_active_persistent_browser_sessions(
        self,
        organization_id: str,
        active_hours: int = 24,
        *,
        include_external_cdp: bool = False,
    ) -> list[PersistentBrowserSession]:
        """Active sessions for an organization. Registered external browsers only on request, because some callers
        close every session listed and must not end a browser the customer runs."""
        async with self.Session() as session:
            query = (
                select(PersistentBrowserSessionModel)
                .filter_by(organization_id=organization_id)
                .filter_by(deleted_at=None)
                .filter_by(completed_at=None)
                .filter(PersistentBrowserSessionModel.created_at > naive_utc_now() - timedelta(hours=active_hours))
                .filter(_VISIBLE_TO_CUSTOMER)
            )
            if not include_external_cdp:
                query = query.filter(_NOT_EXTERNAL_CDP)
            result = await session.execute(query)
            sessions = result.scalars().all()
            return [self._session_from_row(session) for session in sessions]

    @db_operation("get_persistent_browser_sessions_history")
    async def get_persistent_browser_sessions_history(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        lookback_hours: int = 24 * 7,
    ) -> list[PersistentBrowserSession]:
        """Get persistent browser sessions history for an organization."""
        folder_filter = await _session_folder_filter(organization_id)
        async with self.Session() as session:
            open_first = case(
                (
                    PersistentBrowserSessionModel.status == "running",
                    0,  # open
                ),
                else_=1,  # not open
            )

            result = await session.execute(
                select(PersistentBrowserSessionModel)
                .filter_by(organization_id=organization_id)
                .filter_by(deleted_at=None)
                .filter(PersistentBrowserSessionModel.created_at > (naive_utc_now() - timedelta(hours=lookback_hours)))
                .filter(_VISIBLE_TO_CUSTOMER)
                .filter(*([folder_filter] if folder_filter is not None else []))
                .order_by(
                    open_first.asc(),  # open sessions first
                    PersistentBrowserSessionModel.created_at.desc(),  # then newest within each group
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
            sessions = result.scalars().all()
            return [self._session_from_row(session) for session in sessions]

    @db_operation("get_persistent_browser_sessions_history_count")
    async def get_persistent_browser_sessions_history_count(
        self,
        organization_id: str,
        lookback_hours: int = 24 * 7,
    ) -> int:
        """Count persistent browser sessions in an organization's history window.

        Mirrors the filters of :meth:`get_persistent_browser_sessions_history` so the
        total matches what the paginated read returns.
        """
        folder_filter = await _session_folder_filter(organization_id)
        async with self.Session() as session:
            count_query = (
                select(func.count())
                .select_from(PersistentBrowserSessionModel)
                .filter_by(organization_id=organization_id)
                .filter_by(deleted_at=None)
                .filter(PersistentBrowserSessionModel.created_at > (naive_utc_now() - timedelta(hours=lookback_hours)))
                .filter(_VISIBLE_TO_CUSTOMER)
                .filter(*([folder_filter] if folder_filter is not None else []))
            )
            return (await session.execute(count_query)).scalar_one()

    @read_retry()
    @db_operation("get_folder_visible_browser_session_ids")
    async def get_folder_visible_browser_session_ids(self, organization_id: str, session_ids: list[str]) -> set[str]:
        """The given sessions the caller may see, in one query; every one when no folder is hidden."""
        folder_filter = await _session_folder_filter(organization_id)
        if folder_filter is None or not session_ids:
            return set(session_ids)
        async with self.Session() as session:
            rows = await session.scalars(
                select(PersistentBrowserSessionModel.persistent_browser_session_id).where(
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.persistent_browser_session_id.in_(session_ids),
                    folder_filter,
                )
            )
            return set(rows.all())

    @db_operation("get_live_bound_persistent_browser_session", log_errors=False)
    async def get_live_bound_persistent_browser_session(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        bound_key: str | None,
    ) -> PersistentBrowserSession | None:
        """Get the sole live session bound to a workflow lane."""
        async with self.Session() as session:
            query = (
                select(PersistentBrowserSessionModel)
                .filter_by(
                    organization_id=organization_id,
                    bound_workflow_permanent_id=workflow_permanent_id,
                    deleted_at=None,
                )
                .filter(PersistentBrowserSessionModel.status.in_(("created", "running", "retry")))
            )
            if bound_key is None:
                query = query.filter(PersistentBrowserSessionModel.bound_key.is_(None))
            else:
                query = query.filter(PersistentBrowserSessionModel.bound_key == bound_key)
            persistent_browser_session = (await session.scalars(query)).first()
            if persistent_browser_session is None:
                return None
            return self._session_from_row(persistent_browser_session)

    @db_operation("clear_persistent_browser_session_binding")
    async def clear_persistent_browser_session_binding(
        self,
        *,
        session_id: str,
        organization_id: str,
        expected_workflow_permanent_id: str,
        expected_bound_key: str | None,
        retiring_workflow_run_id: str,
        expected_runnable_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
        db_session: AsyncSession | None = None,
    ) -> bool:
        """Clear a workflow binding without stealing a live immutable lease.

        An ownerless row is claimed for retirement. An occupied terminal-owner row keeps its owner
        and generation so stream teardown or the reaper can release it later. A supplied session
        keeps the update in the caller's transaction; the caller owns its commit.
        """
        async with self.Session() if db_session is None else nullcontext(db_session) as session:
            statement = update(PersistentBrowserSessionModel).where(
                PersistentBrowserSessionModel.persistent_browser_session_id == session_id,
                PersistentBrowserSessionModel.organization_id == organization_id,
                PersistentBrowserSessionModel.deleted_at.is_(None),
                PersistentBrowserSessionModel.bound_workflow_permanent_id == expected_workflow_permanent_id,
            )
            values: dict[str, str | None] = {
                "bound_workflow_permanent_id": None,
                "bound_key": None,
                "download_run_id": None,
            }
            if expected_runnable_id is None:
                statement = statement.where(PersistentBrowserSessionModel.runnable_id.is_(None))
                values.update(
                    runnable_type=SESSION_RETIREMENT_RUNNABLE_TYPE,
                    runnable_id=retiring_workflow_run_id,
                )
            else:
                statement = statement.where(PersistentBrowserSessionModel.runnable_id == expected_runnable_id)
                if expected_runnable_generation_id is not None:
                    statement = statement.where(
                        PersistentBrowserSessionModel.runnable_generation_id == expected_runnable_generation_id
                    )
            if expected_bound_key is None:
                statement = statement.where(PersistentBrowserSessionModel.bound_key.is_(None))
            else:
                statement = statement.where(PersistentBrowserSessionModel.bound_key == expected_bound_key)
            result = await session.scalars(
                statement.values(**values).returning(PersistentBrowserSessionModel.persistent_browser_session_id)
            )
            if result.first() is None:
                return False
            if db_session is None:
                await session.commit()
            return True

    @read_retry()
    @db_operation("get_persistent_browser_session_by_runnable_id", log_errors=False)
    async def get_persistent_browser_session_by_runnable_id(
        self, runnable_id: str, organization_id: str | None = None
    ) -> PersistentBrowserSession | None:
        """Get a specific persistent browser session."""
        async with self.Session() as session:
            query = (
                select(PersistentBrowserSessionModel)
                .filter_by(runnable_id=runnable_id)
                .filter_by(deleted_at=None)
                .filter_by(completed_at=None)
            )
            if organization_id:
                query = query.filter_by(organization_id=organization_id)
            persistent_browser_session = (await session.scalars(query)).first()
            if persistent_browser_session:
                return self._session_from_row(persistent_browser_session)
            return None

    @read_retry()
    @db_operation("get_persistent_browser_session_ids_by_runnable_ids", log_errors=False)
    async def get_persistent_browser_session_ids_by_runnable_ids(
        self, runnable_ids: set[str], organization_id: str
    ) -> set[str]:
        if not runnable_ids:
            return set()
        async with self.Session() as session:
            rows = await session.scalars(
                select(PersistentBrowserSessionModel.persistent_browser_session_id).where(
                    PersistentBrowserSessionModel.runnable_id.in_(runnable_ids),
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.deleted_at.is_(None),
                    PersistentBrowserSessionModel.completed_at.is_(None),
                )
            )
            return set(rows)

    @read_retry()
    @db_operation("get_persistent_browser_session", log_errors=False)
    async def get_persistent_browser_session(
        self,
        session_id: str,
        organization_id: str | None = None,
    ) -> PersistentBrowserSession | None:
        """Get a specific persistent browser session."""
        async with self.Session() as session:
            query = (
                select(PersistentBrowserSessionModel)
                .filter_by(persistent_browser_session_id=session_id)
                .filter_by(deleted_at=None)
            )
            if organization_id is not None or settings.ENV != "local":
                if organization_id is None:
                    raise ValueError("organization_id is required outside local development")
                query = query.filter_by(organization_id=organization_id)
            persistent_browser_session = (await session.scalars(query)).first()
            if persistent_browser_session:
                return self._session_from_row(persistent_browser_session)
            return None

    @db_operation("create_imported_persistent_browser_session")
    async def create_imported_persistent_browser_session(
        self,
        *,
        session_id: str,
        organization_id: str,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
    ) -> PersistentBrowserSession:
        """Create an inert, already-completed session row for externally recorded runs."""
        async with self.Session() as session:
            browser_session = PersistentBrowserSessionModel(
                persistent_browser_session_id=session_id,
                organization_id=organization_id,
                status="completed",
                started_at=to_naive_utc(started_at) if started_at else None,
                completed_at=to_naive_utc(completed_at) if completed_at else naive_utc_now(),
            )
            session.add(browser_session)
            await session.commit()
            await session.refresh(browser_session)
            return self._session_from_row(browser_session)

    @db_operation("create_vendor_cdp_browser_session")
    async def create_vendor_cdp_browser_session(
        self,
        *,
        organization_id: str,
        upstream_cdp_url: str,
        browser_vendor: str,
        browser_id: str,
        timeout_minutes: int,
    ) -> PersistentBrowserSession:
        """Create a row for a session the vendor already owns and holds directly, reachable only
        through the CDP proxy. browser_address and runnable_* stay NULL so the row is excluded
        from customer-facing session surfaces (see _VISIBLE_TO_CUSTOMER)."""
        async with self.Session() as session:
            browser_session = PersistentBrowserSessionModel(
                organization_id=organization_id,
                status="running",
                started_at=naive_utc_now(),
                timeout_minutes=timeout_minutes,
                upstream_cdp_url=upstream_cdp_url,
                browser_vendor=browser_vendor,
                browser_id=browser_id,
            )
            session.add(browser_session)
            try:
                await session.commit()
            except StatementError as exc:
                # As in set_persistent_browser_session_browser_address: a failed statement renders
                # upstream_cdp_url into the text callers log.
                exc.hide_parameters = True
                raise
            await session.refresh(browser_session)
            return self._session_from_row(browser_session)

    @db_operation("get_persistent_browser_session_unscoped")
    async def get_persistent_browser_session_unscoped(self, session_id: str) -> PersistentBrowserSession | None:
        """Primary-key read without organization scoping, for trusted internal session
        resolution (e.g. the CDP proxy) that learns the owning organization from the row."""
        async with self.Session() as session:
            query = (
                select(PersistentBrowserSessionModel)
                .filter_by(persistent_browser_session_id=session_id)
                .filter_by(deleted_at=None)
            )
            persistent_browser_session = (await session.scalars(query)).first()
            if persistent_browser_session:
                return self._session_from_row(persistent_browser_session)
            return None

    @db_operation("touch_last_activity")
    async def touch_last_activity(self, session_id: str, last_activity_at: datetime | None = None) -> None:
        """Record that a session was actively driven, for activity-based lease renewal.

        Unscoped by organization on purpose: the CDP proxy learns the owning org from the row,
        while SDK callers must verify ownership before calling. A single UPDATE with no read-back,
        and a no-op when the row is gone, keeps it cheap on the relay hot path.
        """
        ts = to_naive_utc(last_activity_at) if last_activity_at is not None else naive_utc_now()
        async with self.Session() as session:
            await session.execute(
                update(PersistentBrowserSessionModel)
                .where(PersistentBrowserSessionModel.persistent_browser_session_id == session_id)
                .where(PersistentBrowserSessionModel.deleted_at.is_(None))
                # Monotonic write: touches are fire-and-forget from the proxy, so an out-of-order
                # commit must never move last_activity_at backward and shorten a live lease.
                # CASE, not GREATEST: SQLite has no GREATEST, and the statement error rolls back
                # whatever transaction the test DB's shared connection is carrying. A NULL mark
                # fails the comparison and takes the else, matching the prior COALESCE behavior.
                .values(
                    last_activity_at=case(
                        (
                            PersistentBrowserSessionModel.last_activity_at > ts,
                            PersistentBrowserSessionModel.last_activity_at,
                        ),
                        else_=ts,
                    )
                )
            )
            await session.commit()

    @db_operation("set_current_target_id")
    async def set_current_target_id(self, session_id: str, organization_id: str, current_target_id: str) -> None:
        """Name the tab in which the session's next run starts. A run names its own when it releases the session."""
        async with self.Session() as session:
            await session.execute(
                update(PersistentBrowserSessionModel)
                .where(PersistentBrowserSessionModel.persistent_browser_session_id == session_id)
                .where(PersistentBrowserSessionModel.organization_id == organization_id)
                .where(PersistentBrowserSessionModel.deleted_at.is_(None))
                .values(current_target_id=current_target_id)
            )
            await session.commit()

    @db_operation("mark_persistent_browser_session_close_requested")
    async def mark_persistent_browser_session_close_requested(
        self, session_id: str, organization_id: str, close_requested_at: datetime | None = None
    ) -> None:
        """Record that a close was requested, so the session activity can observe it by polling.

        Write-once via COALESCE: a retried or duplicated close must not move the mark forward, or
        the completed_at - close_requested_at latency metric would measure the last request rather
        than the one the caller actually waited on. A single UPDATE with no read-back, best-effort.
        """
        ts = to_naive_utc(close_requested_at) if close_requested_at is not None else naive_utc_now()
        async with self.Session() as session:
            await session.execute(
                update(PersistentBrowserSessionModel)
                .where(PersistentBrowserSessionModel.persistent_browser_session_id == session_id)
                .where(PersistentBrowserSessionModel.organization_id == organization_id)
                .where(PersistentBrowserSessionModel.deleted_at.is_(None))
                .values(close_requested_at=func.coalesce(PersistentBrowserSessionModel.close_requested_at, ts))
            )
            await session.commit()

    @db_operation("record_persistent_browser_session_close_reason")
    async def record_persistent_browser_session_close_reason(
        self, session_id: str, organization_id: str, close_reason: str
    ) -> None:
        """Write-once like close_requested_at, and only while the row is open: the reason that started
        the teardown is the one that explains it, and a row that ended on its own keeps NULL."""
        async with self.Session() as session:
            await session.execute(
                update(PersistentBrowserSessionModel)
                .where(PersistentBrowserSessionModel.persistent_browser_session_id == session_id)
                .where(PersistentBrowserSessionModel.organization_id == organization_id)
                .where(PersistentBrowserSessionModel.deleted_at.is_(None))
                .where(PersistentBrowserSessionModel.completed_at.is_(None))
                .values(close_reason=func.coalesce(PersistentBrowserSessionModel.close_reason, close_reason))
            )
            await session.commit()

    @db_operation("is_persistent_browser_session_close_requested")
    async def is_persistent_browser_session_close_requested(self, session_id: str, organization_id: str) -> bool:
        """Whether a close has been requested. Narrow single-column read: the session activity calls
        this on a short interval for every live session, so it must not pay for the whole row."""
        async with self.Session() as session:
            close_requested_at = (
                await session.scalars(
                    select(PersistentBrowserSessionModel.close_requested_at)
                    .filter_by(persistent_browser_session_id=session_id)
                    .filter_by(organization_id=organization_id)
                    .filter_by(deleted_at=None)
                )
            ).first()
            return close_requested_at is not None

    @db_operation("clear_prewarm_binding")
    async def clear_prewarm_binding(
        self,
        *,
        session_id: str,
        organization_id: str,
        expected_bound_workflow_permanent_id: str,
        expected_bound_key: str,
    ) -> bool:
        async with self.Session() as session:
            result = await session.scalars(
                update(PersistentBrowserSessionModel)
                .where(
                    PersistentBrowserSessionModel.persistent_browser_session_id == session_id,
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.bound_workflow_permanent_id == expected_bound_workflow_permanent_id,
                    PersistentBrowserSessionModel.bound_key == expected_bound_key,
                    PersistentBrowserSessionModel.deleted_at.is_(None),
                    PersistentBrowserSessionModel.status.in_(("created", "running", "retry")),
                )
                .values(bound_workflow_permanent_id=None, bound_key=None)
                .returning(PersistentBrowserSessionModel.persistent_browser_session_id)
            )
            await session.commit()
            return result.first() is not None

    @db_operation("mark_prewarm_dispatched")
    async def mark_prewarm_dispatched(
        self,
        *,
        session_id: str,
        organization_id: str,
        expected_bound_workflow_permanent_id: str,
        expected_bound_key: str,
        expected_runnable_type: str,
        dispatched_runnable_type: str,
    ) -> bool:
        """Publish a prewarm for adoption only after its workflow was accepted."""
        async with self.Session() as session:
            result = await session.scalars(
                update(PersistentBrowserSessionModel)
                .where(
                    PersistentBrowserSessionModel.persistent_browser_session_id == session_id,
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.bound_workflow_permanent_id == expected_bound_workflow_permanent_id,
                    PersistentBrowserSessionModel.bound_key == expected_bound_key,
                    PersistentBrowserSessionModel.runnable_type == expected_runnable_type,
                    PersistentBrowserSessionModel.deleted_at.is_(None),
                    PersistentBrowserSessionModel.status.in_(("created", "running", "retry")),
                )
                .values(runnable_type=dispatched_runnable_type)
                .returning(PersistentBrowserSessionModel.persistent_browser_session_id)
            )
            await session.commit()
            return result.first() is not None

    @db_operation("claim_copilot_prestart")
    async def claim_ember_prestart(self, *, session_id: str, organization_id: str) -> bool:
        async with self.Session() as session:
            result = await session.scalars(
                update(PersistentBrowserSessionModel)
                .where(
                    PersistentBrowserSessionModel.persistent_browser_session_id == session_id,
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.runnable_type == EMBER_PRESTART_RUNNABLE_TYPE,
                    PersistentBrowserSessionModel.runnable_id.is_(None),
                    PersistentBrowserSessionModel.deleted_at.is_(None),
                    PersistentBrowserSessionModel.completed_at.is_(None),
                    PersistentBrowserSessionModel.close_requested_at.is_(None),
                    PersistentBrowserSessionModel.cdp_unreachable_at.is_(None),
                    PersistentBrowserSessionModel.status.in_(("created", "running", "retry")),
                )
                .values(runnable_type=None, claimed_at=naive_utc_now())
                .returning(PersistentBrowserSessionModel.persistent_browser_session_id)
            )
            await session.commit()
            return result.first() is not None

    @db_operation("create_persistent_browser_session")
    async def create_persistent_browser_session(
        self,
        organization_id: str,
        runnable_type: str | None = None,
        runnable_id: str | None = None,
        timeout_minutes: int | None = None,
        proxy_location: ProxyLocationInput = ProxyLocation.RESIDENTIAL,
        proxy_session_id: str | None = None,
        extensions: list[Extensions] | None = None,
        browser_type: PersistentBrowserType | None = None,
        browser_profile_id: str | None = None,
        generate_browser_profile: bool = False,
        inherit_profile_proxy: bool = False,
        provisioning_deadline_at: datetime | None = None,
        bound_workflow_permanent_id: str | None = None,
        bound_key: str | None = None,
        download_run_id: str | None = None,
        *,
        profile_read_only: bool = False,
        created_by: str | None = None,
        workflow_run_id: str | None = None,
        attempt_number: int | None = None,
        dispatch_claim_started_at: datetime | None = None,
        expected_browser_session_id: str | None = None,
        browser_settings: BrowserSettings | None = None,
        created_for_workflow_run_id: str | None = None,
        created_for_workflow_permanent_id: str | None = None,
        before_commit: BeforeSessionCommit | None = None,
    ) -> PersistentBrowserSession:
        """Create a new persistent browser session."""
        extensions_str: list[str] | None = (
            [extension.value for extension in extensions] if extensions is not None else None
        )
        async with self.Session() as session:
            run = None
            if attempt_number is not None:
                if workflow_run_id is None:
                    raise ValueError("A guarded browser creation requires a workflow run ID")
                run = await lock_workflow_run_for_dispatch(
                    session,
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                    attempt_number=attempt_number,
                    dispatch_claim_started_at=dispatch_claim_started_at,
                )
                if run is None or run.browser_session_id != expected_browser_session_id:
                    raise WorkflowAttemptDispatchSuperseded(workflow_run_id, attempt_number)
            if (
                inherit_profile_proxy
                and browser_profile_id
                and proxy_session_id is None
                and fixed_ip_fits_location(proxy_location)
            ):
                query = (
                    select(BrowserProfileModel)
                    .filter_by(browser_profile_id=browser_profile_id)
                    .filter_by(organization_id=organization_id)
                    .filter(BrowserProfileModel.deleted_at.is_(None))
                )
                browser_profile = (await session.scalars(query)).first()
                if browser_profile and browser_profile.proxy_session_id:
                    proxy_session_id = browser_profile.proxy_session_id
                    # The ORM column stores the serialized string; deserialize before it flows
                    # into serialize_proxy_location, which rejects a bare str.
                    proxy_location = cast(
                        ProxyLocationInput, parse_proxy_location_input(browser_profile.proxy_location)
                    )

            proxy_location, proxy_session_id = normalize_proxy_pin_for_create(
                proxy_location=proxy_location,
                proxy_session_id=proxy_session_id,
            )
            serialized_proxy_location = serialize_proxy_location(proxy_location)
            browser_session = PersistentBrowserSessionModel(
                organization_id=organization_id,
                runnable_type=runnable_type,
                runnable_id=runnable_id,
                download_run_id=download_run_id or runnable_id,
                timeout_minutes=timeout_minutes,
                proxy_location=serialized_proxy_location,
                proxy_session_id=proxy_session_id,
                extensions=extensions_str,
                browser_type=browser_type.value if browser_type else None,
                browser_profile_id=browser_profile_id,
                generate_browser_profile=generate_browser_profile,
                profile_read_only=profile_read_only,
                provisioning_deadline_at=to_naive_utc(provisioning_deadline_at),
                bound_workflow_permanent_id=bound_workflow_permanent_id,
                bound_key=bound_key,
                created_by=created_by,
                created_for_workflow_permanent_id=created_for_workflow_permanent_id,
                # Folder access follows the run a session is created for, before the run row records the session.
                created_for_workflow_run_id=created_for_workflow_run_id,
            )
            if browser_settings is not None and requested_timezone_id(browser_settings) is not None:
                browser_session.browser_settings = browser_settings.model_dump(mode="json")
            session.add(browser_session)
            await session.flush()
            if (
                serialized_proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
                and browser_session.proxy_session_id is None
            ):
                browser_session.proxy_session_id = generate_proxy_session_id(
                    browser_session.persistent_browser_session_id
                )
            # Creation and its association commit together, before any browser launch.
            if run is not None:
                run.browser_session_id = browser_session.persistent_browser_session_id
            # Validate after this flush (the proxy pin's UPDATE stamps modified_at) and before commit expires the row.
            await session.flush()
            if before_commit is not None:
                await before_commit(session, browser_session.persistent_browser_session_id)
            created = self._session_from_row(browser_session)
            await session.commit()
            return created

    @db_operation("record_persistent_browser_session_browser_settings_receipt")
    async def record_persistent_browser_session_browser_settings_receipt(
        self, session_id: str, organization_id: str, receipt: BrowserSettingsReceipt
    ) -> bool:
        async with self.Session() as session:
            result = await session.execute(
                update(PersistentBrowserSessionModel)
                .where(PersistentBrowserSessionModel.persistent_browser_session_id == session_id)
                .where(PersistentBrowserSessionModel.organization_id == organization_id)
                .where(
                    browser_settings_receipt_replaceable(
                        PersistentBrowserSessionModel.browser_settings_receipt, receipt
                    )
                )
                .values(browser_settings_receipt=receipt.model_dump(mode="json"))
            )
            await session.commit()
            return bool(result.rowcount)

    @db_operation("set_open_persistent_browser_session_profile_generation")
    async def set_open_persistent_browser_session_profile_generation(
        self, browser_session_id: str, organization_id: str, generate_browser_profile: bool
    ) -> PersistentBrowserSession | None:
        """Set the flag teardown reads, or return None once teardown may already have read it.

        A close writes close_reason before signalling and close_requested_at after; either means the decision may be
        taken, so the predicate is in the statement rather than in a prior read.
        """
        model = PersistentBrowserSessionModel
        async with self.Session() as session:
            row = (
                await session.scalars(
                    update(model)
                    .where(
                        model.persistent_browser_session_id == browser_session_id,
                        model.organization_id == organization_id,
                        model.deleted_at.is_(None),
                        model.completed_at.is_(None),
                        model.close_requested_at.is_(None),
                        model.close_reason.is_(None),
                        or_(model.status.is_(None), model.status.not_in(_FINAL_STATUS_VALUES)),
                    )
                    .values(generate_browser_profile=generate_browser_profile)
                    .returning(model)
                    .execution_options(populate_existing=True)
                )
            ).first()
            # Read before the commit expires the returned row.
            updated = self._session_from_row(row) if row is not None else None
            await session.commit()
            return updated

    @db_operation("update_persistent_browser_session", expected_errors=(BrowserSessionAlreadyEndedError,))
    async def update_persistent_browser_session(
        self,
        browser_session_id: str,
        *,
        status: str | None = None,
        timeout_minutes: int | None = None,
        organization_id: str | None = None,
        completed_at: datetime | None = None,
        started_at: datetime | None = None,
        browser_address: str | None = None,
        upstream_cdp_url: str | None = None,
        generate_browser_profile: bool | None = None,
        browser_profile_loaded: bool | None = None,
        workflow_run_id: str | None = None,
        exit_identity_digest: str | None = None,
        created_by: str | None = None,
    ) -> PersistentBrowserSession:
        is_liveness_write = (status is not None and status not in FINAL_STATUSES) or (
            status is None and any(value is not None for value in (started_at, browser_address, upstream_cdp_url))
        )
        values: dict[str, object] = {}
        if status:
            values["status"] = status
            if status in FINAL_STATUSES:
                values["download_run_id"] = None
        if timeout_minutes:
            values["timeout_minutes"] = timeout_minutes
        if completed_at:
            values["completed_at"] = to_naive_utc(completed_at)
            values["download_run_id"] = None
        if started_at:
            values["started_at"] = to_naive_utc(started_at)
        if browser_address is not None:
            values["browser_address"] = browser_address
        if upstream_cdp_url is not None:
            values["upstream_cdp_url"] = upstream_cdp_url
        if generate_browser_profile is not None:
            values["generate_browser_profile"] = generate_browser_profile
        if browser_profile_loaded is not None:
            values["browser_profile_loaded"] = browser_profile_loaded
        if exit_identity_digest is not None:
            values["exit_identity_digest"] = exit_identity_digest
        if created_by is not None:
            values["created_by"] = created_by

        async with self.Session() as session:
            scope = (
                PersistentBrowserSessionModel.persistent_browser_session_id == browser_session_id,
                PersistentBrowserSessionModel.organization_id == organization_id,
                PersistentBrowserSessionModel.deleted_at.is_(None),
            )
            query = select(PersistentBrowserSessionModel).where(*scope)
            try:
                if is_liveness_write and values:
                    # SQLite does not enforce FOR UPDATE; the terminal predicate must be part of
                    # the mutation itself so a close committed after a prior read still wins.
                    persistent_browser_session = (
                        await session.scalars(
                            update(PersistentBrowserSessionModel)
                            .where(
                                *scope,
                                PersistentBrowserSessionModel.completed_at.is_(None),
                                or_(
                                    PersistentBrowserSessionModel.status.is_(None),
                                    PersistentBrowserSessionModel.status.not_in(_FINAL_STATUS_VALUES),
                                ),
                            )
                            .values(**values)
                            .returning(PersistentBrowserSessionModel)
                            .execution_options(populate_existing=True)
                        )
                    ).first()
                    if persistent_browser_session is None:
                        existing = (await session.scalars(query.execution_options(populate_existing=True))).first()
                        if existing is None:
                            raise NotFoundError(f"PersistentBrowserSession {browser_session_id} not found")
                        raise BrowserSessionAlreadyEndedError(
                            browser_session_id, existing.status, existing.completed_at
                        )
                else:
                    if completed_at or is_final_status(status):
                        query = query.with_for_update()
                    persistent_browser_session = (await session.scalars(query)).first()
                    if persistent_browser_session is None:
                        raise NotFoundError(f"PersistentBrowserSession {browser_session_id} not found")
                    if is_liveness_write and (
                        is_final_status(persistent_browser_session.status)
                        or persistent_browser_session.completed_at is not None
                    ):
                        raise BrowserSessionAlreadyEndedError(
                            browser_session_id,
                            persistent_browser_session.status,
                            persistent_browser_session.completed_at,
                        )
                    if status:
                        values["status"] = resolve_terminal_status(status, persistent_browser_session.close_reason)
                    for field, value in values.items():
                        setattr(persistent_browser_session, field, value)
                    if completed_at or status in FINAL_STATUSES:
                        clear_terminal_session_fields(persistent_browser_session)
                await session.commit()
            except StatementError as exc:
                exc.hide_parameters = True
                raise
            await session.refresh(persistent_browser_session)
            return self._session_from_row(persistent_browser_session)

    @db_operation("set_persistent_browser_session_browser_address", expected_errors=(BrowserSessionAlreadyEndedError,))
    async def set_persistent_browser_session_browser_address(
        self,
        browser_session_id: str,
        browser_address: str | None,
        ip_address: str | None,
        ecs_task_arn: str | None,
        organization_id: str | None = None,
        upstream_cdp_url: str | None = None,
        browser_vendor: str | None = None,
        mark_started: bool = False,
        *,
        require_no_close_request: bool = False,
    ) -> None:
        """Set the browser address for a persistent browser session.

        browser_address is the client-facing (proxied) URL; upstream_cdp_url is the endpoint the
        CDP proxy dials and must never be handed to a client. It is never a long-lived operator
        credential, though it may carry a session-scoped token.

        mark_started starts the session's timeout clock, which is not implied by writing an
        address: an address naming the session rather than the browser is publishable before
        anything is provisioned, and starting the clock there would bill and expire a session
        that has no browser yet.

        Terminal is absorbing: the conditional predicate travels inside the UPDATE, so it refuses
        to publish liveness onto a row a concurrent close/timeout already ended. A late worker
        cannot resurrect an ended session. Cell provisioning also requires an open reservation.
        """
        values: dict[str, object] = {}
        if browser_address:
            values["browser_address"] = browser_address
        if mark_started:
            values["started_at"] = naive_utc_now()
        if ip_address:
            values["ip_address"] = ip_address
        if ecs_task_arn:
            values["ecs_task_arn"] = ecs_task_arn
        if upstream_cdp_url:
            values["upstream_cdp_url"] = upstream_cdp_url
        if browser_vendor:
            values["browser_vendor"] = browser_vendor

        async with self.Session() as session:
            if not values:
                # Nothing to publish; keep the not-found contract without a write (no liveness risk).
                existing = (
                    await session.scalars(
                        select(PersistentBrowserSessionModel)
                        .filter_by(persistent_browser_session_id=browser_session_id)
                        .filter_by(organization_id=organization_id)
                        .filter_by(deleted_at=None)
                    )
                ).first()
                if existing is None:
                    raise NotFoundError(f"PersistentBrowserSession {browser_session_id} not found")
                return

            try:
                updated = (
                    await session.scalars(
                        update(PersistentBrowserSessionModel)
                        .where(
                            PersistentBrowserSessionModel.persistent_browser_session_id == browser_session_id,
                            PersistentBrowserSessionModel.organization_id == organization_id,
                            PersistentBrowserSessionModel.deleted_at.is_(None),
                            PersistentBrowserSessionModel.completed_at.is_(None),
                            or_(
                                not require_no_close_request, PersistentBrowserSessionModel.close_requested_at.is_(None)
                            ),
                            or_(
                                PersistentBrowserSessionModel.status.is_(None),
                                PersistentBrowserSessionModel.status.not_in(_FINAL_STATUS_VALUES),
                            ),
                        )
                        .values(**values)
                        .returning(PersistentBrowserSessionModel)
                    )
                ).first()
                if updated is None:
                    existing = (
                        await session.scalars(
                            select(PersistentBrowserSessionModel)
                            .filter_by(persistent_browser_session_id=browser_session_id)
                            .filter_by(organization_id=organization_id)
                            .filter_by(deleted_at=None)
                        )
                    ).first()
                    if existing is None:
                        raise NotFoundError(f"PersistentBrowserSession {browser_session_id} not found")
                    raise BrowserSessionAlreadyEndedError(browser_session_id, existing.status, existing.completed_at)
                await session.commit()
            except StatementError as exc:
                # A failed statement renders its bound parameters — including upstream_cdp_url —
                # into the text that callers log. The type and statement still identify the fault.
                exc.hide_parameters = True
                raise

    @db_operation("update_persistent_browser_session_compute_cost")
    async def update_persistent_browser_session_compute_cost(
        self,
        session_id: str,
        organization_id: str,
        instance_type: str | None,
        duration_ms: int,
        compute_cost: float,
        compute_hourly_rate_id: int | None = None,
    ) -> None:
        """Update the compute cost fields for a persistent browser session.

        ``instance_type`` is None for a session that ran on no machine of ours -- a zero-cost
        session that never started -- and the column is then left as it was rather than blanked.
        """
        async with self.Session() as session:
            persistent_browser_session = (
                await session.scalars(
                    select(PersistentBrowserSessionModel)
                    .filter_by(persistent_browser_session_id=session_id)
                    .filter_by(organization_id=organization_id)
                    .filter_by(deleted_at=None)
                )
            ).first()
            if persistent_browser_session:
                if instance_type is not None:
                    persistent_browser_session.instance_type = instance_type
                persistent_browser_session.duration_ms = duration_ms
                persistent_browser_session.compute_cost = compute_cost
                persistent_browser_session.compute_hourly_rate_id = compute_hourly_rate_id
                await session.commit()
                await session.refresh(persistent_browser_session)
            else:
                raise NotFoundError(f"PersistentBrowserSession {session_id} not found")

    @db_operation("mark_persistent_browser_session_deleted")
    async def mark_persistent_browser_session_deleted(self, session_id: str, organization_id: str) -> None:
        """Mark a persistent browser session as deleted."""
        async with self.Session() as session:
            persistent_browser_session = (
                await session.scalars(
                    select(PersistentBrowserSessionModel)
                    .filter_by(persistent_browser_session_id=session_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first()
            if persistent_browser_session:
                persistent_browser_session.deleted_at = naive_utc_now()
                await session.commit()
                await session.refresh(persistent_browser_session)
            else:
                raise NotFoundError(f"PersistentBrowserSession {session_id} not found")

    @db_operation("prepare_browser_cell_download_lease", log_errors=False)
    async def prepare_browser_cell_download_lease(self, session_id: str, organization_id: str) -> None:
        """Give a preassigned lease its generation before sampling the unpublished browser."""
        model = PersistentBrowserSessionModel
        async with self.Session() as session:
            await session.execute(
                update(model)
                .where(
                    model.persistent_browser_session_id == session_id,
                    model.organization_id == organization_id,
                    model.runnable_id.is_not(None),
                    model.runnable_generation_id.is_(None),
                    model.upstream_cdp_url.is_(None),
                    model.close_requested_at.is_(None),
                    model.completed_at.is_(None),
                    model.deleted_at.is_(None),
                )
                .values(runnable_generation_id=uuid.uuid4().hex)
            )
            await session.commit()

    @db_operation("publish_armed_browser_cell", log_errors=False)
    async def publish_armed_browser_cell(
        self,
        session_id: str,
        organization_id: str,
        upstream: str,
        browser_vendor: str,
        observed_lease: tuple[str, str] | None,
    ) -> str | None:
        """Publish only the lease covered by the collector's initial snapshot."""
        model = PersistentBrowserSessionModel
        async with self.Session() as session:
            row = await session.scalar(
                select(model)
                .where(
                    model.persistent_browser_session_id == session_id,
                    model.organization_id == organization_id,
                    model.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError(f"PersistentBrowserSession {session_id} not found")
            if row.close_requested_at is not None or row.completed_at is not None or row.status in FINAL_STATUSES:
                raise BrowserSessionAlreadyEndedError(
                    session_id, cast(str | None, row.status), cast(datetime | None, row.completed_at)
                )
            if row.runnable_id and row.download_run_id and row.download_run_id != session_id:
                if observed_lease != (row.download_run_id, f"lease:{row.runnable_generation_id}"):
                    return None
            elif observed_lease is not None:
                return None
            if not row.browser_address or (row.upstream_cdp_url and row.upstream_cdp_url != upstream):
                raise ValueError("browser cell readiness does not match the current session")
            address = row.browser_address
            if not row.upstream_cdp_url:
                row.upstream_cdp_url = upstream
                row.browser_vendor = browser_vendor
                row.started_at = naive_utc_now()
                row.status = PersistentBrowserSessionStatus.running.value
                try:
                    await session.commit()
                except StatementError as exc:
                    exc.hide_parameters = True
                    raise
            return address

    @db_operation("occupy_persistent_browser_session")
    async def occupy_persistent_browser_session(
        self,
        session_id: str,
        runnable_type: str,
        runnable_id: str,
        organization_id: str,
        *,
        runnable_generation_id: str | None = None,
        download_run_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
        attempt_number: int | None = None,
        dispatch_claim_started_at: datetime | None = None,
        expected_browser_session_id: str | None = None,
    ) -> None:
        """Occupy a specific persistent browser session."""
        async with self.Session() as session:
            run = None
            if attempt_number is not None:
                run = await lock_workflow_run_for_dispatch(
                    session,
                    workflow_run_id=runnable_id,
                    organization_id=organization_id,
                    attempt_number=attempt_number,
                    dispatch_claim_started_at=dispatch_claim_started_at,
                )
                if run is None or run.browser_session_id != expected_browser_session_id:
                    raise WorkflowAttemptDispatchSuperseded(runnable_id, attempt_number)
            result = await session.scalars(
                update(PersistentBrowserSessionModel)
                .where(
                    PersistentBrowserSessionModel.persistent_browser_session_id == session_id,
                    PersistentBrowserSessionModel.organization_id == organization_id,
                    PersistentBrowserSessionModel.deleted_at.is_(None),
                    PersistentBrowserSessionModel.completed_at.is_(None),
                    PersistentBrowserSessionModel.close_requested_at.is_(None),
                    or_(
                        expected_runnable_generation_id is None,
                        and_(
                            PersistentBrowserSessionModel.runnable_id == runnable_id,
                            PersistentBrowserSessionModel.runnable_generation_id == expected_runnable_generation_id,
                        ),
                    ),
                    or_(
                        PersistentBrowserSessionModel.status.is_(None),
                        PersistentBrowserSessionModel.status.not_in(FINAL_STATUSES),
                    ),
                    or_(
                        PersistentBrowserSessionModel.runnable_id.is_(None),
                        and_(
                            PersistentBrowserSessionModel.runnable_id == runnable_id,
                            PersistentBrowserSessionModel.runnable_type.is_distinct_from(
                                SESSION_RETIREMENT_RUNNABLE_TYPE
                            ),
                        ),
                    ),
                )
                .values(
                    runnable_type=runnable_type,
                    runnable_id=runnable_id,
                    runnable_generation_id=runnable_generation_id,
                    download_run_id=download_run_id or runnable_id,
                )
                .returning(PersistentBrowserSessionModel)
            )
            persistent_browser_session = result.first()
            if persistent_browser_session is None:
                existing = (
                    await session.scalars(
                        select(PersistentBrowserSessionModel)
                        .filter_by(persistent_browser_session_id=session_id)
                        .filter_by(organization_id=organization_id)
                        .filter_by(deleted_at=None)
                    )
                ).first()
                if existing is None:
                    raise NotFoundError(f"PersistentBrowserSession {session_id} not found")
                raise BrowserSessionAlreadyOccupiedError(session_id, existing.runnable_id or "unknown")
            # Adoption may replace an originally absent association; a later read cannot.
            if run is not None:
                run.browser_session_id = session_id
            await session.commit()
            await session.refresh(persistent_browser_session)

    @db_operation("release_persistent_browser_session")
    async def release_persistent_browser_session(
        self,
        session_id: str,
        organization_id: str,
        *,
        expected_runnable_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
        observed_last_activity_at: datetime | None = None,
        allow_retirement_release: bool = False,
        current_target_id: str | None | object = _UNSET,
    ) -> PersistentBrowserSession | None:
        """Release a specific persistent browser session; a given current_target_id is written with the release."""
        async with self.Session() as session:
            base_filters = (
                PersistentBrowserSessionModel.persistent_browser_session_id == session_id,
                PersistentBrowserSessionModel.organization_id == organization_id,
                PersistentBrowserSessionModel.deleted_at.is_(None),
            )
            if expected_runnable_id is not None:
                statement = release_browser_session_update(
                    session_id,
                    organization_id,
                    expected_runnable_id=expected_runnable_id,
                    expected_runnable_generation_id=expected_runnable_generation_id,
                    observed_last_activity_at=observed_last_activity_at,
                    allow_retirement_release=allow_retirement_release,
                    current_target_id=current_target_id,
                )
                result = await session.scalars(statement.returning(PersistentBrowserSessionModel))
                persistent_browser_session = result.first()
                if persistent_browser_session is None:
                    return None
                await session.commit()
                await session.refresh(persistent_browser_session)
                return self._session_from_row(persistent_browser_session)

            statement = select(PersistentBrowserSessionModel).where(*base_filters)
            if not allow_retirement_release:
                statement = statement.where(
                    PersistentBrowserSessionModel.runnable_type.is_distinct_from(SESSION_RETIREMENT_RUNNABLE_TYPE)
                )
            persistent_browser_session = (await session.scalars(statement)).first()
            if persistent_browser_session is None:
                if not allow_retirement_release:
                    existing_session_id = (
                        await session.scalars(
                            select(PersistentBrowserSessionModel.persistent_browser_session_id).where(*base_filters)
                        )
                    ).first()
                    if existing_session_id is not None:
                        return None
                raise NotFoundError(f"PersistentBrowserSession {session_id} not found")

            persistent_browser_session.runnable_type = None
            persistent_browser_session.runnable_id = None
            persistent_browser_session.runnable_generation_id = None
            persistent_browser_session.download_run_id = None
            if current_target_id is not _UNSET:
                persistent_browser_session.current_target_id = current_target_id
            await session.commit()
            await session.refresh(persistent_browser_session)
            return self._session_from_row(persistent_browser_session)

    @db_operation("close_persistent_browser_session")
    async def close_persistent_browser_session(
        self,
        session_id: str,
        organization_id: str,
        *,
        workflow_run_id: str | None = None,
        close_reason: str | None = None,
        end_within_time_limit: bool = False,
    ) -> PersistentBrowserSession:
        """Close a specific persistent browser session."""
        # Cloud consumes this out-of-band context when close emits lifecycle telemetry.
        async with self.Session() as session:
            persistent_browser_session = (
                await session.scalars(
                    select(PersistentBrowserSessionModel)
                    .filter_by(persistent_browser_session_id=session_id)
                    .filter_by(organization_id=organization_id)
                    .filter_by(deleted_at=None)
                    .with_for_update()
                )
            ).first()
            if persistent_browser_session:
                if not complete_browser_session_row(
                    persistent_browser_session, close_reason, end_within_time_limit=end_within_time_limit
                ):
                    return self._session_from_row(persistent_browser_session)
                await session.commit()
                await session.refresh(persistent_browser_session)
                return self._session_from_row(persistent_browser_session)
            raise NotFoundError(f"PersistentBrowserSession {session_id} not found")

    @db_operation("get_all_active_persistent_browser_sessions")
    async def get_all_active_persistent_browser_sessions(self) -> list[PersistentBrowserSessionModel]:
        """Get all active persistent browser sessions across all organizations."""
        async with self.Session() as session:
            result = await session.execute(select(PersistentBrowserSessionModel).filter_by(deleted_at=None))
            return result.scalars().all()

    @db_operation("archive_browser_session_address")
    async def archive_browser_session_address(self, session_id: str, organization_id: str) -> None:
        """Suffix browser_address with a unique tag so the unique constraint
        no longer blocks new sessions that reuse the same local address."""
        async with self.Session() as session:
            row = (
                await session.scalars(
                    select(PersistentBrowserSessionModel)
                    .filter_by(persistent_browser_session_id=session_id)
                    .filter_by(organization_id=organization_id)
                    .filter_by(deleted_at=None)
                )
            ).first()

            if row is not None and archive_browser_session_row(row):
                await session.commit()

    @db_operation("get_uncompleted_persistent_browser_sessions")
    async def get_uncompleted_persistent_browser_sessions(
        self, vendor_held_by: str | None = None, organization_id: str | None = None
    ) -> list[PersistentBrowserSessionModel]:
        """Get all browser sessions that have not been completed or deleted."""
        query = select(PersistentBrowserSessionModel).filter_by(deleted_at=None).filter_by(completed_at=None)
        if organization_id is not None:
            query = query.filter_by(organization_id=organization_id)
        if vendor_held_by is not None:
            # The vendor-held shape (an upstream, no browser_address) restated so idx_pbs_vendor_held_lease serves this.
            query = query.filter_by(browser_vendor=vendor_held_by, browser_address=None).filter(
                PersistentBrowserSessionModel.upstream_cdp_url.isnot(None)
            )
        async with self.Session() as session:
            result = await session.execute(query)
            return result.scalars().all()

    @db_operation("reserve_external_cdp_session")
    async def reserve_external_cdp_session(
        self, organization_id: str, timeout_minutes: int, *, max_open: int, max_attempts_per_minute: int
    ) -> PersistentBrowserSession | None:
        """Take a registration slot before its probe runs, or return None when the org is at either limit. The row
        holds no address until the probe succeeds, and it stays behind as the record of the attempt."""
        model = PersistentBrowserSessionModel
        async with self.Session() as session:
            await _take_advisory_xact_lock(session, f"external_cdp_registration:{organization_id}")
            # A reservation still without an address past its probe's longest run was left by a cancelled or killed
            # process; nothing else would ever close it, and open it would hold a slot forever.
            await session.execute(
                update(model)
                .where(
                    model.organization_id == organization_id,
                    model.browser_vendor == EXTERNAL_CDP_BROWSER_VENDOR,
                    model.upstream_cdp_url.is_(None),
                    model.completed_at.is_(None),
                    model.created_at < naive_utc_now() - _ABANDONED_RESERVATION_AGE,
                )
                .values(status=PersistentBrowserSessionStatus.failed.value, completed_at=naive_utc_now())
            )
            open_count, recent_count = (
                await session.execute(
                    select(
                        func.count().filter(model.completed_at.is_(None)),
                        func.count().filter(model.created_at >= naive_utc_now() - timedelta(minutes=1)),
                    ).where(
                        model.organization_id == organization_id,
                        model.browser_vendor == EXTERNAL_CDP_BROWSER_VENDOR,
                        model.deleted_at.is_(None),
                    )
                )
            ).one()
            if open_count >= max_open or recent_count >= max_attempts_per_minute:
                return None
            reserved = model(
                organization_id=organization_id,
                status=PersistentBrowserSessionStatus.created.value,
                started_at=naive_utc_now(),
                timeout_minutes=timeout_minutes,
                browser_vendor=EXTERNAL_CDP_BROWSER_VENDOR,
            )
            session.add(reserved)
            await session.commit()
            await session.refresh(reserved)
            return self._session_from_row(reserved)
