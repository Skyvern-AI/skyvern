"""What a person does with an employee, and what wakes one."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import structlog
from fastapi import HTTPException

from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.permissions.permission_checker_factory import PermissionCheckerFactory
from skyvern.forge.sdk.core.run_submission_gate import run_submission_slot
from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
from skyvern.forge.sdk.employees.agent import organization_of, save_agent
from skyvern.forge.sdk.employees.responsibilities import one_line, skyverns_line, understand
from skyvern.forge.sdk.employees.run import CASE_INPUT, EMPLOYEE_INPUT
from skyvern.forge.sdk.schemas.employees import (
    EMPLOYEE,
    OUTSIDE,
    SKYVERN,
    CaseKind,
    ChangeEmployeeRequest,
    EmployeeCase,
    EmployeeEntry,
    EmployeeStatus,
    EntryKind,
    LineHeading,
    MessageRequest,
    Responsibilities,
    ResponsibilityLine,
    SaveResponsibilitiesRequest,
    StoredEmployee,
    TrainRequest,
)
from skyvern.forge.sdk.services.request_principal import RequestPrincipal
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRequestBody
from skyvern.forge.sdk.workflow.schedules import validate_timezone_name
from skyvern.services import run_service, workflow_service

LOG = structlog.get_logger()


def _persons_line(heading: LineHeading, text: str, line_id: str | None = None) -> ResponsibilityLine:
    text = one_line(text)
    if not text:
        raise HTTPException(422, "A line can't be empty.")
    return ResponsibilityLine(id=line_id or uuid4().hex, heading=heading, text=text, added_by="person")


def _check_time_zone(time_zone: str) -> None:
    try:
        validate_timezone_name(time_zone)
    except ValueError as e:
        raise HTTPException(422, "This time zone doesn't exist.") from e


async def train(organization_id: str, user_id: str, request: TrainRequest) -> str:
    _check_time_zone(request.time_zone)
    name = one_line(request.name or "") or "Maya R."
    title = one_line(request.title or "")
    lines = request.lines or []
    settled: dict[str, str | None] = {}
    if request.lines is None and request.description and request.description.strip():
        understood = await understand(organization_id, request.description, name.split()[0])
        title = title or understood.title
        lines = understood.lines
        settled = understood.settled
    saved_lines = [_persons_line(line.heading, line.text) for line in lines]
    saved_lines.append(
        ResponsibilityLine(id=uuid4().hex, heading="asks_first", text=skyverns_line(settled), added_by="skyvern")
    )
    return await app.DATABASE.employees.create_employee(
        organization_id,
        name=name,
        title=title or "Assistant",
        picture_key=request.picture_key or "maya",
        role_id=request.role_id,
        time_zone=request.time_zone,
        lines=saved_lines,
        created_by=user_id,
    )


async def change(employee: StoredEmployee, request: ChangeEmployeeRequest) -> None:
    changes = request.model_dump(exclude_none=True)
    if request.time_zone is not None:
        _check_time_zone(request.time_zone)
    if request.name is not None:
        changes["name"] = one_line(request.name) or employee.name
    if request.title is not None:
        changes["title"] = one_line(request.title) or employee.title
    await app.DATABASE.employees.change_employee(employee, changes)
    try:
        await start_due_cases(employee)
    except Exception:
        # The change is saved, and the job starts these cases within a minute.
        LOG.warning(
            "Failed to start what waited for an employee's budget",
            organization_id=employee.organization_id,
            employee_id=employee.employee_id,
            exc_info=True,
        )


async def save_responsibilities(
    employee: StoredEmployee, user_id: str, request: SaveResponsibilitiesRequest
) -> Responsibilities | None:
    """What this request saved. None if somebody else has saved a newer version."""
    if request.expected_version != employee.responsibilities.version:
        return None
    before = {line.id: line for line in employee.responsibilities.lines}
    lines = []
    for edited in request.lines:
        old = before.pop(edited.id, None) if edited.id else None
        line = _persons_line(edited.heading, edited.text, old.id if old else None)
        lines.append(old if old and (old.heading, old.text) == (line.heading, line.text) else line)
    if lines == employee.responsibilities.lines:
        return employee.responsibilities
    saved = await app.DATABASE.employees.save_responsibilities(
        employee, lines=lines, expected_version=request.expected_version, saved_by=user_id
    )
    if saved and employee.workflow_permanent_id:
        # A run that has waited works by these lines at once, and only the agent's versions keep older ones.
        await save_agent(employee.model_copy(update={"responsibilities": saved}))
    return saved


async def start(employee: StoredEmployee, user_id: str) -> None:
    if employee.status != "training":
        return
    if not any(line.heading == "does" for line in employee.responsibilities.lines):
        raise HTTPException(422, f"Tell {employee.first_name} what to do first.")
    await save_agent(employee)
    await _go_on(employee, user_id, only_from="training")


async def resume(employee: StoredEmployee, user_id: str) -> None:
    await _go_on(employee, user_id, only_from="paused")


async def _go_on(employee: StoredEmployee, user_id: str, *, only_from: EmployeeStatus) -> None:
    if not await app.DATABASE.employees.set_status(employee, "active", only_from=[only_from]):
        return
    errors = []
    for case_id in await app.DATABASE.employees.case_ids_with_unread(employee):
        try:
            await _start_run(employee, case_id, created_by=user_id)
        except Exception as e:
            # The other cases get their run all the same.
            errors.append(e)
    if errors:
        raise errors[0]


async def pause(employee: StoredEmployee) -> None:
    """A run that goes on right now finishes. The ones that wait end at their start."""
    await app.DATABASE.employees.set_status(employee, "paused", only_from=["active"])


async def archive(employee: StoredEmployee, principal: RequestPrincipal) -> None:
    await app.DATABASE.employees.set_status(employee, "archived", only_from=["training", "active", "paused"])
    for workflow_run_id in await app.DATABASE.employees.open_run_ids(employee):
        await run_service.cancel_workflow_run(workflow_run_id, employee.organization_id, audit_actor=principal)


async def send_message(employee: StoredEmployee, user_id: str, request: MessageRequest) -> EmployeeEntry:
    return await wake(
        employee,
        # Erasing one person's data finds their chat by this key (cloud_docs/data-retention/PER_SUBJECT_ERASURE.md).
        case_key=f"chat:{user_id}",
        case_kind="chat",
        entry_kind="message",
        written_by=user_id,
        text=request.text,
        # The page finds the message that it has just sent by this.
        data={"client_id": str(request.client_id)},
        dedupe_key=f"message:{request.client_id}",
    )


async def wake(
    employee: StoredEmployee,
    *,
    case_key: str,
    case_kind: CaseKind,
    entry_kind: EntryKind,
    written_by: str,
    text: str,
    data: dict[str, Any] | None,
    dedupe_key: str,
) -> EmployeeEntry:
    """Put something new into a case, and start a run that reads it. An employee who isn't active reads it later."""
    entry, is_new, is_active = await app.DATABASE.employees.add_entry(
        employee,
        case_key=case_key,
        case_kind=case_kind,
        entry_kind=entry_kind,
        written_by=written_by,
        text=text,
        data=data,
        dedupe_key=dedupe_key,
    )
    if is_active and (
        is_new
        # The first try may have ended before its run could start.
        or (entry.read_by_run_id is None and not await app.DATABASE.employees.open_run_ids(employee, entry.case_id))
    ):
        person = None if written_by in (EMPLOYEE, SKYVERN, OUTSIDE) else written_by
        await _start_run(employee, entry.case_id, created_by=person)
    return entry


async def start_due_cases(employee: StoredEmployee | None = None) -> dict[str, int]:
    """Go on with what has waited for the budget and is due, for one employee or for all."""
    cases = await app.DATABASE.employees.take_due_cases(employee)
    ten_at_once = asyncio.Semaphore(10)

    async def start_case(case: EmployeeCase) -> bool:
        async with ten_at_once:
            try:
                owner = await app.DATABASE.employees.get_employee(case.organization_id, case.employee_id)
                if (
                    owner
                    and owner.status == "active"
                    and await app.AGENT_FUNCTION.employees_enabled(case.organization_id)
                ):
                    await _start_run(owner, case.case_id, created_by=None)
            except Exception:
                LOG.warning(
                    "Failed to start an employee's case that waited for the budget",
                    organization_id=case.organization_id,
                    employee_id=case.employee_id,
                    case_id=case.case_id,
                    exc_info=True,
                )
                return False
            return True

    started = await asyncio.gather(*(start_case(case) for case in cases))
    return {"due": len(cases), "failed": started.count(False)}


async def _start_run(employee: StoredEmployee, case_id: str, *, created_by: str | None) -> None:
    if await app.DATABASE.employees.wait_for_budget(employee, case_id):
        return
    organization_id = employee.organization_id
    try:
        agent = await save_agent(employee)
        organization = await organization_of(employee)
        await PermissionCheckerFactory.get_instance().check(organization, browser_session_id=None)
        await app.RATE_LIMITER.rate_limit_submit_run(organization_id)
        async with run_submission_slot(organization_id):
            with skyvern_context.scoped(skyvern_context.SkyvernContext()):
                run = await workflow_service.run_workflow(
                    workflow_id=agent.workflow_permanent_id,
                    # Another version may be newer, but only this one is what the employee's order says.
                    version=agent.version,
                    organization=organization,
                    workflow_request=WorkflowRequestBody(
                        data={EMPLOYEE_INPUT: employee.employee_id, CASE_INPUT: case_id}
                    ),
                    trigger_type=WorkflowRunTriggerType.employee,
                    created_by=created_by,
                )
    except Exception:
        await app.DATABASE.employees.set_case_failed(employee, case_id)
        raise
    # Not earlier: if this process dies before the run is taken, a case that waited for the budget is still due.
    await app.DATABASE.employees.set_case_working(employee, case_id, run.workflow_run_id)
