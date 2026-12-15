"""Local OSS workflow scheduler.

Cloud registers schedules with Temporal. OSS runs this lightweight scanner in
the API process and launches due workflow runs directly through the shared
workflow service.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import structlog
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from skyvern.config import settings
from skyvern.exceptions import ScheduledDesktopTargetUnavailable
from skyvern.forge import app
from skyvern.forge.sdk.api.llm.custom_llm_registry import prepare_org_llm_runtime
from skyvern.forge.sdk.db._sentinels import _UNSET
from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
from skyvern.forge.sdk.db.repositories.schedules import ScheduleDesktopTargetChanged
from skyvern.forge.sdk.schemas.workflow_schedules import OneTimeDispatchStatus, WorkflowSchedule
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRequestBody, WorkflowRun
from skyvern.forge.sdk.workflow.retry_policy import fail_run_without_attempt_row, queue_initial_attempt
from skyvern.forge.sdk.workflow.schedules import as_utc, compute_previous_fire_time
from skyvern.services.workflow_service import prepare_workflow
from skyvern.utils.files import initialize_skyvern_state_file

LOG = structlog.get_logger(__name__)

FireKey = tuple[str, datetime]


@dataclass(frozen=True)
class DueWorkflowSchedule:
    schedule: WorkflowSchedule
    previous_fire_time: datetime


def build_scheduled_workflow_run_id(workflow_schedule_id: str, fire_time: datetime) -> str:
    normalized_fire_time = as_utc(fire_time)
    digest = hashlib.sha256(f"{workflow_schedule_id}:{normalized_fire_time.isoformat()}".encode()).hexdigest()[:32]
    return f"wr_sched_{digest}"


def previous_fire_time_since_edit(schedule: WorkflowSchedule) -> datetime | None:
    """Return the most recent fire time, or None when it precedes the last edit; missed ticks are never backfilled."""
    previous_fire_time = compute_previous_fire_time(
        schedule.cron_expression,
        schedule.timezone,
        interval_seconds=schedule.interval_seconds,
        first_fire_at=schedule.first_fire_at,
    )
    if previous_fire_time is None or previous_fire_time < as_utc(schedule.modified_at):
        return None
    return previous_fire_time


def due_fire_time(schedule: WorkflowSchedule) -> datetime | None:
    """A one-time schedule is due from run_at on, however late; recurring ones follow previous_fire_time_since_edit."""
    if schedule.run_at is not None:
        return schedule.run_at if schedule.run_at <= datetime.now(UTC) else None
    return previous_fire_time_since_edit(schedule)


async def claim_schedule_for_dispatch(
    schedule: WorkflowSchedule, workflow_run_id: str, fire_at: datetime
) -> WorkflowSchedule | None:
    """Return the row to dispatch from, or None when the schedule is no longer live and enabled for this fire."""
    if not schedule.is_one_time:
        current = await app.DATABASE.schedules.get_workflow_schedule_by_id(
            schedule.workflow_schedule_id, schedule.organization_id
        )
        if current is None or not current.enabled:
            LOG.info(
                "Skipping scheduled fire; schedule was disabled or deleted after the scan",
                workflow_schedule_id=schedule.workflow_schedule_id,
                organization_id=schedule.organization_id,
                workflow_run_id=workflow_run_id,
            )
            return None
        return current
    return await app.DATABASE.schedules.claim_one_time_dispatch(
        schedule.workflow_schedule_id, schedule.organization_id, workflow_run_id, fire_at
    )


async def _record_one_time_dispatch(claimed: WorkflowSchedule, workflow_run_id: str, *, succeeded: bool) -> None:
    if not claimed.is_one_time:
        return
    dispatch_status = OneTimeDispatchStatus.fired if succeeded else OneTimeDispatchStatus.failed
    if claimed.dispatch_status != dispatch_status:
        await app.DATABASE.schedules.finish_one_time_dispatch(
            claimed.workflow_schedule_id, claimed.organization_id, workflow_run_id, dispatch_status
        )


@asynccontextmanager
async def one_time_dispatch_outcome(claimed: WorkflowSchedule, workflow_run_id: str) -> AsyncIterator[None]:
    """An exception or cancellation marks the claimed dispatch failed; a normal exit, including finding the run already
    created by an earlier attempt of the same run id, marks it fired."""
    try:
        yield
    except (Exception, asyncio.CancelledError):
        await _record_one_time_dispatch(claimed, workflow_run_id, succeeded=False)
        raise
    await _record_one_time_dispatch(claimed, workflow_run_id, succeeded=True)


EMPTY_WORKFLOW_SCHEDULED_RUN_FAILURE_REASON = (
    "This workflow has no blocks, so the scheduled run had nothing to do. Add at least one block to the workflow "
    "and check the schedule before its next fire."
)


RefusedFire = Literal["empty_workflow", "machine_unavailable", "workflow_unfit"]


async def pause_schedule_after_refused_fire(
    schedule: WorkflowSchedule, reason: str, *, refusal: RefusedFire = "empty_workflow"
) -> bool:
    """Pause a recurring schedule whose fire was refused for a state only the customer can fix.

    A refusal that happens before the run exists leaves the schedule firing forever, so this stops the
    fires until the customer resumes it. A backend failure leaves the row disabled because the pause
    outcome is unknown; a later fire retries the pause. A one-time schedule cannot be disabled and has
    no later fire, so it is left to its dispatch outcome.
    """
    if schedule.is_one_time:
        return False
    # ponytail: a re-read narrows, but does not close, the window where a customer fixes and resumes the
    # schedule while this fire is refused; fencing it needs a conditional backend pause.
    current = await app.DATABASE.schedules.get_workflow_schedule_by_id(
        schedule.workflow_schedule_id, schedule.organization_id
    )
    if current is None:
        return False
    if current.enabled and refusal != "empty_workflow" and current.desktop_machine_id != schedule.desktop_machine_id:
        LOG.info(
            "Skipped pausing a schedule after a refused fire; its desktop machine changed",
            workflow_schedule_id=current.workflow_schedule_id,
            organization_id=current.organization_id,
            reason=reason,
        )
        return False
    if current.enabled and refusal != "machine_unavailable":
        workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            current.workflow_permanent_id, organization_id=current.organization_id
        )
        # The workflow may have been fixed since the fire was refused; pausing it then would need a manual resume.
        if (
            workflow is not None
            and workflow.workflow_definition.blocks
            and (refusal == "empty_workflow" or app.AGENT_FUNCTION.desktop_machine_workflow_refusal(workflow) is None)
        ):
            LOG.info(
                "Skipped pausing a schedule after a refused fire; its workflow can run now",
                workflow_schedule_id=current.workflow_schedule_id,
                organization_id=current.organization_id,
                workflow_permanent_id=current.workflow_permanent_id,
                reason=reason,
            )
            return False
    try:
        paused = await app.DATABASE.schedules.update_workflow_schedule_enabled(
            workflow_schedule_id=schedule.workflow_schedule_id,
            organization_id=schedule.organization_id,
            enabled=False,
            expected_desktop_machine_id=_UNSET if refusal == "empty_workflow" else schedule.desktop_machine_id,
        )
    except ScheduleDesktopTargetChanged:
        LOG.info(
            "Skipped pausing a schedule after a refused fire; its desktop machine changed",
            workflow_schedule_id=schedule.workflow_schedule_id,
            organization_id=schedule.organization_id,
            reason=reason,
        )
        return False
    if paused is None:
        return False
    backend_schedule_id = schedule.backend_schedule_id
    try:
        backend_schedule_id = backend_schedule_id or app.AGENT_FUNCTION.build_workflow_schedule_id(
            schedule.workflow_schedule_id
        )
        if backend_schedule_id is None:
            raise RuntimeError("Cannot determine backend schedule ID")
        await app.AGENT_FUNCTION.set_workflow_schedule_enabled(backend_schedule_id, False)
    except Exception:
        LOG.warning(
            "Could not confirm the execution backend schedule pause after a refused fire",
            workflow_schedule_id=schedule.workflow_schedule_id,
            organization_id=schedule.organization_id,
            backend_schedule_id=backend_schedule_id,
            exc_info=True,
        )
        return False
    LOG.warning(
        "Paused a workflow schedule after a refused fire",
        workflow_schedule_id=schedule.workflow_schedule_id,
        organization_id=schedule.organization_id,
        workflow_permanent_id=schedule.workflow_permanent_id,
        reason=reason,
    )
    return True


class LocalWorkflowScheduleScheduler:
    def __init__(self, *, poll_interval_seconds: float, max_concurrent_runs: int) -> None:
        self.poll_interval_seconds = poll_interval_seconds
        self.max_concurrent_runs = max(1, max_concurrent_runs)
        self._dispatch_lock = asyncio.Lock()
        self._running_tasks: set[asyncio.Task[None]] = set()
        self._pending_fire_keys: set[FireKey] = set()

    async def run_forever(self) -> None:
        LOG.info(
            "Workflow schedule scheduler started",
            poll_interval_seconds=self.poll_interval_seconds,
            max_concurrent_runs=self.max_concurrent_runs,
        )

        while True:
            try:
                await self.dispatch_due_schedules()
                await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                LOG.info("Workflow schedule scheduler cancelled")
                break
            except Exception:
                LOG.exception("Error in workflow schedule scheduler")
                await asyncio.sleep(self.poll_interval_seconds)

    async def dispatch_due_schedules(self) -> list[asyncio.Task[None]]:
        if self._dispatch_lock.locked():
            LOG.debug("Workflow schedule dispatch already in progress")
            return []

        async with self._dispatch_lock:
            self._reap_finished_tasks()
            open_slots = self.max_concurrent_runs - len(self._running_tasks)
            if open_slots <= 0:
                LOG.debug(
                    "Workflow schedule dispatch skipped; concurrency limit reached",
                    running=len(self._running_tasks),
                    max_concurrent_runs=self.max_concurrent_runs,
                )
                return []

            schedules = await app.DATABASE.schedules.get_all_enabled_schedules()
            dispatched: list[asyncio.Task[None]] = []
            for schedule in schedules:
                if len(dispatched) >= open_slots:
                    break

                due = await self._get_due_schedule(schedule)
                if due is None:
                    continue

                fire_key = (schedule.workflow_schedule_id, due.previous_fire_time)
                if fire_key in self._pending_fire_keys:
                    continue

                self._pending_fire_keys.add(fire_key)
                task = asyncio.create_task(
                    self._run_schedule(due),
                    name=f"workflow-schedule-{schedule.workflow_schedule_id}",
                )
                self._running_tasks.add(task)
                task.add_done_callback(self._release_callback(fire_key))
                dispatched.append(task)

            return dispatched

    async def shutdown(self) -> None:
        for task in list(self._running_tasks):
            task.cancel()
        if self._running_tasks:
            await asyncio.gather(*self._running_tasks, return_exceptions=True)
        self._running_tasks.clear()
        self._pending_fire_keys.clear()

    def _reap_finished_tasks(self) -> None:
        for task in list(self._running_tasks):
            if task.done():
                self._running_tasks.discard(task)

    def _release_callback(self, fire_key: FireKey) -> Callable[[asyncio.Task[None]], None]:
        def _callback(task: asyncio.Task[None]) -> None:
            self._release_task(task, fire_key)

        return _callback

    def _release_task(self, task: asyncio.Task[None], fire_key: FireKey) -> None:
        self._running_tasks.discard(task)
        self._pending_fire_keys.discard(fire_key)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            LOG.exception("Scheduled workflow task failed")

    async def _get_due_schedule(self, schedule: WorkflowSchedule) -> DueWorkflowSchedule | None:
        try:
            previous_fire_time = due_fire_time(schedule)
        except Exception:
            LOG.warning(
                "Failed to compute previous fire time for workflow schedule",
                workflow_schedule_id=schedule.workflow_schedule_id,
                cron_expression=schedule.cron_expression,
                interval_seconds=schedule.interval_seconds,
                timezone=schedule.timezone,
                exc_info=True,
            )
            return None
        if previous_fire_time is None:
            return None

        if await app.DATABASE.schedules.has_schedule_fired_since(
            schedule.workflow_schedule_id,
            previous_fire_time,
        ):
            return None

        return DueWorkflowSchedule(schedule=schedule, previous_fire_time=previous_fire_time)

    async def _run_schedule(self, due: DueWorkflowSchedule) -> None:
        schedule = due.schedule
        workflow_run_id = build_scheduled_workflow_run_id(schedule.workflow_schedule_id, due.previous_fire_time)
        LOG.info(
            "Dispatching scheduled workflow",
            workflow_schedule_id=schedule.workflow_schedule_id,
            workflow_permanent_id=schedule.workflow_permanent_id,
            organization_id=schedule.organization_id,
            previous_fire_time=due.previous_fire_time.isoformat(),
            workflow_run_id=workflow_run_id,
        )

        organization = await app.DATABASE.organizations.get_organization(schedule.organization_id)
        if organization is None:
            LOG.warning(
                "Skipping workflow schedule with missing organization",
                workflow_schedule_id=schedule.workflow_schedule_id,
                organization_id=schedule.organization_id,
            )
            return

        claimed = await claim_schedule_for_dispatch(schedule, workflow_run_id, due.previous_fire_time)
        if claimed is None:
            LOG.info(
                "Schedule was not claimed for this fire; skipping",
                workflow_schedule_id=schedule.workflow_schedule_id,
                workflow_run_id=workflow_run_id,
            )
            return

        resolved_workflow_id: str | None = None

        def create() -> Awaitable[WorkflowRun]:
            return prepare_workflow(
                workflow_id=schedule.workflow_permanent_id,
                organization=organization,
                workflow_request=WorkflowRequestBody(data=claimed.parameters),
                request_id=f"schedule:{schedule.workflow_schedule_id}:{due.previous_fire_time.isoformat()}",
                trigger_type=WorkflowRunTriggerType.scheduled,
                workflow_schedule_id=schedule.workflow_schedule_id,
                workflow_run_id=workflow_run_id,
                resolved_workflow_id=resolved_workflow_id,
            )

        try:
            async with one_time_dispatch_outcome(claimed, workflow_run_id):
                try:
                    if claimed.desktop_machine_id is not None:
                        workflow = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
                            schedule.workflow_permanent_id, organization_id=organization.organization_id
                        )
                        # The run executes the version the machine check saw.
                        resolved_workflow_id = workflow.workflow_id
                        workflow_run = await app.AGENT_FUNCTION.create_scheduled_run_on_desktop_machine(
                            organization_id=organization.organization_id,
                            desktop_machine_id=claimed.desktop_machine_id,
                            workflow_schedule_id=schedule.workflow_schedule_id,
                            workflow_run_id=workflow_run_id,
                            workflow=workflow,
                            create=create,
                        )
                    else:
                        workflow_run = await create()
                except IntegrityError:
                    LOG.info(
                        "Scheduled workflow run already exists; skipping duplicate fire",
                        workflow_schedule_id=schedule.workflow_schedule_id,
                        workflow_run_id=workflow_run_id,
                    )
                    return
                except SQLAlchemyError:
                    if await app.DATABASE.schedules.has_schedule_fired_since(
                        schedule.workflow_schedule_id,
                        due.previous_fire_time,
                    ):
                        LOG.info(
                            "Scheduled workflow run already persisted; skipping duplicate fire",
                            workflow_schedule_id=schedule.workflow_schedule_id,
                            workflow_run_id=workflow_run_id,
                        )
                        return
                    raise
        except ScheduledDesktopTargetUnavailable as exc:
            paused = await pause_schedule_after_refused_fire(claimed, exc.pause_reason, refusal=exc.refusal)
            LOG.warning(
                "Refused a scheduled fire on a desktop machine",
                workflow_schedule_id=schedule.workflow_schedule_id,
                organization_id=schedule.organization_id,
                workflow_run_id=workflow_run_id,
                schedule_paused=paused,
                error=str(exc),
            )
            return

        # A persisted run counts as a delivered fire. Queue its attempt for sweep recovery;
        # without an attempt row, an initialization failure must make the run terminal.
        if not await queue_initial_attempt(workflow_run.workflow_run_id, 1):
            return
        try:
            await initialize_skyvern_state_file(
                workflow_run_id=workflow_run.workflow_run_id,
                organization_id=organization.organization_id,
            )
            await prepare_org_llm_runtime(app.DATABASE, organization.organization_id, organization)
        except Exception as exc:
            if await fail_run_without_attempt_row(
                workflow_run.workflow_run_id,
                f"Workflow run initialization failed before execution: {type(exc).__name__}: {exc}",
                api_key=None,
                need_call_webhook=True,
            ):
                LOG.warning(
                    "Scheduled workflow initialization failed without an attempt row; run is terminal",
                    workflow_run_id=workflow_run.workflow_run_id,
                    workflow_schedule_id=schedule.workflow_schedule_id,
                    exc_info=True,
                )
                return
            raise
        await app.WORKFLOW_SERVICE.execute_workflow_with_retries(
            workflow_run_id=workflow_run.workflow_run_id,
            api_key=None,
            organization=organization,
            browser_session_id=workflow_run.browser_session_id,
            block_labels=None,
            block_outputs=None,
            need_call_webhook=True,
            claim_initial_attempt=True,
        )


_workflow_schedule_scheduler: LocalWorkflowScheduleScheduler | None = None
_workflow_schedule_task: asyncio.Task[None] | None = None


def start_workflow_schedule_scheduler() -> asyncio.Task[None] | None:
    global _workflow_schedule_scheduler, _workflow_schedule_task

    if not app.AGENT_FUNCTION.workflow_schedules_enabled:
        LOG.debug("Workflow schedules are disabled")
        return None

    if not app.AGENT_FUNCTION.workflow_schedules_use_local_scheduler:
        LOG.debug("Local workflow schedule scheduler is disabled for this backend")
        return None

    if settings.WORKFLOW_SCHEDULE_POLL_INTERVAL_SECONDS <= 0:
        LOG.warning(
            "Workflow schedule scheduler disabled because WORKFLOW_SCHEDULE_POLL_INTERVAL_SECONDS is not positive",
            poll_interval_seconds=settings.WORKFLOW_SCHEDULE_POLL_INTERVAL_SECONDS,
        )
        return None

    if _workflow_schedule_task is not None and not _workflow_schedule_task.done():
        LOG.warning("Workflow schedule scheduler is already running")
        return _workflow_schedule_task

    _workflow_schedule_scheduler = LocalWorkflowScheduleScheduler(
        poll_interval_seconds=settings.WORKFLOW_SCHEDULE_POLL_INTERVAL_SECONDS,
        max_concurrent_runs=settings.WORKFLOW_SCHEDULE_MAX_CONCURRENT_RUNS,
    )
    _workflow_schedule_task = asyncio.create_task(_workflow_schedule_scheduler.run_forever())
    return _workflow_schedule_task


async def stop_workflow_schedule_scheduler() -> None:
    global _workflow_schedule_scheduler, _workflow_schedule_task

    was_running = _workflow_schedule_scheduler is not None or _workflow_schedule_task is not None

    if _workflow_schedule_task is not None and not _workflow_schedule_task.done():
        _workflow_schedule_task.cancel()
        try:
            await _workflow_schedule_task
        except asyncio.CancelledError:
            pass

    if _workflow_schedule_scheduler is not None:
        await _workflow_schedule_scheduler.shutdown()

    _workflow_schedule_scheduler = None
    _workflow_schedule_task = None
    if was_running:
        LOG.info("Workflow schedule scheduler stopped")
