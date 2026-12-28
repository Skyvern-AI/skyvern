"""Database operations for workflow schedules."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import and_, exists, func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from skyvern.forge import app
from skyvern.forge.sdk.db._error_handling import db_operation, register_passthrough_exception
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.exceptions import ScheduleLimitExceededError
from skyvern.forge.sdk.db.models import WorkflowModel, WorkflowRunModel, WorkflowScheduleModel
from skyvern.forge.sdk.db.utils import convert_to_workflow_schedule
from skyvern.forge.sdk.schemas.workflow_schedules import (
    OneTimeDispatchStatus,
    OrganizationScheduleItem,
    WorkflowSchedule,
)
from skyvern.forge.sdk.services.request_principal import get_request_principal, key_requester_id, trigger_owner_id
from skyvern.forge.sdk.workflow.schedules import as_utc, compute_next_run

if TYPE_CHECKING:
    from skyvern.forge.sdk.db.base_alchemy_db import _SessionFactory

from skyvern.forge.sdk.db._sentinels import _UNSET, _Unset

LOG = structlog.get_logger()

register_passthrough_exception(ScheduleLimitExceededError)


def _naive_utc(value: datetime | None) -> datetime | None:
    return as_utc(value).replace(tzinfo=None) if value is not None else None


# What an edit writes, less `enabled`: pause and resume change it too without replacing the edit.
_EDITED_SCHEDULE_FIELDS = {
    "backend_schedule_id",
    "cron_expression",
    "description",
    "first_fire_at",
    "interval_seconds",
    "name",
    "parameters",
    "pause_on_credits_exhausted",
    "run_at",
    "timezone",
}


def _initial_dispatch_status(run_at: datetime | None) -> OneTimeDispatchStatus | None:
    return OneTimeDispatchStatus.pending if run_at is not None else None


_NOT_TERMINAL_ONE_TIME = or_(
    WorkflowScheduleModel.run_at.is_(None),
    WorkflowScheduleModel.dispatch_status == OneTimeDispatchStatus.pending,
)


def _adopt_schedule(workflow_schedule: WorkflowScheduleModel, organization_id: str) -> None:
    # A schedule runs as whoever last edited it, so an edit cannot borrow the previous owner's folder access.
    principal = get_request_principal()
    if principal is None:
        # Background writes (no request) keep the owner.
        return
    # An unidentified editor clears it instead, so the next run fails closed in restricted folders.
    workflow_schedule.created_by = trigger_owner_id(principal, organization_id)
    workflow_schedule.requested_by = key_requester_id(principal, organization_id)


class ScheduleDesktopTargetChanged(Exception):
    """The row's desktop machine is no longer the one the caller authorized against."""


class SchedulesRepository(BaseRepository):
    """Database operations for workflow schedules."""

    def __init__(
        self,
        session_factory: _SessionFactory,
        debug_enabled: bool = False,
        is_retryable_error_fn: Callable[[SQLAlchemyError], bool] | None = None,
        sqlite_schedule_lock: asyncio.Lock | None = None,
    ) -> None:
        super().__init__(session_factory, debug_enabled, is_retryable_error_fn)
        self._sqlite_schedule_lock = sqlite_schedule_lock

    @db_operation("create_workflow_schedule")
    async def create_workflow_schedule(
        self,
        organization_id: str,
        workflow_permanent_id: str,
        cron_expression: str | None,
        timezone: str,
        enabled: bool,
        parameters: dict[str, Any] | None = None,
        backend_schedule_id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        interval_seconds: int | None = None,
        first_fire_at: datetime | None = None,
        run_at: datetime | None = None,
        pause_on_credits_exhausted: bool = False,
    ) -> WorkflowSchedule:
        async with self.Session() as session:
            workflow_schedule = WorkflowScheduleModel(
                organization_id=organization_id,
                workflow_permanent_id=workflow_permanent_id,
                cron_expression=cron_expression,
                interval_seconds=interval_seconds,
                first_fire_at=_naive_utc(first_fire_at),
                run_at=_naive_utc(run_at),
                dispatch_status=_initial_dispatch_status(run_at),
                timezone=timezone,
                enabled=enabled,
                parameters=parameters,
                backend_schedule_id=backend_schedule_id,
                name=name,
                description=description,
                created_by=trigger_owner_id(get_request_principal(), organization_id),
                requested_by=key_requester_id(get_request_principal(), organization_id),
                pause_on_credits_exhausted=pause_on_credits_exhausted,
            )
            session.add(workflow_schedule)
            await session.commit()
            await session.refresh(workflow_schedule)
            return convert_to_workflow_schedule(workflow_schedule, self.debug_enabled)

    @db_operation("create_workflow_schedule_with_limit")
    async def create_workflow_schedule_with_limit(
        self,
        organization_id: str,
        workflow_permanent_id: str,
        max_schedules: int | None,
        cron_expression: str | None,
        timezone: str,
        enabled: bool,
        parameters: dict[str, Any] | None = None,
        name: str | None = None,
        description: str | None = None,
        interval_seconds: int | None = None,
        first_fire_at: datetime | None = None,
        run_at: datetime | None = None,
        desktop_machine_id: str | None = None,
        pause_on_credits_exhausted: bool = False,
    ) -> WorkflowSchedule:
        """Create a schedule atomically with org-wide limit enforcement.

        On PostgreSQL, uses an advisory lock keyed on the organization to
        serialize concurrent creates within the org, preventing TOCTOU races on
        the org-wide schedule count.

        On SQLite, uses an asyncio.Lock (set on AgentDB.__init__) since SQLite
        is single-writer and has no advisory lock support.

        Raises ScheduleLimitExceededError if count >= max_schedules.
        """
        # SQLite: serialize via Python lock (no advisory locks available).
        # The lock is held across the count-check + insert to prevent TOCTOU.
        if self._sqlite_schedule_lock is not None:
            async with self._sqlite_schedule_lock:
                return await self._create_schedule_with_limit_inner(
                    organization_id,
                    workflow_permanent_id,
                    max_schedules,
                    cron_expression,
                    timezone,
                    enabled,
                    parameters,
                    name,
                    description,
                    interval_seconds,
                    first_fire_at,
                    run_at,
                    desktop_machine_id,
                    pause_on_credits_exhausted,
                    use_advisory_lock=False,
                )
        return await self._create_schedule_with_limit_inner(
            organization_id,
            workflow_permanent_id,
            max_schedules,
            cron_expression,
            timezone,
            enabled,
            parameters,
            name,
            description,
            interval_seconds,
            first_fire_at,
            run_at,
            desktop_machine_id,
            pause_on_credits_exhausted,
            use_advisory_lock=True,
        )

    # Intentionally not decorated with @db_operation — errors are caught by the
    # outer create_workflow_schedule_with_limit which owns the operation name.
    async def _create_schedule_with_limit_inner(
        self,
        organization_id: str,
        workflow_permanent_id: str,
        max_schedules: int | None,
        cron_expression: str | None,
        timezone: str,
        enabled: bool,
        parameters: dict[str, Any] | None,
        name: str | None,
        description: str | None,
        interval_seconds: int | None,
        first_fire_at: datetime | None,
        run_at: datetime | None,
        desktop_machine_id: str | None,
        pause_on_credits_exhausted: bool,
        *,
        use_advisory_lock: bool,
    ) -> WorkflowSchedule:
        async with self.Session() as session:
            if use_advisory_lock:
                lock_key = f"schedule:{organization_id}"
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": lock_key},
                )

            count = (
                await session.execute(
                    select(func.count()).where(
                        WorkflowScheduleModel.organization_id == organization_id,
                        WorkflowScheduleModel.deleted_at.is_(None),
                        _NOT_TERMINAL_ONE_TIME,
                    )
                )
            ).scalar_one()

            if max_schedules is not None and count >= max_schedules:
                raise ScheduleLimitExceededError(
                    organization_id=organization_id,
                    current_count=count,
                    max_allowed=max_schedules,
                )

            workflow_schedule = WorkflowScheduleModel(
                organization_id=organization_id,
                workflow_permanent_id=workflow_permanent_id,
                cron_expression=cron_expression,
                interval_seconds=interval_seconds,
                first_fire_at=_naive_utc(first_fire_at),
                run_at=_naive_utc(run_at),
                dispatch_status=_initial_dispatch_status(run_at),
                timezone=timezone,
                enabled=enabled,
                parameters=parameters,
                name=name,
                description=description,
                created_by=trigger_owner_id(get_request_principal(), organization_id),
                requested_by=key_requester_id(get_request_principal(), organization_id),
                desktop_machine_id=desktop_machine_id,
                pause_on_credits_exhausted=pause_on_credits_exhausted,
            )
            session.add(workflow_schedule)
            await session.commit()
            await session.refresh(workflow_schedule)
            return convert_to_workflow_schedule(workflow_schedule, self.debug_enabled)

    @db_operation("set_backend_schedule_id")
    async def set_backend_schedule_id(
        self,
        workflow_schedule_id: str,
        organization_id: str,
        backend_schedule_id: str,
    ) -> WorkflowSchedule | None:
        async with self.Session() as session:
            workflow_schedule = (
                await session.scalars(
                    select(WorkflowScheduleModel).filter_by(
                        workflow_schedule_id=workflow_schedule_id,
                        organization_id=organization_id,
                        deleted_at=None,
                    )
                )
            ).first()

            if not workflow_schedule:
                return None

            workflow_schedule.backend_schedule_id = backend_schedule_id
            workflow_schedule.modified_at = naive_utc_now()
            await session.commit()
            await session.refresh(workflow_schedule)
            return convert_to_workflow_schedule(workflow_schedule, self.debug_enabled)

    @db_operation("update_workflow_schedule")
    async def update_workflow_schedule(
        self,
        workflow_schedule_id: str,
        organization_id: str,
        cron_expression: str | None,
        timezone: str,
        enabled: bool | _Unset = _UNSET,
        parameters: dict[str, Any] | None = None,
        backend_schedule_id: str | None | _Unset = _UNSET,
        name: str | None | _Unset = _UNSET,
        description: str | None | _Unset = _UNSET,
        interval_seconds: int | None | _Unset = _UNSET,
        first_fire_at: datetime | None | _Unset = _UNSET,
        run_at: datetime | None | _Unset = _UNSET,
        desktop_machine_id: str | None | _Unset = _UNSET,
        pause_on_credits_exhausted: bool | _Unset = _UNSET,
        only_if_unchanged_from: WorkflowSchedule | None = None,
        expected_desktop_machine_id: str | None | _Unset = _UNSET,
    ) -> WorkflowSchedule | None:
        """Returns None when the row is gone, a one-time row is no longer pending, or the row's edited values no
        longer match only_if_unchanged_from."""
        async with self.Session() as session:
            workflow_schedule = (
                await session.scalars(
                    select(WorkflowScheduleModel)
                    .filter_by(
                        workflow_schedule_id=workflow_schedule_id,
                        organization_id=organization_id,
                        deleted_at=None,
                    )
                    .where(_NOT_TERMINAL_ONE_TIME)
                    .with_for_update()
                )
            ).first()

            if not workflow_schedule:
                return None
            if only_if_unchanged_from is not None and (
                convert_to_workflow_schedule(workflow_schedule).model_dump(include=_EDITED_SCHEDULE_FIELDS)
                != only_if_unchanged_from.model_dump(include=_EDITED_SCHEDULE_FIELDS)
                # Excluded from model_dump, so compared on its own.
                or workflow_schedule.desktop_machine_id != only_if_unchanged_from.desktop_machine_id
            ):
                return None
            if (
                expected_desktop_machine_id is not _UNSET
                and workflow_schedule.desktop_machine_id != expected_desktop_machine_id
            ):
                raise ScheduleDesktopTargetChanged()

            _adopt_schedule(workflow_schedule, organization_id)
            workflow_schedule.cron_expression = cron_expression
            if interval_seconds is not _UNSET:
                workflow_schedule.interval_seconds = interval_seconds
            if first_fire_at is not _UNSET:
                workflow_schedule.first_fire_at = _naive_utc(first_fire_at)
            if run_at is not _UNSET:
                workflow_schedule.run_at = _naive_utc(run_at)
            workflow_schedule.timezone = timezone
            if enabled is not _UNSET:
                workflow_schedule.enabled = enabled
            workflow_schedule.parameters = parameters
            if backend_schedule_id is not _UNSET:
                workflow_schedule.backend_schedule_id = backend_schedule_id
            if name is not _UNSET:
                workflow_schedule.name = name
            if description is not _UNSET:
                workflow_schedule.description = description
            if desktop_machine_id is not _UNSET:
                workflow_schedule.desktop_machine_id = desktop_machine_id
            if pause_on_credits_exhausted is not _UNSET:
                workflow_schedule.pause_on_credits_exhausted = pause_on_credits_exhausted
            workflow_schedule.modified_at = naive_utc_now()
            await session.commit()
            await session.refresh(workflow_schedule)
            return convert_to_workflow_schedule(workflow_schedule, self.debug_enabled)

    @db_operation("get_workflow_schedule_by_id")
    async def get_workflow_schedule_by_id(
        self,
        workflow_schedule_id: str,
        organization_id: str,
        include_deleted: bool = False,
    ) -> WorkflowSchedule | None:
        query = select(WorkflowScheduleModel).filter_by(
            workflow_schedule_id=workflow_schedule_id,
            organization_id=organization_id,
        )
        if not include_deleted:
            query = query.filter_by(deleted_at=None)
        async with self.Session() as session:
            workflow_schedule = (await session.scalars(query)).first()
            if not workflow_schedule:
                return None
            return convert_to_workflow_schedule(workflow_schedule, self.debug_enabled)

    @db_operation("get_workflow_schedules")
    async def get_workflow_schedules(
        self,
        workflow_permanent_id: str,
        organization_id: str,
    ) -> list[WorkflowSchedule]:
        async with self.Session() as session:
            rows = (
                await session.scalars(
                    select(WorkflowScheduleModel).filter_by(
                        workflow_permanent_id=workflow_permanent_id,
                        organization_id=organization_id,
                        deleted_at=None,
                    )
                )
            ).all()
            return [convert_to_workflow_schedule(r, self.debug_enabled) for r in rows]

    @db_operation("get_all_enabled_schedules")
    async def get_all_enabled_schedules(
        self,
        organization_id: str | None = None,
    ) -> list[WorkflowSchedule]:
        """Fetch all enabled, non-deleted schedules, optionally filtered by org."""
        async with self.Session() as session:
            # A fired one-time row with no run crashed between its claim and the run insert, so it is re-admitted.
            claimed_without_run = and_(
                WorkflowScheduleModel.dispatch_status == OneTimeDispatchStatus.fired,
                ~exists().where(WorkflowRunModel.workflow_run_id == WorkflowScheduleModel.workflow_run_id),
            )
            stmt = select(WorkflowScheduleModel).where(
                WorkflowScheduleModel.enabled.is_(True),
                WorkflowScheduleModel.deleted_at.is_(None),
                or_(_NOT_TERMINAL_ONE_TIME, claimed_without_run),
            )
            if organization_id:
                stmt = stmt.where(WorkflowScheduleModel.organization_id == organization_id)
            rows = (await session.scalars(stmt)).all()
            return [convert_to_workflow_schedule(r, self.debug_enabled) for r in rows]

    @db_operation("get_all_schedules")
    async def get_all_schedules(
        self,
        organization_id: str | None = None,
    ) -> list[WorkflowSchedule]:
        """Fetch all non-deleted schedules — including disabled/paused ones — optionally filtered by org.

        Unlike get_all_enabled_schedules, this does not filter on `enabled`, because a generation
        migration must re-point every persisted Temporal schedule (paused schedules included) while
        preserving their paused state.
        """
        async with self.Session() as session:
            stmt = select(WorkflowScheduleModel).where(
                WorkflowScheduleModel.deleted_at.is_(None), _NOT_TERMINAL_ONE_TIME
            )
            if organization_id:
                stmt = stmt.where(WorkflowScheduleModel.organization_id == organization_id)
            rows = (await session.scalars(stmt)).all()
            return [convert_to_workflow_schedule(r, self.debug_enabled) for r in rows]

    @db_operation("has_schedule_fired_since")
    async def has_schedule_fired_since(
        self,
        workflow_schedule_id: str,
        since: datetime,
    ) -> bool:
        """Check if a workflow_run exists for the given schedule since a timestamp."""
        async with self.Session() as session:
            row = (
                await session.execute(
                    select(
                        exists().where(
                            WorkflowRunModel.workflow_schedule_id == workflow_schedule_id,
                            WorkflowRunModel.created_at >= since,
                        )
                    )
                )
            ).scalar()
            return bool(row)

    @db_operation("claim_one_time_dispatch")
    async def claim_one_time_dispatch(
        self,
        workflow_schedule_id: str,
        organization_id: str,
        workflow_run_id: str,
        fire_at: datetime,
    ) -> WorkflowSchedule | None:
        """Commit the pending row whose run_at equals this fire to one run id; a retry of that id re-enters.
        None means the row was edited, canceled, deleted or claimed by another run, so the fire must not start one."""
        async with self.Session() as session:
            claimed = (
                await session.scalars(
                    update(WorkflowScheduleModel)
                    .where(
                        WorkflowScheduleModel.workflow_schedule_id == workflow_schedule_id,
                        WorkflowScheduleModel.organization_id == organization_id,
                        WorkflowScheduleModel.deleted_at.is_(None),
                        WorkflowScheduleModel.dispatch_status == OneTimeDispatchStatus.pending,
                        WorkflowScheduleModel.run_at == _naive_utc(fire_at),
                    )
                    .values(
                        dispatch_status=OneTimeDispatchStatus.fired,
                        workflow_run_id=workflow_run_id,
                        modified_at=naive_utc_now(),
                    )
                    .returning(WorkflowScheduleModel)
                )
            ).first()
            if claimed is not None:
                result = convert_to_workflow_schedule(claimed, self.debug_enabled)
                await session.commit()
                return result
            existing = (
                await session.scalars(
                    select(WorkflowScheduleModel).filter_by(
                        workflow_schedule_id=workflow_schedule_id,
                        organization_id=organization_id,
                        workflow_run_id=workflow_run_id,
                        deleted_at=None,
                    )
                )
            ).first()
            if existing is None or existing.dispatch_status not in (
                OneTimeDispatchStatus.fired,
                OneTimeDispatchStatus.failed,
            ):
                return None
            return convert_to_workflow_schedule(existing, self.debug_enabled)

    @db_operation("finish_one_time_dispatch")
    async def finish_one_time_dispatch(
        self,
        workflow_schedule_id: str,
        organization_id: str,
        workflow_run_id: str,
        dispatch_status: OneTimeDispatchStatus,
    ) -> None:
        async with self.Session() as session:
            await session.execute(
                update(WorkflowScheduleModel)
                .where(
                    WorkflowScheduleModel.workflow_schedule_id == workflow_schedule_id,
                    WorkflowScheduleModel.organization_id == organization_id,
                    WorkflowScheduleModel.workflow_run_id == workflow_run_id,
                    WorkflowScheduleModel.dispatch_status.in_(
                        [OneTimeDispatchStatus.fired, OneTimeDispatchStatus.failed]
                    ),
                )
                .values(dispatch_status=dispatch_status, modified_at=naive_utc_now())
            )
            await session.commit()

    @db_operation("list_overdue_pending_one_time_schedules")
    async def list_overdue_pending_one_time_schedules(
        self, due_before: datetime, limit: int = 100
    ) -> list[WorkflowSchedule]:
        async with self.Session() as session:
            rows = (
                await session.scalars(
                    select(WorkflowScheduleModel)
                    .where(
                        WorkflowScheduleModel.deleted_at.is_(None),
                        WorkflowScheduleModel.dispatch_status == OneTimeDispatchStatus.pending,
                        WorkflowScheduleModel.run_at <= _naive_utc(due_before),
                    )
                    .order_by(WorkflowScheduleModel.run_at)
                    .limit(limit)
                )
            ).all()
            return [convert_to_workflow_schedule(row, self.debug_enabled) for row in rows]

    @db_operation("fail_pending_one_time_dispatch")
    async def fail_pending_one_time_dispatch(
        self,
        workflow_schedule_id: str,
        organization_id: str,
        run_at: datetime,
    ) -> bool:
        """False when the row was edited, canceled, deleted or claimed since it was read."""
        async with self.Session() as session:
            result = await session.execute(
                update(WorkflowScheduleModel)
                .where(
                    WorkflowScheduleModel.workflow_schedule_id == workflow_schedule_id,
                    WorkflowScheduleModel.organization_id == organization_id,
                    WorkflowScheduleModel.deleted_at.is_(None),
                    WorkflowScheduleModel.dispatch_status == OneTimeDispatchStatus.pending,
                    WorkflowScheduleModel.run_at == _naive_utc(run_at),
                )
                .values(dispatch_status=OneTimeDispatchStatus.failed, modified_at=naive_utc_now())
            )
            await session.commit()
            return result.rowcount == 1

    @db_operation("cancel_one_time_schedule")
    async def cancel_one_time_schedule(
        self,
        workflow_schedule_id: str,
        organization_id: str,
    ) -> WorkflowSchedule | None:
        """Returns None when the row is gone or no longer pending."""
        async with self.Session() as session:
            canceled = (
                await session.scalars(
                    update(WorkflowScheduleModel)
                    .where(
                        WorkflowScheduleModel.workflow_schedule_id == workflow_schedule_id,
                        WorkflowScheduleModel.organization_id == organization_id,
                        WorkflowScheduleModel.deleted_at.is_(None),
                        WorkflowScheduleModel.dispatch_status == OneTimeDispatchStatus.pending,
                    )
                    .values(dispatch_status=OneTimeDispatchStatus.canceled, modified_at=naive_utc_now())
                    .returning(WorkflowScheduleModel)
                )
            ).first()
            if canceled is None:
                return None
            result = convert_to_workflow_schedule(canceled, self.debug_enabled)
            await session.commit()
            return result

    @db_operation("update_workflow_schedule_enabled")
    async def update_workflow_schedule_enabled(
        self,
        workflow_schedule_id: str,
        organization_id: str,
        enabled: bool,
        expected_desktop_machine_id: str | None | _Unset = _UNSET,
    ) -> WorkflowSchedule | None:
        async with self.Session() as session:
            workflow_schedule = (
                await session.scalars(
                    select(WorkflowScheduleModel)
                    .filter_by(
                        workflow_schedule_id=workflow_schedule_id,
                        organization_id=organization_id,
                        deleted_at=None,
                    )
                    .with_for_update()
                )
            ).first()
            if not workflow_schedule:
                return None
            if (
                expected_desktop_machine_id is not _UNSET
                and workflow_schedule.desktop_machine_id != expected_desktop_machine_id
            ):
                raise ScheduleDesktopTargetChanged()
            _adopt_schedule(workflow_schedule, organization_id)
            workflow_schedule.enabled = enabled
            workflow_schedule.modified_at = naive_utc_now()
            await session.commit()
            await session.refresh(workflow_schedule)
            return convert_to_workflow_schedule(workflow_schedule, self.debug_enabled)

    @db_operation("pause_schedule_on_credits_exhausted")
    async def pause_schedule_on_credits_exhausted(
        self, workflow_schedule_id: str, organization_id: str, refused_run_created_at: datetime
    ) -> WorkflowSchedule | None:
        """None when the schedule is gone, one-time, already paused, not opted in, or was edited or resumed after the
        refused run was created."""
        async with self.Session() as session:
            paused = (
                await session.scalars(
                    update(WorkflowScheduleModel)
                    .where(
                        WorkflowScheduleModel.workflow_schedule_id == workflow_schedule_id,
                        WorkflowScheduleModel.organization_id == organization_id,
                        WorkflowScheduleModel.deleted_at.is_(None),
                        WorkflowScheduleModel.run_at.is_(None),
                        WorkflowScheduleModel.enabled.is_(True),
                        WorkflowScheduleModel.pause_on_credits_exhausted.is_(True),
                        WorkflowScheduleModel.modified_at <= to_naive_utc(refused_run_created_at),
                    )
                    .values(enabled=False, modified_at=naive_utc_now())
                    .returning(WorkflowScheduleModel)
                )
            ).first()
            if paused is None:
                return None
            result = convert_to_workflow_schedule(paused, self.debug_enabled)
            await session.commit()
            return result

    @db_operation("delete_workflow_schedule")
    async def delete_workflow_schedule(
        self,
        workflow_schedule_id: str,
        organization_id: str,
    ) -> WorkflowSchedule | None:
        async with self.Session() as session:
            workflow_schedule = (
                await session.scalars(
                    select(WorkflowScheduleModel).filter_by(
                        workflow_schedule_id=workflow_schedule_id,
                        organization_id=organization_id,
                        deleted_at=None,
                    )
                )
            ).first()
            if not workflow_schedule:
                return None

            workflow_schedule.deleted_at = datetime.now(UTC)
            workflow_schedule.modified_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(workflow_schedule)
            return convert_to_workflow_schedule(workflow_schedule, self.debug_enabled)

    @db_operation("list_organization_schedules")
    async def list_organization_schedules(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        enabled_filter: bool | None = None,
        search: str | None = None,
    ) -> tuple[list[OrganizationScheduleItem], int]:
        """
        List all schedules for an organization, joined with workflow titles.
        Returns (schedules, total_count).
        """
        if page < 1:
            raise ValueError(f"Page must be greater than 0, got {page}")
        principal = get_request_principal()
        accessible_folder_ids = await app.AGENT_FUNCTION.accessible_workflow_folder_ids(principal)
        scoped_folder_ceiling = (
            principal is not None and principal.api_key_access_mode == "scoped" and principal.api_key_reach == "folders"
        )
        db_page = page - 1
        async with self.Session() as session:
            # Subquery to get the latest version title per workflow_permanent_id
            latest_version_sq = (
                select(
                    WorkflowModel.workflow_permanent_id,
                    func.max(WorkflowModel.version).label("max_version"),
                )
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .group_by(WorkflowModel.workflow_permanent_id)
                .subquery()
            )

            workflow_title_sq = (
                select(
                    WorkflowModel.workflow_permanent_id,
                    WorkflowModel.title,
                )
                .join(
                    latest_version_sq,
                    (WorkflowModel.workflow_permanent_id == latest_version_sq.c.workflow_permanent_id)
                    & (WorkflowModel.version == latest_version_sq.c.max_version),
                )
                .subquery()
            )
            current_folder_id = (
                select(WorkflowModel.folder_id)
                .where(
                    WorkflowModel.organization_id == organization_id,
                    WorkflowModel.workflow_permanent_id == WorkflowScheduleModel.workflow_permanent_id,
                    WorkflowModel.deleted_at.is_(None),
                )
                .order_by(WorkflowModel.version.desc())
                .limit(1)
                .correlate(WorkflowScheduleModel)
                .scalar_subquery()
            )

            # Base query: schedules joined with workflow titles
            base_filter = (
                select(WorkflowScheduleModel, workflow_title_sq.c.title.label("workflow_title"))
                .outerjoin(
                    workflow_title_sq,
                    WorkflowScheduleModel.workflow_permanent_id == workflow_title_sq.c.workflow_permanent_id,
                )
                .where(WorkflowScheduleModel.organization_id == organization_id)
                .where(WorkflowScheduleModel.deleted_at.is_(None))
            )
            if accessible_folder_ids is not None:
                folder_filter = current_folder_id.in_(accessible_folder_ids)
                if not scoped_folder_ceiling:
                    folder_filter = or_(current_folder_id.is_(None), folder_filter)
                base_filter = base_filter.where(
                    workflow_title_sq.c.workflow_permanent_id.is_not(None),
                    folder_filter,
                )

            if enabled_filter is not None:
                base_filter = base_filter.where(WorkflowScheduleModel.enabled == enabled_filter, _NOT_TERMINAL_ONE_TIME)

            if search:
                base_filter = base_filter.where(
                    or_(
                        workflow_title_sq.c.title.icontains(search, autoescape=True),
                        WorkflowScheduleModel.name.icontains(search, autoescape=True),
                    )
                )

            # Count query
            count_query = select(func.count()).select_from(base_filter.subquery())
            total_count = (await session.execute(count_query)).scalar_one()

            # Data query with pagination
            data_query = (
                base_filter.order_by(WorkflowScheduleModel.created_at.desc())
                .limit(page_size)
                .offset(db_page * page_size)
            )
            rows = (await session.execute(data_query)).all()

            # Materialize row data while session is open
            raw_schedules = []
            for row in rows:
                schedule_model = row[0]
                raw_schedules.append(
                    (
                        schedule_model.workflow_schedule_id,
                        schedule_model.organization_id,
                        schedule_model.workflow_permanent_id,
                        row[1] or "Untitled Workflow",
                        schedule_model.cron_expression,
                        schedule_model.interval_seconds,
                        schedule_model.first_fire_at,
                        schedule_model.run_at,
                        schedule_model.dispatch_status,
                        schedule_model.workflow_run_id,
                        schedule_model.timezone,
                        schedule_model.enabled,
                        schedule_model.parameters,
                        schedule_model.name,
                        schedule_model.description,
                        schedule_model.created_at,
                        schedule_model.modified_at,
                    )
                )

        # Compute next_run outside session scope (pure CPU, no DB needed)
        schedules: list[OrganizationScheduleItem] = []
        for (
            ws_id,
            org_id,
            wpid,
            title,
            cron_expr,
            interval_seconds,
            first_fire_at,
            run_at,
            dispatch_status,
            workflow_run_id,
            tz,
            enabled,
            params,
            name,
            description,
            created,
            modified,
        ) in raw_schedules:
            next_run = None
            if run_at is not None:
                next_run = as_utc(run_at) if dispatch_status == OneTimeDispatchStatus.pending else None
            elif enabled:
                try:
                    next_run = compute_next_run(
                        cron_expr, tz, interval_seconds=interval_seconds, first_fire_at=first_fire_at
                    )
                except Exception:
                    LOG.warning(
                        "Failed to compute next_run for schedule",
                        workflow_schedule_id=ws_id,
                        exc_info=True,
                    )

            schedules.append(
                OrganizationScheduleItem(
                    workflow_schedule_id=ws_id,
                    organization_id=org_id,
                    workflow_permanent_id=wpid,
                    workflow_title=title,
                    cron_expression=cron_expr,
                    interval_seconds=interval_seconds,
                    first_fire_at=first_fire_at,
                    run_at=run_at,
                    dispatch_status=dispatch_status,
                    workflow_run_id=workflow_run_id,
                    timezone=tz,
                    enabled=enabled,
                    parameters=params,
                    name=name,
                    description=description,
                    next_run=next_run,
                    created_at=created,
                    modified_at=modified,
                )
            )

        return schedules, total_count

    @db_operation("soft_delete_orphaned_schedules")
    async def soft_delete_orphaned_schedules(self, limit: int = 500) -> list[tuple[str, str, str | None]]:
        """Soft-delete orphaned schedules; returns (schedule id, workflow permanent id, backend schedule id).

        Uses a single UPDATE ... RETURNING statement so orphan detection and
        soft-deletion happen atomically in one DB round-trip.
        """
        async with self.Session() as session:
            active_workflow_exists = (
                select(WorkflowModel.workflow_permanent_id)
                .where(WorkflowModel.workflow_permanent_id == WorkflowScheduleModel.workflow_permanent_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .correlate(WorkflowScheduleModel)
                .exists()
            )
            orphaned_schedules = (
                select(
                    WorkflowScheduleModel.workflow_schedule_id.label("workflow_schedule_id"),
                    WorkflowScheduleModel.workflow_permanent_id.label("workflow_permanent_id"),
                )
                .where(WorkflowScheduleModel.deleted_at.is_(None))
                .where(~active_workflow_exists)
                .limit(limit)
                .cte("orphaned_schedules")
            )
            update_query = (
                update(WorkflowScheduleModel)
                .where(
                    WorkflowScheduleModel.workflow_schedule_id.in_(select(orphaned_schedules.c.workflow_schedule_id))
                )
                .where(WorkflowScheduleModel.deleted_at.is_(None))
                .values(deleted_at=datetime.now(UTC))
                .returning(
                    WorkflowScheduleModel.workflow_schedule_id,
                    WorkflowScheduleModel.workflow_permanent_id,
                    WorkflowScheduleModel.backend_schedule_id,
                )
            )
            result = await session.execute(update_query)
            await session.commit()
            return [(row[0], row[1], row[2]) for row in result.all()]

    @db_operation("list_deleted_schedules_with_backend_schedules")
    async def list_deleted_schedules_with_backend_schedules(self, limit: int = 500) -> list[tuple[str, str]]:
        """(schedule id, backend schedule id) of soft-deleted rows whose backend schedule is not yet known gone."""
        async with self.Session() as session:
            rows = await session.execute(
                select(WorkflowScheduleModel.workflow_schedule_id, WorkflowScheduleModel.backend_schedule_id)
                .where(
                    WorkflowScheduleModel.deleted_at.is_not(None),
                    WorkflowScheduleModel.backend_schedule_id.is_not(None),
                )
                .order_by(WorkflowScheduleModel.deleted_at)
                .limit(limit)
            )
            return [(row[0], row[1]) for row in rows.all()]

    @db_operation("get_live_backend_schedule_ids")
    async def get_live_backend_schedule_ids(self, backend_schedule_ids: list[str]) -> set[str]:
        if not backend_schedule_ids:
            return set()
        async with self.Session() as session:
            rows = await session.scalars(
                select(WorkflowScheduleModel.backend_schedule_id).where(
                    WorkflowScheduleModel.deleted_at.is_(None),
                    WorkflowScheduleModel.backend_schedule_id.in_(backend_schedule_ids),
                )
            )
            return {backend_id for backend_id in rows.all() if backend_id}

    @db_operation("clear_deleted_schedule_backend_ids")
    async def clear_deleted_schedule_backend_ids(self, workflow_schedule_ids: list[str]) -> None:
        """Record that these soft-deleted rows' backend schedules are gone, so the sweep stops retrying them."""
        if not workflow_schedule_ids:
            return
        async with self.Session() as session:
            await session.execute(
                update(WorkflowScheduleModel)
                .where(
                    WorkflowScheduleModel.workflow_schedule_id.in_(workflow_schedule_ids),
                    WorkflowScheduleModel.deleted_at.is_not(None),
                )
                .values({WorkflowScheduleModel.backend_schedule_id: None})
            )
            await session.commit()
