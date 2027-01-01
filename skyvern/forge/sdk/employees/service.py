"""What a person does with an employee, and what wakes one."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any, Literal
from uuid import uuid4

import structlog
from fastapi import HTTPException

from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.permissions.permission_checker_factory import PermissionCheckerFactory
from skyvern.forge.sdk.core.run_submission_gate import run_submission_slot
from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
from skyvern.forge.sdk.db.repositories.employees import AddedEntry
from skyvern.forge.sdk.employees.agent import organization_of, save_agent
from skyvern.forge.sdk.employees.agents import reason_text, result_text
from skyvern.forge.sdk.employees.prompt import talk_with_questions
from skyvern.forge.sdk.employees.questions import answers, one_line, quoted
from skyvern.forge.sdk.employees.responsibilities import ask_model, skyverns_line, understand
from skyvern.forge.sdk.employees.run import CASE_INPUT, EMPLOYEE_INPUT, wait_for_budget, why_failed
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
    StoredQuestion,
    TrainRequest,
)
from skyvern.forge.sdk.services.request_principal import RequestPrincipal
from skyvern.forge.sdk.workflow.models.block import get_all_blocks
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRequestBody
from skyvern.forge.sdk.workflow.schedules import validate_timezone_name
from skyvern.forge.sdk.workflow.service import redacted_input_values_for_stored_run
from skyvern.schemas.workflows import WorkflowStatus
from skyvern.services import run_service, workflow_service
from skyvern.utils.contained_effects import contained_effect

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
    changed = employee.model_copy(update=changes)
    if changed.reminder_minutes >= changed.cancel_minutes:
        raise HTTPException(422, f"The reminder has to come before {changed.first_name} cancels the task.")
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
    await app.AGENT_FUNCTION.unfollow_agents(employee)
    for workflow_run_id in await app.DATABASE.employees.open_run_ids(employee):
        await run_service.cancel_workflow_run(workflow_run_id, employee.organization_id, audit_actor=principal)


async def follow_agent(employee: StoredEmployee, principal: RequestPrincipal, workflow_permanent_id: str) -> None:
    """From now on, the employee reads how each run of this agent ends, and what it gave back."""
    if employee.status == "archived":
        raise HTTPException(404, "There's no such employee.")
    agent = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id, organization_id=employee.organization_id
    )
    if agent is None or agent.status == WorkflowStatus.auto_generated:
        raise HTTPException(404, "There's no such agent.")
    # Before the start, the employee has no agent of its own yet.
    employee.workflow_permanent_id = (await save_agent(employee)).workflow_permanent_id
    await app.AGENT_FUNCTION.follow_agent(principal, employee, workflow_permanent_id)


async def agent_finished(employee: StoredEmployee, user_id: str, run: Mapping[str, Any]) -> None:
    """Let the employee read how a run of an agent that it follows has ended; the same run again changes nothing. `run`
    is the event `agent_run_finished`, and `user_id` whoever had the employee follow this agent."""
    ended = "done" if run["outcome"] == "succeeded" else run["outcome"]
    agent = await app.DATABASE.workflows.get_workflow_for_workflow_run(
        run["run_id"], employee.organization_id, filter_deleted=False
    )
    steps = get_all_blocks(agent.workflow_definition.blocks) if agent else []
    redacted = await redacted_input_values_for_stored_run(run["run_id"])
    await wake(
        employee,
        case_key=f"chat:{user_id}",
        case_kind="chat",
        entry_kind="agent_finished",
        written_by=SKYVERN,
        text=result_text(run["output"], [step.output_parameter.key for step in steps], redacted),
        data={
            "agent": run["workflow_title"] or "Untitled agent",
            "workflow_permanent_id": run["workflow_permanent_id"],
            "workflow_run_id": run["run_id"],
            "ended": ended,
            "reason": None if ended == "done" else reason_text(why_failed(run["failure_reason"])) or None,
            "left_out": run["output_truncated"],
        },
        dedupe_key=f"agent_finished:{run['run_id']}",
    )


async def send_message(
    employee: StoredEmployee, user_id: str, request: MessageRequest, *, may_answer: bool
) -> EmployeeEntry:
    """What the text has become: an answer to something that the employee has asked, or a message."""
    found = await _what_it_answers(employee, request) if may_answer else []
    if found:
        added = await app.DATABASE.employees.answer_in_words(
            employee,
            found,
            user_id,
            text=request.text,
            client_id=str(request.client_id),
            picked=request.question_id is not None,
        )
        # One text can answer questions of several cases, and each of them goes on.
        for one in {one.entry.case_id: one for one in added}.values():
            await _start_run_for(employee, one)
        if added:
            return added[0].entry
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


async def _what_it_answers(
    employee: StoredEmployee, request: MessageRequest
) -> list[tuple[str, Literal["yes", "no", "words"]]]:
    """The open questions that this text answers, by id. If the person hasn't picked one, an AI finds out, but never the
    one that works in a run: what it reads there could then write a yes."""
    employees = app.DATABASE.employees
    questions = await employees.open_questions(employee.organization_id, [employee.employee_id])
    if request.question_id:
        picked = [question for question in questions if question.question_id == request.question_id]
        return [(question.question_id, "no" if question.step else "words") for question in picked]
    if not questions or await employees.has_entry(employee, f"message:{request.client_id}"):
        return []
    talk, numbered = talk_with_questions(employee, await employees.newest_talk(employee, limit=10), questions)
    try:
        found = await ask_model(
            employee.organization_id,
            "employee-question-answer",
            lambda answer: answers(answer, numbered),
            first_name=employee.first_name,
            talk=talk,
            text=quoted(request.text),
        )
    except HTTPException:
        return []
    return [(question.question_id, said) for question, said in found]


async def answer(
    employee: StoredEmployee, question: StoredQuestion, said: Literal["yes", "no"], user_id: str
) -> tuple[StoredQuestion, bool]:
    """The question as it is now, and whether this answer counts. If its run can't start, the answer counts all the
    same, and the job tries again."""
    newest, added = await app.DATABASE.employees.answer_question(question, said, user_id)
    if added:
        await _start_run_for(employee, added)
    return newest, added is not None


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
    added = await app.DATABASE.employees.add_entry(
        employee,
        case_key=case_key,
        case_kind=case_kind,
        entry_kind=entry_kind,
        written_by=written_by,
        text=text,
        data=data,
        dedupe_key=dedupe_key,
    )
    await _start_run_for(employee, added)
    return added.entry


async def _start_run_for(employee: StoredEmployee, added: AddedEntry) -> None:
    entry = added.entry
    if added.employee_is_active and (
        added.is_new
        # The first try may have ended before its run could start.
        or (entry.read_by_run_id is None and not await app.DATABASE.employees.open_run_ids(employee, entry.case_id))
    ):
        person = None if entry.written_by in (EMPLOYEE, SKYVERN, OUTSIDE) else entry.written_by
        await _start_run(employee, entry.case_id, created_by=person)


async def follow_up_on_questions() -> int:
    """For the job: cancel what nobody has answered in time, and remind of the rest once, or again a minute later if the
    email fails. Returns for how many employees there was something to remind of."""
    employees = app.DATABASE.employees
    reminders = 0
    for organization_id, employee_id in await employees.with_due_questions():
        with contained_effect("follow up on questions", organization_id=organization_id, employee_id=employee_id):
            employee = await employees.get_employee(organization_id, employee_id)
            if employee is None or not await app.AGENT_FUNCTION.employees_enabled(organization_id):
                continue
            if questions := await employees.take_due_questions(employee):
                await app.AGENT_FUNCTION.remind_of_employee_questions(employee, questions)
                await employees.set_reminded(employee, questions)
                reminders += 1
    return reminders


async def start_due_cases(employee: StoredEmployee | None = None) -> dict[str, int]:
    """Go on with what waits for a run and is due, for one employee or for all."""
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
                    "Failed to start an employee's case that waits for a run",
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
    if await wait_for_budget(employee, case_id):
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
    # Not earlier: if this process dies before the run is taken, a case that waits for one is still due.
    await app.DATABASE.employees.set_case_working(employee, case_id, run.workflow_run_id)
