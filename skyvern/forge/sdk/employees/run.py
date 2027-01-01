"""What an employee's run does around its agent block: may it start, what does the model get, how did it end."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel

from skyvern.forge import app
from skyvern.forge.sdk.db.enums import WorkflowRunStatus, WorkflowRunTriggerType
from skyvern.forge.sdk.db.repositories.employees import RunOutcome
from skyvern.forge.sdk.employees.budget import Month
from skyvern.forge.sdk.employees.prompt import MAX_ENTRIES, MAX_NEW_RESULTS, EmployeePrompt, employee_prompt
from skyvern.forge.sdk.schemas.employees import EMPLOYEE, SKYVERN, NewQuestion, StoredEmployee
from skyvern.schemas.workflows import WorkflowStatus
from skyvern.utils.contained_effects import contained_effect

if TYPE_CHECKING:
    from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowRun

# A run's inputs are copied into other systems, so they're ids only.
EMPLOYEE_INPUT = "employee_id"
CASE_INPUT = "case_id"

# The run page leaves this part out too (failureReasonFormat.ts): it only says which step failed. It stands there once
# more for each agent that another one has started.
_STEP_FAILED = re.compile(r"^(?:\w+ block (?:failed|terminated|timed out)\.\s*(?:failure )?reason:\s*)+", re.IGNORECASE)


class _Answer(BaseModel):
    said: str
    notes: str
    # An answer from before there were questions doesn't have these.
    questions: list[NewQuestion] = []
    closes: list[str] = []


class _Output(BaseModel):
    output: _Answer


def why_failed(failure_reason: str | None) -> str:
    """Why a run has failed, without the words that Skyvern puts in front."""
    return _STEP_FAILED.sub("", failure_reason or "").removeprefix("The model called fail: ").strip()


async def refusal_of_employee_run(workflow: Workflow, workflow_run: WorkflowRun) -> str | None:
    """Why a run of an employee's agent must end before its first step. None for every other agent."""
    if workflow.status != WorkflowStatus.auto_generated:
        return None
    employees = app.DATABASE.employees
    employee = await employees.get_employee_of_agent(workflow.organization_id, workflow.workflow_permanent_id)
    if employee is None:
        return None
    name = employee.first_name
    if workflow_run.trigger_type != WorkflowRunTriggerType.employee:
        return f"This agent belongs to {name}. Send {name} a message instead."
    if employee.status != "active":
        return f"{name} was removed." if employee.status == "archived" else f"{name} is paused."
    workflow_run_id = workflow_run.workflow_run_id
    case = await employees.get_case_of_run(workflow.organization_id, workflow_run_id)
    if case is None:
        return "Nothing new in this case."
    last_run_id = await employees.last_reader(case)
    if last_run_id and last_run_id != workflow_run_id:
        # That run may have ended just now, and its reply must be in the case before this one reads it.
        await settle_employee_run(last_run_id, workflow.organization_id)
    if not await employees.has_news(case, workflow_run_id):
        return "Nothing new in this case."
    if not await app.AGENT_FUNCTION.employees_enabled(workflow.organization_id):
        # Maybe only the lookup of the flag failed. The job starts the case again once the flag is on.
        await employees.set_case_waiting(employee, case.case_id)
        return f"{name} is switched off for this account."
    # A run that has opened its case before goes on, whatever the budget is now.
    if last_run_id != workflow_run_id and (month := await wait_for_budget(employee, case.case_id)):
        return f"{name}'s budget for {month.name} is used up."
    return None


async def wait_for_budget(employee: StoredEmployee, case_id: str) -> Month | None:
    """The month whose budget is used up, so the case waits. None if a run may start."""
    month = await app.DATABASE.employees.wait_for_budget(employee, case_id)
    if month:
        app.AGENT_FUNCTION.employee_budget_used_up(employee, month)
    return month


async def open_employee_case(workflow_run_id: str, organization_id: str | None) -> EmployeePrompt | None:
    """What the model gets in an employee's run; what was new in the case counts as read from then on. None if the run
    isn't an employee's, which only its trigger decides, because no request can set that one."""
    run = await app.DATABASE.workflow_runs.get_workflow_run(workflow_run_id, organization_id)
    if run is None or run.trigger_type != WorkflowRunTriggerType.employee:
        return None
    employees = app.DATABASE.employees
    # The newest responsibilities count. This run may have waited, and its agent holds the ones from before.
    employee = await employees.get_employee_of_agent(run.organization_id, run.workflow_permanent_id)
    case = await employees.get_case_of_run(run.organization_id, workflow_run_id)
    organization = await app.DATABASE.organizations.get_organization(run.organization_id)
    if employee is None or case is None or organization is None or case.employee_id != employee.employee_id:
        raise ValueError("The case of this run doesn't belong to the employee who runs it.")
    opened = await employees.open_case(case, workflow_run_id, earlier=MAX_ENTRIES, results=MAX_NEW_RESULTS)
    return employee_prompt(
        employee,
        company=organization.organization_name,
        notes=case.notes,
        earlier=opened.earlier,
        new=opened.new,
        older_results=opened.older_results,
        questions=opened.questions,
        now=datetime.now(UTC),
    )


async def settle_employee_run(workflow_run_id: str, organization_id: str) -> None:
    """Write into the case how a run ended; a second call changes nothing. A failure, for example when a run's output
    has been wiped since, stops neither the caller nor the next run."""
    with contained_effect("settle employee run", workflow_run_id=workflow_run_id, organization_id=organization_id):
        run = await app.DATABASE.workflow_runs.get_workflow_run(workflow_run_id, organization_id)
        case = await app.DATABASE.employees.get_case_of_run(organization_id, workflow_run_id)
        if run is None or case is None or not run.status.is_final():
            return
        await app.DATABASE.employees.settle_run(case, workflow_run_id, await _outcome(run, case.employee_id))


async def _outcome(run: WorkflowRun, employee_id: str) -> RunOutcome | None:
    if run.status == WorkflowRunStatus.canceled:
        return None
    if run.status == WorkflowRunStatus.completed:
        # Each tool call that runs a block stores an output too. This leaves those out.
        [(_, output)] = await app.WORKFLOW_SERVICE.get_output_parameter_workflow_run_output_parameter_tuples(
            run.workflow_id, run.workflow_run_id
        )
        answer = _Output.model_validate(output.value).output
        return RunOutcome(
            "done",
            written_by=EMPLOYEE,
            text=answer.said.strip(),
            notes=answer.notes.strip(),
            questions=answer.questions,
            closes=answer.closes,
        )
    employee = await app.DATABASE.employees.get_employee(run.organization_id, employee_id)
    if employee is None:
        return None
    name = employee.first_name
    reason = why_failed(run.failure_reason)
    if reason and not reason.endswith((".", "!", "?")):
        reason += "."
    sentences = f"{name} couldn't finish this.", reason, f"You can ask {name} to try again."
    return RunOutcome("error", written_by=SKYVERN, text=" ".join(filter(None, sentences)))
