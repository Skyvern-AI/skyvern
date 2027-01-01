from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Any, Literal, NamedTuple

from sqlalchemy import ColumnElement, Select, exists, func, inspect, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_alchemy_db import read_retry
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.enums import WorkflowRunStatus, WorkflowRunTriggerType
from skyvern.forge.sdk.db.models import (
    Base,
    EmployeeCaseModel,
    EmployeeModel,
    EmployeeRunHistoryModel,
    WorkflowRunModel,
    WorkflowRunParameterModel,
)
from skyvern.forge.sdk.schemas.employees import (
    CaseKind,
    CaseState,
    EmployeeCase,
    EmployeeEntry,
    EmployeeStatus,
    EntryKind,
    Responsibilities,
    ResponsibilityLine,
    StoredEmployee,
)
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text
from skyvern.utils.run_data_scrub import scrub_run_json, scrub_run_text

_OPEN_RUN_STATUSES = (
    WorkflowRunStatus.created,
    WorkflowRunStatus.queued,
    WorkflowRunStatus.running,
    WorkflowRunStatus.paused,
)


class AddedEntry(NamedTuple):
    entry: EmployeeEntry
    is_new: bool
    employee_is_active: bool


class RunOutcome(NamedTuple):
    state: Literal["done", "error"]
    written_by: str
    text: str
    # An error keeps the notes that the case has.
    notes: str = ""


def _columns(row: Base) -> dict[str, Any]:
    """Without the deferred columns, such as a picture: reading one here, outside of the session, raises."""
    return {column.key: getattr(row, column.key) for column in inspect(row).mapper.column_attrs if not column.deferred}


def _employees(organization_id: str) -> Select[tuple[EmployeeModel, bool]]:
    working = exists().where(
        EmployeeCaseModel.organization_id == EmployeeModel.organization_id,
        EmployeeCaseModel.employee_id == EmployeeModel.employee_id,
        EmployeeCaseModel.state == "working",
    )
    return select(EmployeeModel, working).where(
        EmployeeModel.organization_id == organization_id, EmployeeModel.deleted_at.is_(None)
    )


def _stored(row: EmployeeModel, working: bool) -> StoredEmployee:
    return StoredEmployee(**_columns(row), working=working)


def _responsibilities(version: int, lines: Sequence[ResponsibilityLine], saved_by: str) -> Responsibilities:
    return Responsibilities(version=version, lines=list(lines), saved_by=saved_by, created_at=naive_utc_now())


def _entries(organization_id: str, employee_id: str) -> Select[tuple[EmployeeRunHistoryModel, str | None]]:
    return (
        select(EmployeeRunHistoryModel, EmployeeCaseModel.title)
        .join(EmployeeCaseModel, EmployeeCaseModel.case_id == EmployeeRunHistoryModel.case_id)
        .where(
            EmployeeRunHistoryModel.organization_id == organization_id,
            EmployeeRunHistoryModel.employee_id == employee_id,
        )
    )


def _entry(row: EmployeeRunHistoryModel, case_title: str | None) -> EmployeeEntry:
    return EmployeeEntry(**_columns(row), case_title=case_title)


def _in_case(case: EmployeeCase) -> tuple[ColumnElement[bool], ...]:
    return (
        EmployeeRunHistoryModel.organization_id == case.organization_id,
        EmployeeRunHistoryModel.employee_id == case.employee_id,
        EmployeeRunHistoryModel.case_id == case.case_id,
    )


async def _locked(session: AsyncSession, organization_id: str, employee_id: str) -> EmployeeModel:
    return (
        await session.scalars(
            select(EmployeeModel)
            .where(EmployeeModel.organization_id == organization_id, EmployeeModel.employee_id == employee_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


async def _last_reader(session: AsyncSession, case: EmployeeCase) -> str | None:
    """The run that read the newest entry that came in. Entries that a run wrote itself don't count."""
    return await session.scalar(
        select(EmployeeRunHistoryModel.read_by_run_id)
        .where(
            *_in_case(case),
            EmployeeRunHistoryModel.read_by_run_id.is_not(None),
            EmployeeRunHistoryModel.workflow_run_id.is_(None),
        )
        .order_by(EmployeeRunHistoryModel.created_at.desc(), EmployeeRunHistoryModel.entry_id.desc())
        .limit(1)
    )


class EmployeesRepository(BaseRepository):
    """Whoever adds an entry or settles a run holds the employee's row. So a repeated message, a pause, and the end of a
    run come one after the other, and entries appear in the order of their times."""

    @db_operation("create_employee")
    async def create_employee(
        self,
        organization_id: str,
        *,
        name: str,
        title: str,
        picture_key: str,
        role_id: str | None,
        time_zone: str,
        lines: Sequence[ResponsibilityLine],
        created_by: str,
    ) -> str:
        async with self.Session() as session:
            employee = EmployeeModel(
                organization_id=organization_id,
                name=name,
                title=title,
                picture_key=picture_key,
                role_id=role_id,
                time_zone=time_zone,
                created_by=created_by,
                responsibilities=_responsibilities(1, lines, created_by).model_dump(mode="json"),
            )
            session.add(employee)
            await session.flush()
            employee_id = employee.employee_id
            await session.commit()
            return employee_id

    @read_retry()
    @db_operation("list_employees", log_errors=False)
    async def list_employees(self, organization_id: str) -> list[StoredEmployee]:
        async with self.Session() as session:
            rows = await session.execute(
                _employees(organization_id)
                .where(EmployeeModel.status != "archived")
                .order_by(EmployeeModel.created_at, EmployeeModel.employee_id)
            )
            return [_stored(*row) for row in rows]

    @read_retry()
    @db_operation("get_employee", log_errors=False)
    async def get_employee(self, organization_id: str, employee_id: str) -> StoredEmployee | None:
        async with self.Session() as session:
            rows = await session.execute(_employees(organization_id).where(EmployeeModel.employee_id == employee_id))
            row = rows.one_or_none()
            return _stored(*row) if row else None

    @read_retry()
    @db_operation("get_employee_of_agent", log_errors=False)
    async def get_employee_of_agent(self, organization_id: str, workflow_permanent_id: str) -> StoredEmployee | None:
        async with self.Session() as session:
            rows = await session.execute(
                _employees(organization_id).where(EmployeeModel.workflow_permanent_id == workflow_permanent_id)
            )
            row = rows.one_or_none()
            return _stored(*row) if row else None

    @db_operation("change_employee")
    async def change_employee(self, employee: StoredEmployee, changes: dict[str, Any]) -> None:
        async with self.Session() as session:
            await session.execute(
                update(EmployeeModel)
                .where(
                    EmployeeModel.organization_id == employee.organization_id,
                    EmployeeModel.employee_id == employee.employee_id,
                )
                .values(**changes)
            )
            await session.commit()

    @db_operation("set_employee_status")
    async def set_status(
        self, employee: StoredEmployee, status: EmployeeStatus, *, only_from: Collection[EmployeeStatus]
    ) -> bool:
        """Whether the status changed, so that of two clicks at once only one goes on."""
        values: dict[str, Any] = {"status": status}
        if status == "active":
            values["started_at"] = func.coalesce(EmployeeModel.started_at, naive_utc_now())
        async with self.Session() as session:
            changed = await session.scalar(
                update(EmployeeModel)
                .where(
                    EmployeeModel.organization_id == employee.organization_id,
                    EmployeeModel.employee_id == employee.employee_id,
                    EmployeeModel.status.in_(only_from),
                )
                .values(**values)
                .returning(EmployeeModel.employee_id)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return changed is not None

    @db_operation("save_employee_responsibilities")
    async def save_responsibilities(
        self, employee: StoredEmployee, *, lines: Sequence[ResponsibilityLine], expected_version: int, saved_by: str
    ) -> Responsibilities | None:
        """The new version. None if `expected_version` isn't the one in force anymore."""
        async with self.Session() as session:
            row = await _locked(session, employee.organization_id, employee.employee_id)
            if row.responsibilities["version"] != expected_version:
                return None
            saved = _responsibilities(expected_version + 1, lines, saved_by)
            row.responsibilities = saved.model_dump(mode="json")
            await session.commit()
            return saved

    @asynccontextmanager
    async def locked_employee(self, employee: StoredEmployee) -> AsyncIterator[StoredEmployee]:
        """The newest state, for one caller at a time. The agent and version that the caller sets on it are saved."""
        # Saving an agent commits sessions of its own, and they must not release this lock.
        async with self.Session() as ambient:
            bind = ambient.bind
        async with AsyncSession(bind=bind) as session, session.begin():
            row = await _locked(session, employee.organization_id, employee.employee_id)
            rows = await session.execute(
                _employees(employee.organization_id).where(EmployeeModel.employee_id == employee.employee_id)
            )
            newest = _stored(*rows.one())
            yield newest
            row.workflow_permanent_id = newest.workflow_permanent_id
            row.workflow_version = newest.workflow_version

    @db_operation("add_employee_entry")
    async def add_entry(
        self,
        employee: StoredEmployee,
        *,
        case_key: str,
        case_kind: CaseKind,
        entry_kind: EntryKind,
        written_by: str,
        text: str,
        data: dict[str, Any] | None,
        dedupe_key: str,
    ) -> AddedEntry:
        """Put something new into a case, and make the case if it isn't there. A repeat gets the first entry back."""
        organization_id, employee_id = employee.organization_id, employee.employee_id
        async with self.Session() as session:
            is_active = (await _locked(session, organization_id, employee_id)).status == "active"
            first = (
                await session.execute(
                    _entries(organization_id, employee_id).where(EmployeeRunHistoryModel.dedupe_key == dedupe_key)
                )
            ).one_or_none()
            if first:
                return AddedEntry(_entry(*first), is_new=False, employee_is_active=is_active)
            case = await session.scalar(
                select(EmployeeCaseModel).where(
                    EmployeeCaseModel.organization_id == organization_id,
                    EmployeeCaseModel.employee_id == employee_id,
                    EmployeeCaseModel.external_key == case_key,
                )
            )
            if case is None:
                case = EmployeeCaseModel(
                    organization_id=organization_id, employee_id=employee_id, kind=case_kind, external_key=case_key
                )
                session.add(case)
                await session.flush()
            case.state = "open"
            entry = EmployeeRunHistoryModel(
                organization_id=organization_id,
                employee_id=employee_id,
                case_id=case.case_id,
                kind=entry_kind,
                written_by=written_by,
                text=sanitize_postgres_text(scrub_run_text(text)),
                data=scrub_run_json(data),
                dedupe_key=dedupe_key,
            )
            session.add(entry)
            await session.flush()
            added = AddedEntry(_entry(entry, case.title), is_new=True, employee_is_active=is_active)
            await session.commit()
            return added

    @db_operation("set_employee_case_state")
    async def set_case_state(self, employee: StoredEmployee, case_id: str, state: CaseState) -> None:
        """Only while something in the case is unread. After that, the run that read it decides."""
        async with self.Session() as session:
            await _locked(session, employee.organization_id, employee.employee_id)
            await session.execute(
                update(EmployeeCaseModel)
                .where(
                    EmployeeCaseModel.organization_id == employee.organization_id,
                    EmployeeCaseModel.case_id == case_id,
                    exists().where(
                        EmployeeRunHistoryModel.organization_id == employee.organization_id,
                        EmployeeRunHistoryModel.case_id == case_id,
                        EmployeeRunHistoryModel.read_by_run_id.is_(None),
                    ),
                )
                .values(state=state)
            )
            await session.commit()

    @read_retry()
    @db_operation("list_employee_cases_with_news", log_errors=False)
    async def case_ids_with_unread(self, employee: StoredEmployee) -> list[str]:
        """The one that has waited longest comes first."""
        async with self.Session() as session:
            case_ids = await session.scalars(
                select(EmployeeRunHistoryModel.case_id)
                .where(
                    EmployeeRunHistoryModel.organization_id == employee.organization_id,
                    EmployeeRunHistoryModel.employee_id == employee.employee_id,
                    EmployeeRunHistoryModel.read_by_run_id.is_(None),
                )
                .group_by(EmployeeRunHistoryModel.case_id)
                .order_by(func.min(EmployeeRunHistoryModel.created_at))
            )
            return list(case_ids)

    @read_retry()
    @db_operation("list_open_employee_runs", log_errors=False)
    async def open_run_ids(self, employee: StoredEmployee, case_id: str | None = None) -> list[str]:
        """The runs that wait or work. With a case, only the ones that will still read what's unread in it."""
        if employee.workflow_permanent_id is None:
            return []
        query = select(WorkflowRunModel.workflow_run_id).where(
            WorkflowRunModel.organization_id == employee.organization_id,
            WorkflowRunModel.workflow_permanent_id == employee.workflow_permanent_id,
            WorkflowRunModel.trigger_type == WorkflowRunTriggerType.employee,
            WorkflowRunModel.status.in_(_OPEN_RUN_STATUSES),
        )
        if case_id is not None:
            query = query.join(
                WorkflowRunParameterModel, WorkflowRunParameterModel.workflow_run_id == WorkflowRunModel.workflow_run_id
            ).where(
                WorkflowRunParameterModel.value == case_id,
                # A run reads a case once, when it opens it.
                ~exists().where(
                    EmployeeRunHistoryModel.case_id == case_id,
                    EmployeeRunHistoryModel.read_by_run_id == WorkflowRunModel.workflow_run_id,
                ),
            )
        async with self.Session() as session:
            return list(await session.scalars(query))

    @read_retry()
    @db_operation("get_employee_case_of_run", log_errors=False)
    async def get_case_of_run(self, organization_id: str, workflow_run_id: str) -> EmployeeCase | None:
        async with self.Session() as session:
            case = await session.scalar(
                select(EmployeeCaseModel)
                .join(WorkflowRunParameterModel, WorkflowRunParameterModel.value == EmployeeCaseModel.case_id)
                .where(
                    WorkflowRunParameterModel.workflow_run_id == workflow_run_id,
                    EmployeeCaseModel.organization_id == organization_id,
                )
            )
            return EmployeeCase.model_validate(case) if case else None

    @read_retry()
    @db_operation("get_last_reader_of_employee_case", log_errors=False)
    async def last_reader(self, case: EmployeeCase) -> str | None:
        async with self.Session() as session:
            return await _last_reader(session, case)

    @read_retry()
    @db_operation("employee_case_has_news", log_errors=False)
    async def has_news(self, case: EmployeeCase, workflow_run_id: str) -> bool:
        """Whether something waits for this run. What it read before a restart still counts."""
        async with self.Session() as session:
            return bool(
                await session.scalar(
                    select(
                        exists().where(
                            *_in_case(case),
                            or_(
                                EmployeeRunHistoryModel.read_by_run_id.is_(None),
                                EmployeeRunHistoryModel.read_by_run_id == workflow_run_id,
                            ),
                        )
                    )
                )
            )

    @db_operation("open_employee_case")
    async def open_case(
        self, case: EmployeeCase, workflow_run_id: str, *, earlier: int
    ) -> tuple[list[EmployeeEntry], list[EmployeeEntry]]:
        """Mark what's unread as read by this run. Returns up to `earlier` of the newest entries from before, and the
        new ones, the oldest first."""
        async with self.Session() as session:
            await _locked(session, case.organization_id, case.employee_id)
            await session.execute(
                update(EmployeeRunHistoryModel)
                .where(*_in_case(case), EmployeeRunHistoryModel.read_by_run_id.is_(None))
                .values(read_by_run_id=workflow_run_id)
            )
            await session.execute(
                update(EmployeeCaseModel)
                .where(
                    EmployeeCaseModel.organization_id == case.organization_id,
                    EmployeeCaseModel.case_id == case.case_id,
                )
                .values(state="working")
            )
            entries = _entries(case.organization_id, case.employee_id).where(
                EmployeeRunHistoryModel.case_id == case.case_id
            )
            new = await session.execute(
                entries.where(EmployeeRunHistoryModel.read_by_run_id == workflow_run_id).order_by(
                    EmployeeRunHistoryModel.created_at, EmployeeRunHistoryModel.entry_id
                )
            )
            before = await session.execute(
                entries.where(EmployeeRunHistoryModel.read_by_run_id != workflow_run_id)
                .order_by(EmployeeRunHistoryModel.created_at.desc(), EmployeeRunHistoryModel.entry_id.desc())
                .limit(earlier)
            )
            result = [_entry(*row) for row in before][::-1], [_entry(*row) for row in new]
            await session.commit()
            return result

    @db_operation("settle_employee_run")
    async def settle_run(self, case: EmployeeCase, workflow_run_id: str, outcome: RunOutcome | None) -> None:
        """Write how a run ended; a second call changes nothing. Without an outcome, or for a removed employee, what the
        run had read is unread again."""
        dedupe_key = f"run:{workflow_run_id}"
        async with self.Session() as session:
            employee = await _locked(session, case.organization_id, case.employee_id)
            if await session.scalar(
                select(exists().where(*_in_case(case), EmployeeRunHistoryModel.dedupe_key == dedupe_key))
            ):
                return
            if outcome is None or employee.status == "archived":
                await session.execute(
                    update(EmployeeRunHistoryModel)
                    .where(*_in_case(case), EmployeeRunHistoryModel.read_by_run_id == workflow_run_id)
                    .values(read_by_run_id=None)
                )
            unread = await session.scalar(
                select(exists().where(*_in_case(case), EmployeeRunHistoryModel.read_by_run_id.is_(None)))
            )
            row = (
                await session.scalars(
                    select(EmployeeCaseModel).where(
                        EmployeeCaseModel.organization_id == case.organization_id,
                        EmployeeCaseModel.case_id == case.case_id,
                    )
                )
            ).one()
            if outcome is None or employee.status == "archived":
                if unread:
                    row.state = "open"
                await session.commit()
                return
            if outcome.text:
                session.add(
                    EmployeeRunHistoryModel(
                        organization_id=case.organization_id,
                        employee_id=case.employee_id,
                        case_id=case.case_id,
                        kind="message",
                        written_by=outcome.written_by,
                        text=sanitize_postgres_text(scrub_run_text(outcome.text, workflow_run_id)),
                        workflow_run_id=workflow_run_id,
                        read_by_run_id=workflow_run_id,
                        dedupe_key=dedupe_key,
                    )
                )
            if outcome.state == "error":
                row.state = "error"
            # A run that said nothing leaves no entry, so a second call could come after a later run.
            elif await _last_reader(session, case) == workflow_run_id:
                row.notes = sanitize_postgres_text(scrub_run_text(outcome.notes, workflow_run_id)) or None
                if not unread:
                    row.state = "done"
            await session.commit()

    @read_retry()
    @db_operation("list_employee_entries", log_errors=False)
    async def list_entries(
        self, employee: StoredEmployee, *, limit: int, before: str | None = None, after: str | None = None
    ) -> tuple[list[EmployeeEntry], bool]:
        """One page over all cases, the oldest first, and whether there are more in that direction."""
        query = _entries(employee.organization_id, employee.employee_id)
        position = EmployeeRunHistoryModel.created_at, EmployeeRunHistoryModel.entry_id
        async with self.Session() as session:
            if cursor := after or before:
                edge = (
                    await session.execute(
                        select(*position).where(
                            EmployeeRunHistoryModel.organization_id == employee.organization_id,
                            EmployeeRunHistoryModel.employee_id == employee.employee_id,
                            EmployeeRunHistoryModel.entry_id == cursor,
                        )
                    )
                ).one_or_none()
                if edge is None:
                    return [], False
                query = query.where(tuple_(*position) > tuple_(*edge) if after else tuple_(*position) < tuple_(*edge))
            query = query.order_by(*(position if after else (column.desc() for column in position)))
            rows = (await session.execute(query.limit(limit + 1))).all()
        page = [_entry(*row) for row in rows[:limit]]
        return page if after else page[::-1], len(rows) > limit
