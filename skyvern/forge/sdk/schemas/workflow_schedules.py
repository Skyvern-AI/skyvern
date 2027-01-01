from datetime import datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from skyvern.forge.sdk.workflow.schedules import (
    LATEST_FIRST_FIRE_AT,
    LATEST_RUN_AT,
    MAX_INTERVAL_SECONDS,
    MIN_SCHEDULE_INTERVAL_SECONDS,
    NEXT_RUNS_COUNT,
    as_utc,
    calculate_next_runs,
)

_PAUSE_ON_CREDITS_EXHAUSTED_DESCRIPTION = (
    "Pause this recurring schedule when a run cannot start because the organization is out of credits. The refused run "
    "stays in history, and no further run starts until the schedule is enabled again. Off by default. Self-hosted "
    "Skyvern has no credits, so this never pauses a schedule there."
)


def _anchor_as_utc(value: datetime | None) -> datetime | None:
    return as_utc(value) if value is not None else None


class OneTimeDispatchStatus(StrEnum):
    pending = "pending"
    fired = "fired"
    canceled = "canceled"
    failed = "failed"


class WorkflowSchedule(BaseModel):
    # populate_by_name + serialize_by_alias keep the wire format stable at
    # `temporal_schedule_id` (the already-deployed name external clients see)
    # while the Python attribute stays backend-agnostic.
    model_config = ConfigDict(
        from_attributes=True,
        populate_by_name=True,
        serialize_by_alias=True,
    )

    workflow_schedule_id: str
    organization_id: str
    workflow_permanent_id: str
    cron_expression: str | None = None
    interval_seconds: int | None = None
    first_fire_at: datetime | None = None
    run_at: datetime | None = None
    dispatch_status: OneTimeDispatchStatus | None = None
    workflow_run_id: str | None = None
    timezone: str
    enabled: bool
    parameters: dict[str, Any] | None = None
    backend_schedule_id: str | None = Field(default=None, alias="temporal_schedule_id")
    name: str | None = None
    description: str | None = None
    pause_on_credits_exhausted: bool = Field(default=False, description=_PAUSE_ON_CREDITS_EXHAUSTED_DESCRIPTION)
    created_by: str | None = Field(
        default=None, description="Who the schedule runs as; null for schedules created before owners were recorded."
    )
    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None
    # Dark until release, like WorkflowRunRequest.desktop_machine_id. exclude=True drops it from model_dump, so a
    # serialized schedule loses its machine: re-read the row before firing.
    desktop_machine_id: SkipJsonSchema[str | None] = Field(default=None, exclude=True)

    _instants_as_utc = field_validator("first_fire_at", "run_at")(_anchor_as_utc)

    @property
    def is_one_time(self) -> bool:
        return self.run_at is not None

    def next_runs(self, count: int = NEXT_RUNS_COUNT) -> list[datetime]:
        if self.run_at is not None:
            return [self.run_at] if self.dispatch_status == OneTimeDispatchStatus.pending else []
        return calculate_next_runs(
            self.cron_expression,
            self.timezone,
            count,
            interval_seconds=self.interval_seconds,
            first_fire_at=self.first_fire_at,
        )


class OrganizationScheduleItem(BaseModel):
    """Compact schedule projection for the org-wide list endpoint.

    Intentionally omits `backend_schedule_id` — the list view is for browsing
    schedules in the dashboard, not for managing the underlying execution-backend
    binding. Callers that need the backend id should fetch the individual
    schedule via the per-workflow get endpoint.
    """

    workflow_schedule_id: str
    organization_id: str
    workflow_permanent_id: str
    workflow_title: str
    cron_expression: str | None = None
    interval_seconds: int | None = None
    first_fire_at: datetime | None = None
    run_at: datetime | None = None
    dispatch_status: OneTimeDispatchStatus | None = None
    workflow_run_id: str | None = None
    timezone: str
    enabled: bool
    parameters: dict[str, Any] | None = None
    name: str | None = None
    description: str | None = None
    next_run: datetime | None = None
    created_at: datetime
    modified_at: datetime

    _instants_as_utc = field_validator("first_fire_at", "run_at")(_anchor_as_utc)


class WorkflowScheduleCreateRequest(BaseModel):
    cron_expression: str
    timezone: str = "UTC"
    enabled: bool = True
    parameters: dict[str, Any] | None = None
    name: str | None = None
    description: str | None = None


class WorkflowScheduleUpdateRequest(BaseModel):
    cron_expression: str | None = None
    timezone: str | None = None
    enabled: bool | None = None
    parameters: dict[str, Any] | None = None
    name: str | None = None
    description: str | None = None


class WorkflowScheduleResponse(BaseModel):
    schedule: WorkflowSchedule
    next_runs: list[datetime] = Field(default_factory=list)


class WorkflowScheduleListResponse(BaseModel):
    schedules: list[WorkflowSchedule]


class OrganizationScheduleListResponse(BaseModel):
    schedules: list[OrganizationScheduleItem]
    total_count: int
    page: int
    page_size: int


class DeleteScheduleResponse(BaseModel):
    ok: bool


class WorkflowScheduleUpsertRequest(BaseModel):
    cron_expression: str | None = None
    interval_seconds: int | None = Field(
        default=None,
        ge=MIN_SCHEDULE_INTERVAL_SECONDS,
        le=MAX_INTERVAL_SECONDS,
        description="Fixed elapsed interval between runs, in seconds. Mutually exclusive with cron_expression.",
    )
    first_fire_at: AwareDatetime | None = Field(
        default=None,
        description=(
            "First run of an interval schedule; later runs follow every interval_seconds from it. "
            "Must be in the future when changed. Defaults to one interval after creation."
        ),
    )
    run_at: AwareDatetime | None = Field(
        default=None,
        description=(
            "Run the agent once at this instant, ISO 8601 with a UTC offset, at least 60 seconds in the future. "
            "Mutually exclusive with cron_expression and interval_seconds; the schedule can be edited or canceled "
            "only until it fires."
        ),
    )
    timezone: str
    # Default True is the create default (new schedules start enabled). On
    # update the route inspects model_fields_set, so an omitted `enabled`
    # preserves the existing state (never clobbering a concurrent
    # enable/disable) while an explicit true/false is honored.
    enabled: bool | None = True
    parameters: dict[str, Any] | None = None
    name: str | None = None
    description: str | None = None
    pause_on_credits_exhausted: bool | None = Field(
        default=None,
        description=(
            f"{_PAUSE_ON_CREDITS_EXHAUSTED_DESCRIPTION} On update, an omitted value keeps the stored choice. "
            "Not available for a one-time schedule."
        ),
    )
    # Dark until release. On update an omitted field keeps the schedule's machine and an explicit null clears it.
    desktop_machine_id: SkipJsonSchema[str | None] = Field(default=None, min_length=1, max_length=255, exclude=True)

    @field_validator("first_fire_at", "run_at")
    @classmethod
    def _instant_in_range(cls, value: datetime | None, info: ValidationInfo) -> datetime | None:
        if value is None:
            return None
        try:
            anchor = as_utc(value).replace(microsecond=0)
        except OverflowError:
            anchor = None
        latest = LATEST_RUN_AT if info.field_name == "run_at" else LATEST_FIRST_FIRE_AT
        if anchor is None or anchor > latest:
            raise ValueError(f"{info.field_name} must be no later than {latest.isoformat()}")
        return anchor

    @model_validator(mode="after")
    def _exactly_one_cadence(self) -> Self:
        cadences = [self.cron_expression, self.interval_seconds, self.run_at]
        if sum(cadence is not None for cadence in cadences) != 1:
            raise ValueError("Set exactly one of cron_expression, interval_seconds or run_at")
        if self.first_fire_at is not None and self.interval_seconds is None:
            raise ValueError("first_fire_at requires interval_seconds")
        if self.run_at is not None and self.enabled is False:
            raise ValueError("A one-time schedule cannot be disabled; cancel it or change run_at instead")
        if self.run_at is not None and self.pause_on_credits_exhausted:
            raise ValueError("pause_on_credits_exhausted does not apply to a one-time schedule")
        return self
