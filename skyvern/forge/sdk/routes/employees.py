from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Response

from skyvern.forge import app
from skyvern.forge.sdk.employees import responsibilities, service
from skyvern.forge.sdk.employees.budget import is_used_up, next_budget_at, this_month
from skyvern.forge.sdk.routes.routers import base_router
from skyvern.forge.sdk.schemas.employees import (
    ChangeEmployeeRequest,
    Employee,
    EmployeeActivity,
    EmployeesResponse,
    EntriesResponse,
    EntryResponse,
    MessageRequest,
    SaveResponsibilitiesRequest,
    StoredEmployee,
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


async def _to_change(person: _Person, employee_id: str) -> StoredEmployee:
    employee = await _stored(person, employee_id)
    if not await app.AGENT_FUNCTION.can_change_employee(person.principal, employee.created_by):
        raise HTTPException(403, f"Only admins and the person who trained {employee.first_name} can change this.")
    return employee


def _activity(employee: StoredEmployee, credits_used: int) -> EmployeeActivity:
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
    return EmployeeActivity(state="asleep")


async def _shown(person: _Person, employees: list[StoredEmployee]) -> list[Employee]:
    can_change = {
        user_id: await app.AGENT_FUNCTION.can_change_employee(person.principal, user_id)
        for user_id in {employee.created_by for employee in employees}
    }
    credits_used = await app.DATABASE.employees.credits_used_this_month(person.organization_id, employees)
    return [
        Employee(
            **employee.model_dump(),
            activity=_activity(employee, credits_used.get(employee.employee_id, 0)),
            needs=[],
            credits_used_this_month=credits_used.get(employee.employee_id),
            company_name=person.company_name,
            can_change=can_change[employee.created_by],
        )
        for employee in employees
    ]


async def _newest(person: _Person, employee_id: str) -> Employee:
    [employee] = await _shown(person, [await _stored(person, employee_id)])
    return employee


@base_router.get("/employees", include_in_schema=False)
async def list_employees(person: Person) -> EmployeesResponse:
    employees = await app.DATABASE.employees.list_employees(person.organization_id)
    return EmployeesResponse(employees=await _shown(person, employees), questions=[])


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
    [shown] = await _shown(person, [employee])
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


@base_router.post("/employees/{employee_id}/messages", include_in_schema=False)
async def send_employee_message(employee_id: str, request: MessageRequest, person: Person) -> EntryResponse:
    employee = await _stored(person, employee_id)
    return EntryResponse(entry=await service.send_message(employee, person.user_id, request))


@base_router.get("/employees/{employee_id}/entries", include_in_schema=False)
async def list_employee_entries(
    employee_id: str,
    person: Person,
    limit: Annotated[int, Query(ge=1)] = 50,
    before: str | None = None,
    after: str | None = None,
) -> EntriesResponse:
    employee = await _stored(person, employee_id)
    entries, has_more = await app.DATABASE.employees.list_entries(employee, limit=limit, before=before, after=after)
    return EntriesResponse(entries=entries, has_more=has_more)
