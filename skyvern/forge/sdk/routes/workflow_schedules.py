from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from fastapi import Depends, HTTPException, Query, status
from fastapi.exceptions import RequestValidationError

from skyvern.forge import app
from skyvern.forge.agent_functions import record_request_audit_event
from skyvern.forge.sdk.core.permissions.schedule_limit_checker import ScheduleLimitCheckerFactory
from skyvern.forge.sdk.db._sentinels import _UNSET, _Unset
from skyvern.forge.sdk.db.agent_db import ScheduleLimitExceededError
from skyvern.forge.sdk.db.repositories.schedules import ScheduleDesktopTargetChanged
from skyvern.forge.sdk.routes.pagination import MAX_PAGE
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.workflow_schedules import (
    DeleteScheduleResponse,
    OneTimeDispatchStatus,
    OrganizationScheduleListResponse,
    WorkflowSchedule,
    WorkflowScheduleListResponse,
    WorkflowScheduleResponse,
    WorkflowScheduleUpsertRequest,
)
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow.models.workflow import Workflow
from skyvern.forge.sdk.workflow.schedules import (
    NEXT_RUNS_COUNT,
    calculate_next_runs,
    default_first_fire_at,
    validate_cron_expression,
    validate_timezone_name,
)
from skyvern.forge.sdk.workflow.service import BACKEND_SCHEDULE_DELETE_TIMEOUT_SECONDS

LOG = structlog.get_logger()
SCHEDULE_SYNC_ERROR_DETAIL = "Failed to sync schedule with scheduling service"
# Leaves time for the row write and the scheduler create to land before the requested first tick.
MIN_FIRST_FIRE_LEAD = timedelta(seconds=60)
_AUDITED_SCHEDULE_FIELDS = {
    "cron_expression",
    "description",
    "enabled",
    "first_fire_at",
    "interval_seconds",
    "name",
    "parameters",
    "pause_on_credits_exhausted",
    "run_at",
    "timezone",
}


def require_schedules_enabled() -> None:
    if not app.AGENT_FUNCTION.workflow_schedules_enabled:
        raise HTTPException(
            status_code=501,
            detail=(
                "Workflow schedules are disabled in this Skyvern build. "
                "Use Skyvern Cloud or override AgentFunction with a scheduling backend."
            ),
        )


def _schedule_sync_error() -> HTTPException:
    return HTTPException(status_code=502, detail=SCHEDULE_SYNC_ERROR_DETAIL)


async def _ensure_workflow_exists(workflow_permanent_id: str, organization_id: str) -> Workflow:
    workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
    )
    if not workflow:
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_permanent_id} not found")
    return workflow


async def _get_schedule_or_404(
    workflow_schedule_id: str,
    organization_id: str,
) -> WorkflowSchedule:
    schedule = await app.DATABASE.schedules.get_workflow_schedule_by_id(
        workflow_schedule_id=workflow_schedule_id,
        organization_id=organization_id,
    )
    if not schedule:
        raise HTTPException(
            status_code=404,
            detail=f"Schedule {workflow_schedule_id} not found",
        )
    return schedule


def _next_runs(
    schedule: WorkflowSchedule,
    count: int = NEXT_RUNS_COUNT,
) -> list[datetime]:
    if schedule.run_at is not None:
        return [schedule.run_at] if schedule.dispatch_status == OneTimeDispatchStatus.pending else []
    return calculate_next_runs(
        schedule.cron_expression,
        schedule.timezone,
        count,
        interval_seconds=schedule.interval_seconds,
        first_fire_at=schedule.first_fire_at,
    )


def _strip_none_parameters(params: dict[str, Any] | None) -> dict[str, Any] | None:
    """Remove keys whose value is None so they fall through to defaults at execution time."""
    if params is None:
        return None
    stripped = {k: v for k, v in params.items() if v is not None}
    return stripped or None


def _validate_request(body: WorkflowScheduleUpsertRequest) -> None:
    try:
        if body.cron_expression is not None:
            validate_cron_expression(body.cron_expression)
        validate_timezone_name(body.timezone)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _resolve_first_fire_at(body: WorkflowScheduleUpsertRequest, existing: WorkflowSchedule | None) -> datetime | None:
    if body.interval_seconds is None:
        return None
    # Clients that fetch-merge-put echo the stored anchor back, so an unchanged anchor is kept even once it is past.
    if (
        existing is not None
        and existing.first_fire_at is not None
        and body.first_fire_at in (None, existing.first_fire_at)
    ):
        return existing.first_fire_at
    if body.first_fire_at is None:
        return default_first_fire_at(body.interval_seconds)
    return _require_future(body.first_fire_at, "first_fire_at")


def _require_future(value: datetime, field: str) -> datetime:
    if value < datetime.now(UTC) + MIN_FIRST_FIRE_LEAD:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("body", field),
                    "msg": f"{field} must be at least 60 seconds in the future",
                    "input": value.isoformat(),
                }
            ]
        )
    return value


def _resolve_run_at(body: WorkflowScheduleUpsertRequest, existing: WorkflowSchedule | None) -> datetime | None:
    if body.run_at is None:
        return None
    if existing is not None and body.run_at == existing.run_at:
        return existing.run_at
    return _require_future(body.run_at, "run_at")


def _desktop_target_changed(workflow_schedule_id: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Schedule {workflow_schedule_id} changed its desktop machine during this request; read it and retry",
    )


def _one_time_conflict(workflow_schedule_id: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Schedule {workflow_schedule_id} already fired or was canceled, so it can no longer change",
    )


async def _set_schedule_enabled(
    workflow_permanent_id: str,
    workflow_schedule_id: str,
    organization: Organization,
    enabled: bool,
) -> WorkflowScheduleResponse:
    # Guard lives on both enable/disable route signatures via Depends, so no
    # direct call here — the dependency has already run by the time we arrive.
    workflow = await _ensure_workflow_exists(workflow_permanent_id, organization.organization_id)
    existing = await _get_schedule_or_404(
        workflow_schedule_id,
        organization.organization_id,
    )
    if existing.workflow_permanent_id != workflow_permanent_id:
        raise HTTPException(
            status_code=404,
            detail=f"Schedule {workflow_schedule_id} not found",
        )
    if existing.is_one_time:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A one-time schedule cannot be paused or resumed; cancel it, or update run_at to move it",
        )
    if enabled and existing.desktop_machine_id is not None:
        await app.AGENT_FUNCTION.authorize_desktop_targeted_schedule(
            organization_id=organization.organization_id,
            desktop_machine_id=existing.desktop_machine_id,
            workflow=workflow,
        )

    backend_schedule_id = existing.backend_schedule_id or app.AGENT_FUNCTION.build_workflow_schedule_id(
        existing.workflow_schedule_id
    )
    if backend_schedule_id is None and app.AGENT_FUNCTION.workflow_schedules_enabled:
        # Defensive: schedules are enabled but no backend id is available, so the
        # DB toggle below would drift from the execution backend. Surface it loudly
        # — callers (route Depends, batch jobs) should have caught this earlier.
        LOG.warning(
            "Toggling workflow schedule enabled state with no backend_schedule_id; DB and backend may drift",
            organization_id=organization.organization_id,
            workflow_permanent_id=workflow_permanent_id,
            workflow_schedule_id=workflow_schedule_id,
        )
    previous_enabled = existing.enabled

    try:
        schedule = await app.DATABASE.schedules.update_workflow_schedule_enabled(
            workflow_schedule_id=workflow_schedule_id,
            organization_id=organization.organization_id,
            enabled=enabled,
            expected_desktop_machine_id=existing.desktop_machine_id if enabled else _UNSET,
        )
    except ScheduleDesktopTargetChanged:
        raise _desktop_target_changed(workflow_schedule_id) from None
    if not schedule:
        raise HTTPException(
            status_code=404,
            detail=f"Schedule {workflow_schedule_id} not found",
        )

    if backend_schedule_id:
        try:
            await app.AGENT_FUNCTION.set_workflow_schedule_enabled(backend_schedule_id, enabled)
        except Exception as e:
            LOG.exception(
                "Failed to update workflow schedule enabled state on execution backend",
                workflow_schedule_id=workflow_schedule_id,
                backend_schedule_id=backend_schedule_id,
                enabled=enabled,
                error_type=type(e).__name__,
            )
            try:
                await app.DATABASE.schedules.update_workflow_schedule_enabled(
                    workflow_schedule_id=workflow_schedule_id,
                    organization_id=organization.organization_id,
                    enabled=previous_enabled,
                )
            except Exception as rollback_err:
                LOG.exception(
                    "CRITICAL: DB rollback failed after backend sync failure, DB and backend may be out of sync",
                    workflow_schedule_id=workflow_schedule_id,
                    backend_schedule_id=backend_schedule_id,
                    rollback_error=str(rollback_err),
                    original_error=str(e),
                )
            raise _schedule_sync_error() from e

    if previous_enabled != enabled:
        await record_request_audit_event(
            organization.organization_id,
            "workflow_schedule.update",
            "workflow_schedule",
            workflow_schedule_id,
            changed_fields=("enabled",),
            related_resource_ids=(workflow_permanent_id,),
        )
    LOG.info(
        "Workflow schedule enabled state updated",
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_schedule_id=workflow_schedule_id,
        enabled=enabled,
    )
    return WorkflowScheduleResponse(schedule=schedule, next_runs=_next_runs(schedule))


# Each route is double-decorated: the legacy `@legacy_base_router.*` decorator is
# applied first (schema-hidden, mounted at /api/v1/ for backward compatibility),
# then `@base_router.*` wraps the already-registered function with the public
# /v1/ schema entry. Keep this order — reversing it would change which decorator
# sees the raw function if a future contributor adds middleware.
@legacy_base_router.get("/schedules", include_in_schema=False)
@base_router.get(
    "/schedules",
    response_model=OrganizationScheduleListResponse,
    tags=["Schedules"],
    operation_id="schedules_list_all",
    summary="List all schedules for the organization",
    description=(
        "List every schedule in the organization, across all agents, filterable by active/paused status and "
        "a search term matched against agent title or schedule name. Returns a paginated list plus the total count."
    ),
)
async def list_organization_schedules(
    page: int = Query(default=1, ge=1, le=MAX_PAGE),
    page_size: int = Query(default=10, ge=1, le=100),
    status: Literal["active", "paused"] | None = Query(
        default=None, description="Filter by status: 'active' or 'paused'"
    ),
    search: str | None = Query(default=None, description="Search by workflow title or schedule name"),
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> OrganizationScheduleListResponse:
    enabled_filter: bool | None = None
    if status == "active":
        enabled_filter = True
    elif status == "paused":
        enabled_filter = False

    schedules, total_count = await app.DATABASE.schedules.list_organization_schedules(
        organization_id=organization.organization_id,
        page=page,
        page_size=page_size,
        enabled_filter=enabled_filter,
        search=search,
    )

    return OrganizationScheduleListResponse(
        schedules=schedules,
        total_count=total_count,
        page=page,
        page_size=page_size,
    )


async def _record_schedule_target_change(
    organization_id: str, schedule: WorkflowSchedule, previous_machine_id: str | None
) -> None:
    if previous_machine_id is not None and schedule.desktop_machine_id is not None:
        await record_request_audit_event(
            organization_id,
            "desktop_machine.workflow_schedule.untarget",
            "desktop_machine",
            previous_machine_id,
            related_resource_ids=(schedule.workflow_schedule_id, schedule.workflow_permanent_id),
        )
    machine_id = schedule.desktop_machine_id or previous_machine_id
    await record_request_audit_event(
        organization_id,
        "desktop_machine.workflow_schedule.target"
        if schedule.desktop_machine_id
        else "desktop_machine.workflow_schedule.untarget",
        "desktop_machine",
        machine_id,
        related_resource_ids=(schedule.workflow_schedule_id, schedule.workflow_permanent_id),
    )


@legacy_base_router.post("/workflows/{workflow_permanent_id}/schedules", include_in_schema=False)
@base_router.post(
    "/workflows/{workflow_permanent_id}/schedules",
    response_model=WorkflowScheduleResponse,
    tags=["Schedules"],
    operation_id="schedules_create",
    summary="Create a schedule for an agent",
    description=(
        "Create a cron, fixed-interval or one-time schedule that runs the given agent automatically with a fixed "
        "set of parameters. An interval schedule first runs at first_fire_at, or one interval after creation. A "
        "one-time schedule runs once at run_at. Returns the stored schedule and its next upcoming run times."
    ),
)
async def create_workflow_schedule(
    workflow_permanent_id: str,
    body: WorkflowScheduleUpsertRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> WorkflowScheduleResponse:
    _validate_request(body)
    first_fire_at = _resolve_first_fire_at(body, existing=None)
    run_at = _resolve_run_at(body, existing=None)
    workflow = await _ensure_workflow_exists(workflow_permanent_id, organization.organization_id)
    await app.WORKFLOW_SERVICE.validate_schedule_parameters(
        workflow=workflow,
        organization=organization,
        request_data=body.parameters,
    )
    stored_parameters = _strip_none_parameters(body.parameters)
    enabled = body.enabled if body.enabled is not None else True
    if body.desktop_machine_id is not None:
        await app.AGENT_FUNCTION.authorize_desktop_targeted_schedule(
            organization_id=organization.organization_id,
            desktop_machine_id=body.desktop_machine_id,
            workflow=workflow,
        )

    max_schedules = await ScheduleLimitCheckerFactory.get_instance().get_schedule_limit(
        organization,
    )

    try:
        schedule = await app.DATABASE.schedules.create_workflow_schedule_with_limit(
            organization_id=organization.organization_id,
            workflow_permanent_id=workflow_permanent_id,
            max_schedules=max_schedules,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            enabled=enabled,
            parameters=stored_parameters,
            name=body.name,
            description=body.description,
            interval_seconds=body.interval_seconds,
            first_fire_at=first_fire_at,
            run_at=run_at,
            desktop_machine_id=body.desktop_machine_id,
            pause_on_credits_exhausted=body.pause_on_credits_exhausted or False,
        )
    except ScheduleLimitExceededError as e:
        LOG.info(
            "Schedule limit exceeded",
            organization_id=organization.organization_id,
            workflow_permanent_id=workflow_permanent_id,
            current_count=e.current_count,
            max_allowed=e.max_allowed,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Maximum of {e.max_allowed} schedules reached for your plan",
        ) from e

    backend_schedule_id = app.AGENT_FUNCTION.build_workflow_schedule_id(schedule.workflow_schedule_id)
    # The 501 guard above ensures this route only runs when schedules are enabled,
    # in which case a conforming AgentFunction override must return a non-None id.
    if backend_schedule_id is None:
        LOG.error(
            "AgentFunction.build_workflow_schedule_id returned None while schedules are enabled",
            workflow_schedule_id=schedule.workflow_schedule_id,
        )
        await app.DATABASE.schedules.delete_workflow_schedule(
            workflow_schedule_id=schedule.workflow_schedule_id,
            organization_id=organization.organization_id,
        )
        raise _schedule_sync_error()

    try:
        result = await app.DATABASE.schedules.set_backend_schedule_id(
            workflow_schedule_id=schedule.workflow_schedule_id,
            organization_id=organization.organization_id,
            backend_schedule_id=backend_schedule_id,
        )
        if not result:
            await app.DATABASE.schedules.delete_workflow_schedule(
                workflow_schedule_id=schedule.workflow_schedule_id,
                organization_id=organization.organization_id,
            )
            raise _schedule_sync_error()
        schedule = result
    except HTTPException:
        raise
    except Exception as e:
        LOG.exception(
            "Failed to persist backend schedule id, cleaning up",
            workflow_schedule_id=schedule.workflow_schedule_id,
        )
        await app.DATABASE.schedules.delete_workflow_schedule(
            workflow_schedule_id=schedule.workflow_schedule_id,
            organization_id=organization.organization_id,
        )
        raise _schedule_sync_error() from e

    # Sync to execution backend. On failure, soft-delete the DB record as cleanup.
    try:
        await app.AGENT_FUNCTION.upsert_workflow_schedule(
            backend_schedule_id=backend_schedule_id,
            organization_id=organization.organization_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            workflow_schedule_id=schedule.workflow_schedule_id,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            enabled=enabled,
            parameters=stored_parameters,
            max_elapsed_time_minutes=workflow.max_elapsed_time_minutes,
            interval_seconds=body.interval_seconds,
            first_fire_at=first_fire_at,
            run_at=run_at,
        )
    except Exception as e:
        LOG.exception(
            "Failed to register schedule with execution backend, cleaning up DB record",
            workflow_permanent_id=workflow_permanent_id,
            error_type=type(e).__name__,
        )
        try:
            await app.DATABASE.schedules.delete_workflow_schedule(
                workflow_schedule_id=schedule.workflow_schedule_id,
                organization_id=organization.organization_id,
            )
        except Exception as cleanup_err:
            LOG.exception(
                "CRITICAL: Failed to clean up DB record after backend sync failure, "
                "orphaned schedule may block future creates until manually deleted",
                workflow_schedule_id=schedule.workflow_schedule_id,
                organization_id=organization.organization_id,
                cleanup_error=str(cleanup_err),
                original_error=str(e),
            )
        raise _schedule_sync_error() from e

    await record_request_audit_event(
        organization.organization_id,
        "workflow_schedule.create",
        "workflow_schedule",
        schedule.workflow_schedule_id,
        related_resource_ids=(workflow.workflow_permanent_id,),
    )
    if schedule.desktop_machine_id is not None:
        await _record_schedule_target_change(organization.organization_id, schedule, None)
    LOG.info(
        "Workflow schedule created",
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_schedule_id=schedule.workflow_schedule_id,
        cron_expression=body.cron_expression,
        interval_seconds=body.interval_seconds,
        run_at=run_at,
        enabled=enabled,
    )
    return WorkflowScheduleResponse(schedule=schedule, next_runs=_next_runs(schedule))


@legacy_base_router.get("/workflows/{workflow_permanent_id}/schedules", include_in_schema=False)
@base_router.get(
    "/workflows/{workflow_permanent_id}/schedules",
    response_model=WorkflowScheduleListResponse,
    tags=["Schedules"],
    operation_id="schedules_list",
    summary="List schedules for an agent",
    description="List all schedules attached to a single agent. Returns the schedules in creation order.",
)
async def list_workflow_schedules(
    workflow_permanent_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> WorkflowScheduleListResponse:
    await _ensure_workflow_exists(workflow_permanent_id, organization.organization_id)
    schedules = await app.DATABASE.schedules.get_workflow_schedules(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization.organization_id,
    )
    return WorkflowScheduleListResponse(schedules=schedules)


@legacy_base_router.get("/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}", include_in_schema=False)
@base_router.get(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}",
    response_model=WorkflowScheduleResponse,
    tags=["Schedules"],
    operation_id="schedules_get",
    summary="Get an agent schedule by id",
    description=(
        "Fetch one schedule belonging to an agent. Returns the schedule's cron expression or interval, timezone, "
        "parameters, enabled state, and next upcoming run times."
    ),
)
async def get_workflow_schedule(
    workflow_permanent_id: str,
    workflow_schedule_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> WorkflowScheduleResponse:
    await _ensure_workflow_exists(workflow_permanent_id, organization.organization_id)
    schedule = await _get_schedule_or_404(
        workflow_schedule_id,
        organization.organization_id,
    )
    if schedule.workflow_permanent_id != workflow_permanent_id:
        raise HTTPException(
            status_code=404,
            detail=f"Schedule {workflow_schedule_id} not found",
        )
    return WorkflowScheduleResponse(schedule=schedule, next_runs=_next_runs(schedule))


@legacy_base_router.put("/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}", include_in_schema=False)
@base_router.put(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}",
    response_model=WorkflowScheduleResponse,
    tags=["Schedules"],
    operation_id="schedules_update",
    summary="Update an agent schedule",
    description=(
        "Replace a schedule's cron expression, interval or one-time run_at, timezone, run parameters, and enabled "
        "state. A one-time schedule stays one-time and can change only until it fires; afterwards this returns 409. "
        "Returns the updated schedule and its next upcoming run times."
    ),
)
async def update_workflow_schedule(
    workflow_permanent_id: str,
    workflow_schedule_id: str,
    body: WorkflowScheduleUpsertRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> WorkflowScheduleResponse:
    workflow = await _ensure_workflow_exists(workflow_permanent_id, organization.organization_id)
    existing = await _get_schedule_or_404(
        workflow_schedule_id,
        organization.organization_id,
    )
    if existing.workflow_permanent_id != workflow_permanent_id:
        raise HTTPException(
            status_code=404,
            detail=f"Schedule {workflow_schedule_id} not found",
        )

    if existing.is_one_time != (body.run_at is not None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A schedule cannot switch between one-time and recurring; create a new schedule instead",
        )
    if existing.is_one_time and existing.dispatch_status != OneTimeDispatchStatus.pending:
        raise _one_time_conflict(workflow_schedule_id)

    _validate_request(body)
    first_fire_at = _resolve_first_fire_at(body, existing=existing)
    run_at = _resolve_run_at(body, existing=existing)
    await app.WORKFLOW_SERVICE.validate_schedule_parameters(
        workflow=workflow,
        organization=organization,
        request_data=body.parameters,
    )
    stored_parameters = _strip_none_parameters(body.parameters)
    desktop_machine_id: str | None | _Unset = _UNSET
    if "desktop_machine_id" in body.model_fields_set:
        desktop_machine_id = body.desktop_machine_id
    # Any edit that leaves a schedule targeted needs the grant; only clearing the target is open to every editor.
    resulting_machine_id = existing.desktop_machine_id if isinstance(desktop_machine_id, _Unset) else desktop_machine_id
    if resulting_machine_id is not None:
        await app.AGENT_FUNCTION.authorize_desktop_targeted_schedule(
            organization_id=organization.organization_id,
            desktop_machine_id=resulting_machine_id,
            workflow=workflow,
        )

    # Prefer the id already persisted on the row; only re-derive when it's missing.
    # The `or` short-circuits, so a non-empty existing id is never overwritten.
    backend_schedule_id = existing.backend_schedule_id or app.AGENT_FUNCTION.build_workflow_schedule_id(
        existing.workflow_schedule_id
    )
    if backend_schedule_id is None:
        # The route-level require_schedules_enabled dependency guarantees we only
        # reach this point when schedules are enabled, so a None here means a
        # misconfigured AgentFunction override (build returned None even though
        # workflow_schedules_enabled is True). Bail out so the DB doesn't drift.
        LOG.error(
            "AgentFunction.build_workflow_schedule_id returned None while schedules are enabled",
            workflow_schedule_id=workflow_schedule_id,
        )
        raise _schedule_sync_error()

    old_cron = existing.cron_expression
    old_interval_seconds = existing.interval_seconds
    old_first_fire_at = existing.first_fire_at
    old_run_at = existing.run_at
    old_timezone = existing.timezone
    old_enabled = existing.enabled
    old_parameters = existing.parameters
    old_name = existing.name
    old_description = existing.description

    # A missing `enabled` means "leave the enable/disable state as-is", so an
    # edit never reverts a pause/resume that the dedicated endpoints applied.
    # The schema default is True (for create), so an omitted field must be
    # detected via model_fields_set, not `is not None`, or every edit would
    # silently re-enable a paused schedule. An explicit `"enabled": null` is
    # treated the same as omitted, since null isn't a valid enabled value.
    # Pass _UNSET (not existing.enabled) when omitted so this write can't clobber
    # a concurrent pause/resume that lands between the read above and this write.
    enabled_explicit = "enabled" in body.model_fields_set and body.enabled is not None
    enabled_for_write = body.enabled if enabled_explicit and body.enabled is not None else _UNSET

    try:
        schedule = await app.DATABASE.schedules.update_workflow_schedule(
            workflow_schedule_id=workflow_schedule_id,
            organization_id=organization.organization_id,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            enabled=enabled_for_write,
            parameters=stored_parameters,
            backend_schedule_id=backend_schedule_id,
            name=body.name,
            description=body.description,
            interval_seconds=body.interval_seconds,
            first_fire_at=first_fire_at,
            run_at=run_at,
            desktop_machine_id=desktop_machine_id,
            pause_on_credits_exhausted=_UNSET
            if body.pause_on_credits_exhausted is None
            else body.pause_on_credits_exhausted,
            # The grant above was checked against this target; refuse the write if another request changed it since.
            expected_desktop_machine_id=existing.desktop_machine_id,
        )
    except ScheduleDesktopTargetChanged:
        raise _desktop_target_changed(workflow_schedule_id) from None
    if not schedule:
        if existing.is_one_time:
            raise _one_time_conflict(workflow_schedule_id)
        raise HTTPException(
            status_code=404,
            detail=f"Schedule {workflow_schedule_id} not found",
        )

    # Read back the persisted value instead of reusing enabled_for_write: when the
    # field was omitted, the row may hold a value a concurrent request just wrote.
    enabled = schedule.enabled

    try:
        await app.AGENT_FUNCTION.upsert_workflow_schedule(
            backend_schedule_id=backend_schedule_id,
            organization_id=organization.organization_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            workflow_schedule_id=workflow_schedule_id,
            cron_expression=body.cron_expression,
            timezone=body.timezone,
            enabled=enabled,
            parameters=stored_parameters,
            max_elapsed_time_minutes=workflow.max_elapsed_time_minutes,
            interval_seconds=body.interval_seconds,
            first_fire_at=first_fire_at,
            run_at=run_at,
        )
    except Exception as e:
        LOG.exception(
            "Failed to update schedule on execution backend",
            workflow_permanent_id=workflow_permanent_id,
            backend_schedule_id=backend_schedule_id,
            error_type=type(e).__name__,
        )
        try:
            # A later edit may already have replaced this one and reached the backend; scheduled fires read the row,
            # so restoring the old values over it would run them on stale parameters.
            rolled_back = await app.DATABASE.schedules.update_workflow_schedule(
                workflow_schedule_id=workflow_schedule_id,
                organization_id=organization.organization_id,
                cron_expression=old_cron,
                timezone=old_timezone,
                enabled=old_enabled if enabled_explicit else _UNSET,
                parameters=old_parameters,
                backend_schedule_id=backend_schedule_id,
                name=old_name,
                description=old_description,
                interval_seconds=old_interval_seconds,
                first_fire_at=old_first_fire_at,
                run_at=old_run_at,
                desktop_machine_id=existing.desktop_machine_id,
                pause_on_credits_exhausted=_UNSET
                if body.pause_on_credits_exhausted is None
                else existing.pause_on_credits_exhausted,
                only_if_unchanged_from=schedule,
            )
            if rolled_back is None:
                LOG.warning(
                    "Skipped the DB rollback after a backend sync failure: the row changed after this edit",
                    workflow_permanent_id=workflow_permanent_id,
                    backend_schedule_id=backend_schedule_id,
                )
        except Exception as rollback_err:
            LOG.exception(
                "CRITICAL: DB rollback failed after backend sync failure, DB and backend may be out of sync",
                workflow_permanent_id=workflow_permanent_id,
                backend_schedule_id=backend_schedule_id,
                rollback_error=str(rollback_err),
                original_error=str(e),
            )
        raise _schedule_sync_error() from e

    before = existing.model_dump(include=_AUDITED_SCHEDULE_FIELDS)
    after = schedule.model_dump(include=_AUDITED_SCHEDULE_FIELDS)
    changed_fields = tuple(sorted(name for name in after if before[name] != after[name]))
    if changed_fields:
        await record_request_audit_event(
            organization.organization_id,
            "workflow_schedule.update",
            "workflow_schedule",
            workflow_schedule_id,
            changed_fields=changed_fields,
            related_resource_ids=(workflow_permanent_id,),
        )
    if schedule.desktop_machine_id != existing.desktop_machine_id:
        await _record_schedule_target_change(organization.organization_id, schedule, existing.desktop_machine_id)
    LOG.info(
        "Workflow schedule updated",
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_schedule_id=workflow_schedule_id,
        cron_expression=body.cron_expression,
        interval_seconds=body.interval_seconds,
        run_at=run_at,
        enabled=enabled,
    )
    return WorkflowScheduleResponse(schedule=schedule, next_runs=_next_runs(schedule))


@legacy_base_router.post(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}/cancel",
    include_in_schema=False,
)
@base_router.post(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}/cancel",
    response_model=WorkflowScheduleResponse,
    tags=["Schedules"],
    operation_id="schedules_cancel",
    summary="Cancel a one-time agent schedule",
    description=(
        "Cancel a one-time schedule that has not fired yet. The schedule stays readable with dispatch_status "
        "canceled. Returns 409 once it has fired or was already canceled, and 422 for a recurring schedule."
    ),
)
async def cancel_workflow_schedule(
    workflow_permanent_id: str,
    workflow_schedule_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> WorkflowScheduleResponse:
    await _ensure_workflow_exists(workflow_permanent_id, organization.organization_id)
    existing = await _get_schedule_or_404(workflow_schedule_id, organization.organization_id)
    if existing.workflow_permanent_id != workflow_permanent_id:
        raise HTTPException(status_code=404, detail=f"Schedule {workflow_schedule_id} not found")
    if not existing.is_one_time:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Only a one-time schedule can be canceled; disable or delete a recurring schedule instead",
        )

    schedule = await app.DATABASE.schedules.cancel_one_time_schedule(
        workflow_schedule_id=workflow_schedule_id,
        organization_id=organization.organization_id,
    )
    if schedule is None:
        raise _one_time_conflict(workflow_schedule_id)

    # The pending-only claim already refuses a canceled row, so a leftover backend schedule can never start a run.
    if existing.backend_schedule_id:
        try:
            await app.AGENT_FUNCTION.delete_workflow_schedule(existing.backend_schedule_id)
        except Exception:
            LOG.exception(
                "Failed to delete canceled one-time schedule on execution backend",
                workflow_schedule_id=workflow_schedule_id,
                backend_schedule_id=existing.backend_schedule_id,
            )

    await record_request_audit_event(
        organization.organization_id,
        "workflow_schedule.cancel",
        "workflow_schedule",
        workflow_schedule_id,
        related_resource_ids=(workflow_permanent_id,),
    )
    LOG.info(
        "One-time workflow schedule canceled",
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_schedule_id=workflow_schedule_id,
    )
    return WorkflowScheduleResponse(schedule=schedule, next_runs=[])


@legacy_base_router.post(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}/enable",
    include_in_schema=False,
)
@base_router.post(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}/enable",
    response_model=WorkflowScheduleResponse,
    tags=["Schedules"],
    operation_id="schedules_enable",
    summary="Enable an agent schedule",
    description="Resume a paused schedule so it starts triggering runs again. Returns the updated schedule.",
)
async def enable_workflow_schedule(
    workflow_permanent_id: str,
    workflow_schedule_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> WorkflowScheduleResponse:
    return await _set_schedule_enabled(
        workflow_permanent_id=workflow_permanent_id,
        workflow_schedule_id=workflow_schedule_id,
        organization=organization,
        enabled=True,
    )


@legacy_base_router.post(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}/disable",
    include_in_schema=False,
)
@base_router.post(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}/disable",
    response_model=WorkflowScheduleResponse,
    tags=["Schedules"],
    operation_id="schedules_disable",
    summary="Disable an agent schedule",
    description="Pause a schedule so it stops triggering runs, without deleting it. Returns the updated schedule.",
)
async def disable_workflow_schedule(
    workflow_permanent_id: str,
    workflow_schedule_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> WorkflowScheduleResponse:
    return await _set_schedule_enabled(
        workflow_permanent_id=workflow_permanent_id,
        workflow_schedule_id=workflow_schedule_id,
        organization=organization,
        enabled=False,
    )


@legacy_base_router.delete(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}", include_in_schema=False
)
@base_router.delete(
    "/workflows/{workflow_permanent_id}/schedules/{workflow_schedule_id}",
    response_model=DeleteScheduleResponse,
    tags=["Schedules"],
    operation_id="schedules_delete",
    summary="Delete an agent schedule",
    description="Permanently delete a schedule so it never triggers again. Returns an acknowledgement flag.",
)
async def delete_workflow_schedule_route(
    workflow_permanent_id: str,
    workflow_schedule_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
    _: None = Depends(require_schedules_enabled),
) -> DeleteScheduleResponse:
    await _ensure_workflow_exists(workflow_permanent_id, organization.organization_id)
    existing = await _get_schedule_or_404(
        workflow_schedule_id,
        organization.organization_id,
    )
    if existing.workflow_permanent_id != workflow_permanent_id:
        raise HTTPException(
            status_code=404,
            detail=f"Schedule {workflow_schedule_id} not found",
        )

    # Backend first, so a failure leaves the row and its backend schedule as they were. The backend treats an
    # already-deleted schedule as deleted, so a retry after a failed row delete converges.
    if not existing.backend_schedule_id:
        LOG.warning(
            "Deleting workflow schedule with no backend_schedule_id; skipping backend sync",
            organization_id=organization.organization_id,
            workflow_permanent_id=workflow_permanent_id,
            workflow_schedule_id=workflow_schedule_id,
        )
    else:
        try:
            async with asyncio.timeout(BACKEND_SCHEDULE_DELETE_TIMEOUT_SECONDS):
                await app.AGENT_FUNCTION.delete_workflow_schedule(existing.backend_schedule_id)
        except Exception as e:
            LOG.exception(
                "Failed to delete schedule on execution backend; leaving the schedule in place",
                workflow_schedule_id=workflow_schedule_id,
                backend_schedule_id=existing.backend_schedule_id,
            )
            raise _schedule_sync_error() from e

    await app.DATABASE.schedules.delete_workflow_schedule(
        workflow_schedule_id=workflow_schedule_id,
        organization_id=organization.organization_id,
    )

    await record_request_audit_event(
        organization.organization_id,
        "workflow_schedule.delete",
        "workflow_schedule",
        workflow_schedule_id,
        related_resource_ids=(workflow_permanent_id,),
    )
    LOG.info(
        "Workflow schedule deleted",
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_schedule_id=workflow_schedule_id,
    )
    return DeleteScheduleResponse(ok=True)
