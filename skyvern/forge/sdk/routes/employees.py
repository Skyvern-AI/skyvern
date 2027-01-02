from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query, Response

from skyvern.forge import app
from skyvern.forge.sdk.employees import responsibilities, service
from skyvern.forge.sdk.employees.budget import is_used_up, next_budget_at, this_month
from skyvern.forge.sdk.routes.routers import base_router
from skyvern.forge.sdk.schemas.employees import (
    AnswerRequest,
    ChangeEmployeeRequest,
    Employee,
    EmployeeActivity,
    EmployeeQuestion,
    EmployeesResponse,
    EntriesResponse,
    EntryResponse,
    FollowedAgent,
    MessageRequest,
    SaveResponsibilitiesRequest,
    StoredEmployee,
    StoredQuestion,
    Suggestion,
    SuggestRequest,
    TrainRequest,
)
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.services.request_principal import (
    RequestPrincipal,
    get_request_principal,
    interactive_human_user_id,
)
from skyvern.utils.contained_effects import contained_effect


@dataclass(frozen=True)
class _Person:
    organization_id: str
    company_name: str
    user_id: str
    principal: RequestPrincipal


async def _signed_in(
    response: Response, organization: Annotated[Organization, Depends(org_auth_service.get_current_org)]
) -> _Person:
    organization_id = organization.organization_id
    # Cloud asks this before its role check too. An open source server asks only here.
    if not await app.AGENT_FUNCTION.employees_enabled(organization_id):
        raise HTTPException(404)
    principal = get_request_principal()
    user_id = interactive_human_user_id(principal, organization_id)
    if principal is None or user_id is None:
        raise HTTPException(403, "Only a person who's signed in can do this.")
    response.headers["Cache-Control"] = "no-store"
    return _Person(organization_id, organization.organization_name, user_id, principal)


Person = Annotated[_Person, Depends(_signed_in)]


async def _stored(person: _Person, employee_id: str) -> StoredEmployee:
    employee = await app.DATABASE.employees.get_employee(person.organization_id, employee_id)
    if employee is None:
        raise HTTPException(404, "There's no such employee.")
    return employee


async def _to_change(person: _Person, employee_id: str, to: Literal["change", "answer"] = "change") -> StoredEmployee:
    employee = await _stored(person, employee_id)
    if not await app.AGENT_FUNCTION.can_change_employee(person.principal, employee.created_by):
        raise HTTPException(403, f"Only admins and the person who trained {employee.first_name} can {to} this.")
    return employee


def _too_late(question: StoredQuestion, first_name: str) -> str:
    if question.status == "expired":
        return f"Nobody answered in time, so {first_name} has canceled this."
    if question.status == "replaced":
        return f"{first_name} doesn't need an answer anymore."
    return "Somebody has already answered this."


def _activity(
    employee: StoredEmployee, credits_used: int, *, asks: bool, can_answer: bool, next_start: datetime | None
) -> EmployeeActivity:
    if employee.status == "training":
        return EmployeeActivity(state="training")
    if employee.working:
        return EmployeeActivity(state="working")
    if employee.status != "active":
        return EmployeeActivity(state="paused")
    if is_used_up(credits_used, employee.monthly_budget_credits):
        return EmployeeActivity(
            state="waiting",
            text="Waiting for a higher budget",
            until=next_budget_at(employee.monthly_budget_credits, this_month(employee.time_zone)),
        )
    if asks:
        return EmployeeActivity(state="waiting", text=None if can_answer else "Waiting for an answer")
    return EmployeeActivity(state="asleep", until=next_start)


async def _next_starts(
    organization_id: str, followed: Mapping[str, Sequence[FollowedAgent]]
) -> dict[str, datetime | None]:
    """For each employee, when the first of the agents that it follows starts by itself again."""
    now = datetime.now(UTC)
    starts: dict[str, datetime | None] = {}
    for employee_id, agents in followed.items():
        runs: list[datetime] = []
        for agent in agents:
            for schedule in await app.DATABASE.schedules.get_workflow_schedules(
                agent.workflow_permanent_id, organization_id
            ):
                if schedule.enabled:
                    # One broken schedule doesn't take the page of all employees with it.
                    with contained_effect("next start of a followed agent", schedule_id=schedule.workflow_schedule_id):
                        runs += [run for run in schedule.next_runs(count=1) if run > now]
        starts[employee_id] = min(runs, default=None)
    return starts


async def _shown(person: _Person, employees: list[StoredEmployee]) -> EmployeesResponse:
    """With the open questions that this person may answer."""
    can_change = {
        user_id: await app.AGENT_FUNCTION.can_change_employee(person.principal, user_id)
        for user_id in {employee.created_by for employee in employees}
    }
    credits_used = await app.DATABASE.employees.credits_used_this_month(person.organization_id, employees)
    questions = await app.DATABASE.employees.open_questions(
        person.organization_id, [employee.employee_id for employee in employees]
    )
    followed = await app.AGENT_FUNCTION.followed_agents(person.organization_id, employees)
    next_starts = await _next_starts(person.organization_id, followed)
    asking = {question.employee_id for question in questions}
    may_answer = {employee.employee_id for employee in employees if can_change[employee.created_by]}
    return EmployeesResponse(
        employees=[
            Employee(
                **employee.model_dump(),
                activity=_activity(
                    employee,
                    credits_used.get(employee.employee_id, 0),
                    asks=employee.employee_id in asking,
                    can_answer=employee.employee_id in may_answer,
                    next_start=next_starts.get(employee.employee_id),
                ),
                needs=[],
                followed_agents=followed.get(employee.employee_id, []),
                credits_used_this_month=credits_used.get(employee.employee_id),
                company_name=person.company_name,
                can_change=can_change[employee.created_by],
            )
            for employee in employees
        ],
        questions=[_shown_question(question) for question in questions if question.employee_id in may_answer],
    )


def _shown_question(question: StoredQuestion) -> EmployeeQuestion:
    return EmployeeQuestion(**question.model_dump(), can_answer=True)


async def _newest(person: _Person, employee_id: str) -> Employee:
    [employee] = (await _shown(person, [await _stored(person, employee_id)])).employees
    return employee


@base_router.get("/employees", include_in_schema=False)
async def list_employees(person: Person) -> EmployeesResponse:
    return await _shown(person, await app.DATABASE.employees.list_employees(person.organization_id))


@base_router.post("/employees", include_in_schema=False)
async def train_employee(request: TrainRequest, person: Person) -> Employee:
    return await _newest(person, await service.train(person.organization_id, person.user_id, request))


@base_router.get("/employees/{employee_id}", include_in_schema=False)
async def get_employee(employee_id: str, person: Person) -> Employee:
    return await _newest(person, employee_id)


@base_router.patch("/employees/{employee_id}", include_in_schema=False)
async def change_employee(employee_id: str, request: ChangeEmployeeRequest, person: Person) -> Employee:
    await service.change(await _to_change(person, employee_id), request)
    return await _newest(person, employee_id)


@base_router.put("/employees/{employee_id}/responsibilities", include_in_schema=False)
async def save_employee_responsibilities(
    employee_id: str, request: SaveResponsibilitiesRequest, person: Person
) -> Employee:
    employee = await _to_change(person, employee_id)
    saved = await service.save_responsibilities(employee, person.user_id, request)
    if saved is None:
        newest = await _newest(person, employee_id)
        message = "Somebody else changed this a moment ago. Here's the new version."
        raise HTTPException(409, {"message": message, "employee": newest.model_dump(mode="json")})
    # The newest version may be a colleague's by now, and the page would take it for its own.
    employee.responsibilities = saved
    [shown] = (await _shown(person, [employee])).employees
    return shown


@base_router.post("/employees/{employee_id}/responsibilities/suggest", include_in_schema=False)
async def suggest_employee_responsibilities(employee_id: str, request: SuggestRequest, person: Person) -> Suggestion:
    return await responsibilities.suggest(await _to_change(person, employee_id), request)


@base_router.post("/employees/{employee_id}/start", include_in_schema=False)
async def start_employee(employee_id: str, person: Person) -> Employee:
    await service.start(await _to_change(person, employee_id), person.user_id)
    return await _newest(person, employee_id)


@base_router.post("/employees/{employee_id}/pause", include_in_schema=False)
async def pause_employee(employee_id: str, person: Person) -> Employee:
    await service.pause(await _to_change(person, employee_id))
    return await _newest(person, employee_id)


@base_router.post("/employees/{employee_id}/resume", include_in_schema=False)
async def resume_employee(employee_id: str, person: Person) -> Employee:
    await service.resume(await _to_change(person, employee_id), person.user_id)
    return await _newest(person, employee_id)


@base_router.post("/employees/{employee_id}/archive", include_in_schema=False)
async def archive_employee(employee_id: str, person: Person) -> Employee:
    await service.archive(await _to_change(person, employee_id), person.principal)
    return await _newest(person, employee_id)


@base_router.put("/employees/{employee_id}/followed-agents/{workflow_permanent_id}", include_in_schema=False)
async def follow_agent(employee_id: str, workflow_permanent_id: str, person: Person) -> Employee:
    await service.follow_agent(await _to_change(person, employee_id), person.principal, workflow_permanent_id)
    return await _newest(person, employee_id)


@base_router.delete("/employees/{employee_id}/followed-agents/{workflow_permanent_id}", include_in_schema=False)
async def unfollow_agent(employee_id: str, workflow_permanent_id: str, person: Person) -> Employee:
    await app.AGENT_FUNCTION.unfollow_agents(await _to_change(person, employee_id), workflow_permanent_id)
    return await _newest(person, employee_id)


@base_router.post("/employees/{employee_id}/messages", include_in_schema=False)
async def send_employee_message(employee_id: str, request: MessageRequest, person: Person) -> EntryResponse:
    if request.question_id:
        employee, may_answer = await _to_change(person, employee_id, "answer"), True
    else:
        employee = await _stored(person, employee_id)
        may_answer = await app.AGENT_FUNCTION.can_change_employee(person.principal, employee.created_by)
    entry = await service.send_message(employee, person.user_id, request, may_answer=may_answer)
    return EntryResponse(entry=entry)


@base_router.post("/employee-questions/{question_id}/answer", include_in_schema=False)
async def answer_employee_question(question_id: str, request: AnswerRequest, person: Person) -> EmployeeQuestion:
    question = await app.DATABASE.employees.get_question(person.organization_id, question_id)
    if question is None:
        raise HTTPException(404, "There's no such question.")
    employee = await _to_change(person, question.employee_id, "answer")
    if question.kind == "free":
        raise HTTPException(422, "Answer this question in words.")
    question, counts = await service.answer(employee, question, request.answer, person.user_id)
    shown = _shown_question(question)
    if not counts:
        message = _too_late(question, employee.first_name)
        raise HTTPException(409, {"message": message, "question": shown.model_dump(mode="json")})
    return shown


@base_router.get("/employees/{employee_id}/entries", include_in_schema=False)
async def list_employee_entries(
    employee_id: str,
    person: Person,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before: str | None = None,
    after: str | None = None,
) -> EntriesResponse:
    employee = await _stored(person, employee_id)
    entries, has_more = await app.DATABASE.employees.list_entries(employee, limit=limit, before=before, after=after)
    return EntriesResponse(entries=entries, has_more=has_more)
