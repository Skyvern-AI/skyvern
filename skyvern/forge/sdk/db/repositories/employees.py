from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Literal, NamedTuple

from sqlalchemy import ColumnElement, Select, Update, and_, exists, func, inspect, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_alchemy_db import read_retry
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.enums import WorkflowRunStatus, WorkflowRunTriggerType
from skyvern.forge.sdk.db.models import (
    Base,
    EmployeeCaseModel,
    EmployeeModel,
    EmployeeRunHistoryModel,
    WorkflowRunModel,
    WorkflowRunParameterModel,
)
from skyvern.forge.sdk.employees.budget import Month, is_used_up, next_budget_at, this_month
from skyvern.forge.sdk.employees.questions import NotDone, Step
from skyvern.forge.sdk.schemas.employees import (
    EMPLOYEE,
    OUTSIDE,
    SKYVERN,
    CaseKind,
    CaseState,
    EmployeeCase,
    EmployeeEntry,
    EmployeeStatus,
    EntryKind,
    NewQuestion,
    Responsibilities,
    ResponsibilityLine,
    StoredEmployee,
    StoredQuestion,
)
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text
from skyvern.utils.run_data_scrub import scrub_run_json, scrub_run_text

_OPEN_RUN_STATUSES = (
    WorkflowRunStatus.created,
    WorkflowRunStatus.queued,
    WorkflowRunStatus.running,
    WorkflowRunStatus.paused,
)
# What a case can wait for until a run opens it. The job starts that run.
_WAITS_FOR_A_RUN = ("budget", "run")
_DOESNT_WAIT = or_(EmployeeCaseModel.waiting_for.is_(None), EmployeeCaseModel.waiting_for.not_in(_WAITS_FOR_A_RUN))
_UNTIL_THE_NEXT_TRY = timedelta(minutes=10)
# Ours in an entry's `data`. They stay when a run's settings can't be read and everything else is withheld.
_OWN_DATA = frozenset({"question_id", "client_id", "kind", "answer", "tool", "not_done"})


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
    questions: Sequence[NewQuestion] = ()
    # Ids of open questions that nobody needs to answer anymore.
    closes: Sequence[str] = ()


class OpenedCase(NamedTuple):
    """All three lists have the oldest first."""

    earlier: list[EmployeeEntry]
    new: list[EmployeeEntry]
    # How many results of agents are new and too old to be in `new`.
    older_results: int
    questions: list[StoredQuestion]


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
    columns = _columns(row)
    if row.kind == "question":
        # What has become of it stands in the entry of its answer.
        columns["status"] = None
        if row.data:
            shown = _question(row).model_dump(mode="json", include={"question_id", "expires_at"})
            columns["data"] = {**row.data, **shown}
    return EmployeeEntry(**columns, case_title=case_title)


def _question(row: EmployeeRunHistoryModel, answer: EmployeeEntry | None = None) -> StoredQuestion:
    """If a person has given this answer, with their id and the time."""
    # Once the scrubber has wiped a question, its `data` is None.
    data = row.data or {}
    is_used = row.status == "used"
    by_person = answer is not None and answer.written_by not in (EMPLOYEE, SKYVERN)
    return StoredQuestion(
        question_id=row.entry_id,
        organization_id=row.organization_id,
        employee_id=row.employee_id,
        case_id=row.case_id,
        kind=data.get("kind", "free"),
        text=row.text or "",
        detail=data.get("detail"),
        yes_label=data.get("yes_label"),
        link_label=data.get("link_label"),
        step=row.asked_step,
        status="yes" if is_used else row.status,
        used=is_used,
        created_at=row.created_at,
        expires_at=row.expires_at,
        answered_by=answer.written_by if answer and by_person else None,
        answered_at=answer.created_at if answer and by_person else None,
    )


def _in_case(case: EmployeeCase) -> tuple[ColumnElement[bool], ...]:
    return (
        EmployeeRunHistoryModel.organization_id == case.organization_id,
        EmployeeRunHistoryModel.employee_id == case.employee_id,
        EmployeeRunHistoryModel.case_id == case.case_id,
    )


def _asked_in(case: EmployeeCase) -> tuple[ColumnElement[bool], ...]:
    return *_in_case(case), EmployeeRunHistoryModel.kind == "question"


def _open_questions(organization_id: str, employee_ids: Collection[str]) -> Select[tuple[EmployeeRunHistoryModel]]:
    """The one that has waited longest comes first."""
    return (
        select(EmployeeRunHistoryModel)
        .where(
            EmployeeRunHistoryModel.organization_id == organization_id,
            EmployeeRunHistoryModel.employee_id.in_(employee_ids),
            EmployeeRunHistoryModel.kind == "question",
            EmployeeRunHistoryModel.status == "open",
        )
        .order_by(EmployeeRunHistoryModel.created_at, EmployeeRunHistoryModel.entry_id)
    )


def _scrubbed(text: str | None, workflow_run_id: str | None = None) -> str | None:
    return None if text is None else sanitize_postgres_text(scrub_run_text(text, workflow_run_id))


def _new_entry(
    case: EmployeeCase | EmployeeCaseModel | EmployeeRunHistoryModel | StoredQuestion,
    *,
    kind: EntryKind,
    written_by: str,
    text: str | None,
    dedupe_key: str,
    data: dict[str, Any] | None = None,
    status: Literal["open", "done", "failed"] | None = None,
    workflow_run_id: str | None = None,
) -> EmployeeRunHistoryModel:
    """Whatever has the ids of a case says where it goes. What a run writes itself is no news for the next one."""
    return EmployeeRunHistoryModel(
        organization_id=case.organization_id,
        employee_id=case.employee_id,
        case_id=case.case_id,
        kind=kind,
        written_by=written_by,
        text=_scrubbed(text, workflow_run_id),
        data=scrub_run_json(data, workflow_run_id, withheld_kept_keys=_OWN_DATA),
        status=status,
        dedupe_key=dedupe_key,
        workflow_run_id=workflow_run_id,
        read_by_run_id=workflow_run_id,
    )


def _question_entry(
    case: EmployeeCase, employee: EmployeeModel, question: NewQuestion, *, dedupe_key: str, workflow_run_id: str
) -> EmployeeRunHistoryModel:
    step, now = question.step, naive_utc_now()
    entry = _new_entry(
        case,
        kind="question",
        written_by=EMPLOYEE,
        text=question.text,
        data={
            "kind": "step" if step else "free",
            "detail": question.detail,
            "yes_label": question.yes_label,
            "link_label": question.link_label,
            "step": {"tool": step.tool, "arguments": step.arguments} if step else None,
        },
        status="open",
        dedupe_key=dedupe_key,
        workflow_run_id=workflow_run_id,
    )
    # As the model wrote it: with a masked argument, it would be another step.
    entry.asked_step = asdict(step) if step else None
    entry.created_at = now
    entry.remind_at = now + timedelta(minutes=employee.reminder_minutes)
    entry.expires_at = now + timedelta(minutes=employee.cancel_minutes)
    return entry


def _answer_entry(
    question: EmployeeRunHistoryModel,
    *,
    answer: Literal["yes", "no", "words", "expired", "closed"],
    written_by: str,
    text: str | None = None,
    dedupe_key: str | None = None,
    workflow_run_id: str | None = None,
    **more: Any,
) -> EmployeeRunHistoryModel:
    return _new_entry(
        question,
        kind="answer",
        written_by=written_by,
        text=text,
        data={"question_id": question.entry_id, "question": question.text, "answer": answer, **more},
        # A "no" can come after a yes.
        dedupe_key=dedupe_key or f"answer:{question.entry_id}:{answer}",
        workflow_run_id=workflow_run_id,
    )


def _step_entry(
    question: StoredQuestion,
    step: Step,
    workflow_run_id: str,
    *,
    done: bool = False,
    result: str | None = None,
    not_done: NotDone | None = None,
) -> EmployeeRunHistoryModel:
    """What became of a step after a yes. Without a result or a reason why it's `not_done`, the run ended in the step,
    and nobody knows whether that was done."""
    data: dict[str, Any] = {
        "question_id": question.question_id,
        "tool": step.tool,
        "arguments": step.arguments,
        "result": result,
    }
    if not_done:
        data["not_done"] = not_done
    elif result is None:
        data["cut_off"] = True
    return _new_entry(
        question,
        kind="step",
        written_by=SKYVERN,
        text=None,
        data=data,
        status="done" if done else "failed",
        dedupe_key=f"step:{question.question_id}",
        workflow_run_id=workflow_run_id,
    )


def _or_waiting(case: EmployeeCaseModel, state: CaseState) -> CaseState:
    """Only a run that opens the case ends a wait for one. Else nobody would start it again."""
    return "waiting" if case.waiting_for in _WAITS_FOR_A_RUN else state


def _wait_for_a_run(case: EmployeeCaseModel, wake_at: datetime) -> None:
    """From `wake_at` on, the job starts a run that reads what's new, unless one has opened the case by then."""
    if case.waiting_for not in _WAITS_FOR_A_RUN:
        case.state, case.waiting_for, case.wake_at = "waiting", "run", wake_at


async def _cancel_if_late(session: AsyncSession, question: EmployeeRunHistoryModel, now: datetime) -> None:
    """Skyvern cancels an open question that nobody has answered in time, and the job starts a run that tells the
    person."""
    if question.status != "open" or question.expires_at is None or question.expires_at > now:
        return
    question.status = "expired"
    minutes = (question.expires_at - question.created_at) // timedelta(minutes=1)
    session.add(_answer_entry(question, answer="expired", written_by=SKYVERN, after_minutes=minutes))
    _wait_for_a_run(await session.get_one(EmployeeCaseModel, question.case_id), now)


async def _answer(
    session: AsyncSession,
    question: EmployeeRunHistoryModel,
    answer: Literal["yes", "no", "words"],
    user_id: str,
    now: datetime,
    **typed: Any,
) -> EmployeeEntry:
    question.status = "answered" if answer == "words" else answer
    entry = _answer_entry(question, answer=answer, written_by=user_id, **typed)
    # Newer words end a yes, so all answers of one text have the same time.
    entry.created_at = now
    session.add(entry)
    case = await session.get_one(EmployeeCaseModel, question.case_id)
    _wait_for_a_run(case, now + _UNTIL_THE_NEXT_TRY)
    await session.flush()
    return _entry(entry, case.title)


async def _newest_answer(session: AsyncSession, question: StoredQuestion) -> EmployeeEntry | None:
    rows = await session.execute(
        _entries(question.organization_id, question.employee_id)
        .where(EmployeeRunHistoryModel.case_id == question.case_id, EmployeeRunHistoryModel.kind == "answer")
        .order_by(EmployeeRunHistoryModel.created_at.desc(), EmployeeRunHistoryModel.entry_id.desc())
    )
    # Not in SQL: PostgreSQL can't look into a `json` value that has a \u0000 anywhere.
    return next((_entry(*row) for row in rows if (row[0].data or {}).get("question_id") == question.question_id), None)


async def _added(session: AsyncSession, entry: EmployeeRunHistoryModel) -> EmployeeEntry:
    session.add(entry)
    await session.flush()
    case = await session.get_one(EmployeeCaseModel, entry.case_id)
    return _entry(entry, case.title)


async def _entry_with_key(
    session: AsyncSession, organization_id: str, employee_id: str, dedupe_key: str
) -> EmployeeEntry | None:
    rows = await session.execute(
        _entries(organization_id, employee_id).where(EmployeeRunHistoryModel.dedupe_key == dedupe_key)
    )
    row = rows.one_or_none()
    return _entry(*row) if row else None


async def _locked(session: AsyncSession, organization_id: str, employee_id: str) -> EmployeeModel:
    return (
        await session.scalars(
            select(EmployeeModel)
            .where(EmployeeModel.organization_id == organization_id, EmployeeModel.employee_id == employee_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


async def _why_not_done(session: AsyncSession, employee: EmployeeModel, yes: EmployeeEntry) -> NotDone | None:
    """Why a yes is over before its step ran: a person has saved the responsibilities again, or has written to the
    employee since, in whatever case. Only words for another case's question that the person had picked don't end it."""
    if Responsibilities.model_validate(employee.responsibilities).created_at > yes.created_at:
        return "responsibilities"
    newer_words = await session.execute(
        select(EmployeeRunHistoryModel.case_id, EmployeeRunHistoryModel.data).where(
            EmployeeRunHistoryModel.organization_id == employee.organization_id,
            EmployeeRunHistoryModel.employee_id == employee.employee_id,
            EmployeeRunHistoryModel.created_at > to_naive_utc(yes.created_at),
            EmployeeRunHistoryModel.written_by.not_in((EMPLOYEE, SKYVERN, OUTSIDE)),
            EmployeeRunHistoryModel.text.is_not(None),
        )
    )
    # An AI may have taken "don't do it" for the answer to another question, so only the person's own pick counts.
    ends_it = any(of_case == yes.case_id or not (data or {}).get("picked") for of_case, data in newer_words)
    return "message" if ends_it else None


def _unread_case(employee: StoredEmployee, case_id: str) -> tuple[ColumnElement[bool], ...]:
    """The case, only while something in it is unread. After that, the run that read it decides."""
    return (
        EmployeeCaseModel.organization_id == employee.organization_id,
        EmployeeCaseModel.case_id == case_id,
        exists().where(
            EmployeeRunHistoryModel.organization_id == employee.organization_id,
            EmployeeRunHistoryModel.case_id == case_id,
            EmployeeRunHistoryModel.read_by_run_id.is_(None),
        ),
    )


def _has_opened(workflow_run_id: ColumnElement[str] | str, case_id: str) -> ColumnElement[bool]:
    """A run reads a case once, when it opens it."""
    return exists().where(
        EmployeeRunHistoryModel.case_id == case_id, EmployeeRunHistoryModel.read_by_run_id == workflow_run_id
    )


def _plan(*cases: ColumnElement[bool]) -> Update:
    """For what only plans the next run of a case. The scrubber ages a case by `modified_at`, so that stays as it is."""
    return update(EmployeeCaseModel).where(*cases).values(modified_at=EmployeeCaseModel.modified_at)


async def _credits_used(
    session: AsyncSession, organization_id: str, agents: Collection[str | None], since: datetime
) -> dict[str, int]:
    """By agent. One without a run since then is left out."""
    sums = await session.execute(
        select(
            WorkflowRunModel.workflow_permanent_id,
            # `topup_credits_used` is a part of these two.
            func.sum(
                func.coalesce(WorkflowRunModel.credits_used, 0) + func.coalesce(WorkflowRunModel.cached_credits_used, 0)
            ),
        )
        .where(
            WorkflowRunModel.organization_id == organization_id,
            WorkflowRunModel.workflow_permanent_id.in_(agents),
            WorkflowRunModel.created_at >= since,
        )
        .group_by(WorkflowRunModel.workflow_permanent_id)
    )
    return {agent: credits for agent, credits in sums}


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


async def _failed_last(session: AsyncSession, case: EmployeeCase) -> bool:
    """Whether the talk already says that a run failed, and nothing has come in since."""
    newest = await session.scalar(
        select(EmployeeRunHistoryModel)
        .where(*_in_case(case))
        .order_by(EmployeeRunHistoryModel.created_at.desc(), EmployeeRunHistoryModel.entry_id.desc())
        .limit(1)
    )
    return newest is not None and newest.kind == "message" and newest.written_by == SKYVERN


async def _unfinished_steps(
    session: AsyncSession, case: EmployeeCase, workflow_run_id: str, *, run_failed: bool = False
) -> list[EmployeeRunHistoryModel]:
    """One entry for each step that this run began and that has no result, and after a failed run also for each yes that
    it had read and not used. The run that reads them tells the person, and nobody does these steps anymore."""
    step_entry = aliased(EmployeeRunHistoryModel)
    without_entry = await session.scalars(
        select(EmployeeRunHistoryModel)
        .where(
            *_asked_in(case),
            EmployeeRunHistoryModel.status.in_(("yes", "used")),
            ~exists().where(
                step_entry.employee_id == case.employee_id,
                step_entry.dedupe_key == "step:" + EmployeeRunHistoryModel.entry_id,
            ),
        )
        .order_by(EmployeeRunHistoryModel.created_at, EmployeeRunHistoryModel.entry_id)
    )
    answers = await session.scalars(
        select(EmployeeRunHistoryModel.data).where(
            *_in_case(case),
            EmployeeRunHistoryModel.kind == "answer",
            EmployeeRunHistoryModel.read_by_run_id == workflow_run_id,
        )
    )
    # A run that's still going may have begun the others.
    of_this_run = {data["question_id"] for data in answers if data}
    entries = []
    for row in without_entry:
        question = _question(row)
        if not question.step or question.question_id not in of_this_run:
            continue
        if question.used:
            entry = _step_entry(question, question.step, workflow_run_id)
        elif run_failed:
            row.status = "used"
            entry = _step_entry(question, question.step, workflow_run_id, not_done="run_failed")
        else:
            continue
        entry.workflow_run_id = entry.read_by_run_id = None
        entries.append(entry)
    return entries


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

    @read_retry()
    @db_operation("sum_employee_credits", log_errors=False)
    async def credits_used_this_month(
        self, organization_id: str, employees: Sequence[StoredEmployee]
    ) -> dict[str, int]:
        """By employee. An employee without an agent is left out."""
        agents_by_start: dict[datetime, dict[str, str]] = {}
        for employee in employees:
            if employee.workflow_permanent_id:
                agents = agents_by_start.setdefault(this_month(employee.time_zone).start, {})
                agents[employee.workflow_permanent_id] = employee.employee_id
        used: dict[str, int] = {}
        async with self.Session() as session:
            for start, agents in agents_by_start.items():
                sums = await _credits_used(session, organization_id, agents, start)
                used |= {employee_id: sums.get(agent, 0) for agent, employee_id in agents.items()}
        return used

    @db_operation("change_employee")
    async def change_employee(self, employee: StoredEmployee, changes: dict[str, Any]) -> None:
        """After a change of the budget or the time zone, the cases that wait for the budget are due."""
        async with self.Session() as session:
            await session.execute(
                update(EmployeeModel)
                .where(
                    EmployeeModel.organization_id == employee.organization_id,
                    EmployeeModel.employee_id == employee.employee_id,
                )
                .values(**changes)
            )
            if changes.keys() & {"monthly_budget_credits", "time_zone"}:
                await session.execute(
                    _plan(
                        EmployeeCaseModel.organization_id == employee.organization_id,
                        EmployeeCaseModel.employee_id == employee.employee_id,
                        EmployeeCaseModel.waiting_for == "budget",
                    ).values(wake_at=naive_utc_now())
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
            if first := await _entry_with_key(session, organization_id, employee_id, dedupe_key):
                return AddedEntry(first, is_new=False, employee_is_active=is_active)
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
            case.state = _or_waiting(case, "open")
            entry = _new_entry(
                case, kind=entry_kind, written_by=written_by, text=text, data=data, dedupe_key=dedupe_key
            )
            session.add(entry)
            await session.flush()
            added = AddedEntry(_entry(entry, case.title), is_new=True, employee_is_active=is_active)
            await session.commit()
            return added

    @db_operation("set_employee_case_working")
    async def set_case_working(self, employee: StoredEmployee, case_id: str, workflow_run_id: str) -> None:
        """For a run that has just been taken. If it has opened the case or ended by now, it has decided the state."""
        async with self.Session() as session:
            await _locked(session, employee.organization_id, employee.employee_id)
            run_is_open = exists().where(
                WorkflowRunModel.workflow_run_id == workflow_run_id, WorkflowRunModel.status.in_(_OPEN_RUN_STATUSES)
            )
            has_opened = _has_opened(workflow_run_id, case_id)
            await session.execute(
                _plan(*_unread_case(employee, case_id), run_is_open, ~has_opened).values(state="working")
            )
            await session.commit()

    @db_operation("set_employee_case_failed")
    async def set_case_failed(self, employee: StoredEmployee, case_id: str) -> None:
        """For a run that couldn't start. A case that waits for one stays as it is, and is tried again."""
        async with self.Session() as session:
            await _locked(session, employee.organization_id, employee.employee_id)
            await session.execute(_plan(*_unread_case(employee, case_id), _DOESNT_WAIT).values(state="error"))
            await session.commit()

    @db_operation("set_employee_case_waiting")
    async def set_case_waiting(self, employee: StoredEmployee, case_id: str) -> None:
        """For a run that may not start right now, even if it has read the case before: the job starts another one."""
        async with self.Session() as session:
            await _locked(session, employee.organization_id, employee.employee_id)
            of_employee = EmployeeCaseModel.organization_id == employee.organization_id
            await session.execute(
                _plan(of_employee, EmployeeCaseModel.case_id == case_id, _DOESNT_WAIT).values(
                    state="waiting", waiting_for="run", wake_at=naive_utc_now()
                )
            )
            await session.commit()

    @db_operation("wait_for_employee_budget")
    async def wait_for_budget(self, employee: StoredEmployee, case_id: str) -> Month | None:
        """The month whose budget is used up, or None. What's unread in the case then waits for a new month or a higher
        budget."""
        async with self.Session() as session:
            # The employee that the caller holds may be older than the last change of the budget.
            row = await _locked(session, employee.organization_id, employee.employee_id)
            month = this_month(row.time_zone)
            used = await _credits_used(session, row.organization_id, [row.workflow_permanent_id], month.start)
            if not is_used_up(sum(used.values()), row.monthly_budget_credits):
                return None
            await session.execute(
                _plan(*_unread_case(employee, case_id)).values(
                    state="waiting",
                    waiting_for="budget",
                    wake_at=next_budget_at(row.monthly_budget_credits, month),
                )
            )
            await session.commit()
            return month

    @db_operation("take_due_employee_cases")
    async def take_due_cases(self, employee: StoredEmployee | None = None) -> list[EmployeeCase]:
        """At most 100 cases that wait for a run and are due, the longest wait first. Two callers never get the same
        one, which is due again ten minutes later unless a run has opened it or failed."""
        now = naive_utc_now()
        due = (
            select(EmployeeCaseModel)
            .where(
                EmployeeCaseModel.state == "waiting",
                EmployeeCaseModel.waiting_for.in_(_WAITS_FOR_A_RUN),
                EmployeeCaseModel.wake_at <= now,
                exists().where(
                    EmployeeModel.employee_id == EmployeeCaseModel.employee_id, EmployeeModel.status == "active"
                ),
                exists().where(
                    EmployeeRunHistoryModel.case_id == EmployeeCaseModel.case_id,
                    EmployeeRunHistoryModel.read_by_run_id.is_(None),
                ),
            )
            .order_by(EmployeeCaseModel.wake_at)
            .limit(100)
            .with_for_update(skip_locked=True)
        )
        if employee:
            due = due.where(
                EmployeeCaseModel.organization_id == employee.organization_id,
                EmployeeCaseModel.employee_id == employee.employee_id,
            )
        async with self.Session() as session:
            cases = [EmployeeCase.model_validate(row) for row in await session.scalars(due)]
            taken = EmployeeCaseModel.case_id.in_([case.case_id for case in cases])
            await session.execute(_plan(taken).values(wake_at=now + _UNTIL_THE_NEXT_TRY))
            await session.commit()
            return cases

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
            ).where(WorkflowRunParameterModel.value == case_id, ~_has_opened(WorkflowRunModel.workflow_run_id, case_id))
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
    async def open_case(self, case: EmployeeCase, workflow_run_id: str, *, earlier: int, results: int) -> OpenedCase:
        """Mark what's unread as read by this run. Of the entries from before, up to `earlier` of the newest ones come
        along, of the new results of agents up to `results`, and questions only as `questions`."""
        async with self.Session() as session:
            await _locked(session, case.organization_id, case.employee_id)
            # For the same run again, after its worker died in a step.
            session.add_all(await _unfinished_steps(session, case, workflow_run_id))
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
                .values(state="working", waiting_for=None, wake_at=None)
            )
            entries = _entries(case.organization_id, case.employee_id).where(
                EmployeeRunHistoryModel.case_id == case.case_id, EmployeeRunHistoryModel.kind != "question"
            )
            newest_first = EmployeeRunHistoryModel.created_at.desc(), EmployeeRunHistoryModel.entry_id.desc()
            is_new = EmployeeRunHistoryModel.read_by_run_id == workflow_run_id
            is_result = EmployeeRunHistoryModel.kind == "agent_finished"
            # After a long pause there can be thousands, each with up to 12,000 characters.
            newest_results = (
                await session.execute(entries.where(is_new, is_result).order_by(*newest_first).limit(results))
            ).all()
            all_results = await session.scalar(select(func.count()).where(*_in_case(case), is_new, is_result)) or 0
            others = await session.execute(entries.where(is_new, ~is_result))
            new = [_entry(*row) for row in [*others, *newest_results]]
            before = await session.execute(
                entries.where(EmployeeRunHistoryModel.read_by_run_id != workflow_run_id)
                .order_by(*newest_first)
                .limit(earlier)
            )
            questions = await session.scalars(
                select(EmployeeRunHistoryModel)
                .where(*_asked_in(case))
                .order_by(EmployeeRunHistoryModel.created_at, EmployeeRunHistoryModel.entry_id)
            )
            opened = OpenedCase(
                earlier=[_entry(*row) for row in before][::-1],
                new=sorted(new, key=lambda entry: (entry.created_at, entry.entry_id)),
                older_results=all_results - len(newest_results),
                questions=[_question(row) for row in questions],
            )
            await session.commit()
            return opened

    @db_operation("use_employee_yes")
    async def use_yes(self, question: StoredQuestion, workflow_run_id: str) -> Step | EmployeeEntry | None:
        """The step that this caller does now, or, if the yes is over, the entry that this run reads instead. None for
        everybody else, and for good: a yes counts once."""
        async with self.Session() as session:
            employee = await _locked(session, question.organization_id, question.employee_id)
            step = await session.scalar(
                update(EmployeeRunHistoryModel)
                .where(
                    EmployeeRunHistoryModel.organization_id == question.organization_id,
                    EmployeeRunHistoryModel.entry_id == question.question_id,
                    EmployeeRunHistoryModel.status == "yes",
                )
                .values(status="used")
                .returning(EmployeeRunHistoryModel.asked_step)
                .execution_options(synchronize_session=False)
            )
            answer = await _newest_answer(session, question)
            used: Step | EmployeeEntry | None = None
            if step and answer:
                used = Step(**step)
                if why := await _why_not_done(session, employee, answer):
                    used = await _added(session, _step_entry(question, used, workflow_run_id, not_done=why))
            elif answer and (answer.data or {}).get("answer") == "no":
                # It came in after this run had read the yes.
                used = answer
                (await session.get_one(EmployeeRunHistoryModel, answer.entry_id)).read_by_run_id = workflow_run_id
            await session.commit()
            return used

    @db_operation("add_employee_step")
    async def add_step(
        self, question: StoredQuestion, step: Step, workflow_run_id: str, *, done: bool, result: str
    ) -> EmployeeEntry:
        """If somebody canceled the run during the step, that has written an entry already, and it stays."""
        async with self.Session() as session:
            await _locked(session, question.organization_id, question.employee_id)
            entry = _step_entry(question, step, workflow_run_id, done=done, result=result)
            first = await _entry_with_key(session, question.organization_id, question.employee_id, entry.dedupe_key)
            if first:
                return first
            added = await _added(session, entry)
            await session.commit()
            return added

    @db_operation("settle_employee_run")
    async def settle_run(self, case: EmployeeCase, workflow_run_id: str, outcome: RunOutcome | None) -> None:
        """Write how a run ended; a second call changes nothing. Without an outcome, or for a removed employee, what the
        run had read is unread again."""
        dedupe_key = f"run:{workflow_run_id}"
        async with self.Session() as session:
            employee = await _locked(session, case.organization_id, case.employee_id)
            # A run that only asked something has written no message.
            first_entry = EmployeeRunHistoryModel.dedupe_key.in_([dedupe_key, f"{dedupe_key}:question:1"])
            if await session.scalar(select(exists().where(*_in_case(case), first_entry))):
                return
            run_failed = outcome is not None and outcome.state == "error" and employee.status != "archived"
            unfinished = await _unfinished_steps(session, case, workflow_run_id, run_failed=run_failed)
            session.add_all(unfinished)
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
                    row.state = _or_waiting(row, "open")
                await session.commit()
                return
            says_it_again = False
            if outcome.state == "error" and not await session.scalar(
                select(_has_opened(workflow_run_id, case.case_id))
            ):
                # The next try would fail too. So it only comes with a new month or budget, or with a new message.
                if row.waiting_for == "budget":
                    row.wake_at = next_budget_at(employee.monthly_budget_credits, this_month(employee.time_zone))
                    says_it_again = await _failed_last(session, case)
                elif row.waiting_for == "run":
                    row.waiting_for = row.wake_at = None
            if outcome.text and not says_it_again:
                session.add(
                    _new_entry(
                        case,
                        kind="message",
                        written_by=outcome.written_by,
                        text=outcome.text,
                        dedupe_key=dedupe_key,
                        workflow_run_id=workflow_run_id,
                    )
                )
            # The message gets its time here, and the questions get later ones. So the talk shows them in this order.
            await session.flush()
            for number, question in enumerate(outcome.questions, 1):
                key = f"{dedupe_key}:question:{number}"
                session.add(_question_entry(case, employee, question, dedupe_key=key, workflow_run_id=workflow_run_id))
            is_open = *_asked_in(case), EmployeeRunHistoryModel.status == "open"
            for closed in await session.scalars(
                select(EmployeeRunHistoryModel).where(*is_open, EmployeeRunHistoryModel.entry_id.in_(outcome.closes))
            ):
                closed.status = "replaced"
                session.add(
                    _answer_entry(closed, answer="closed", written_by=EMPLOYEE, workflow_run_id=workflow_run_id)
                )
            if outcome.state == "error":
                row.state = _or_waiting(row, "error")
                if unfinished:
                    _wait_for_a_run(row, naive_utc_now())
            # A run that said nothing leaves no entry, so a second call could come after a later run.
            elif await _last_reader(session, case) == workflow_run_id:
                row.notes = _scrubbed(outcome.notes, workflow_run_id) or None
                if not unread:
                    asks = await session.scalar(select(exists().where(*is_open)))
                    row.state = "waiting" if asks else "done"
                    row.waiting_for = "person" if asks else None
            await session.commit()

    @read_retry()
    @db_operation("list_open_employee_questions", log_errors=False)
    async def open_questions(self, organization_id: str, employee_ids: Collection[str]) -> list[StoredQuestion]:
        """The one that has waited longest comes first."""
        async with self.Session() as session:
            return [_question(row) for row in await session.scalars(_open_questions(organization_id, employee_ids))]

    @read_retry()
    @db_operation("get_employee_question", log_errors=False)
    async def get_question(self, organization_id: str, question_id: str) -> StoredQuestion | None:
        async with self.Session() as session:
            row = await session.scalar(
                select(EmployeeRunHistoryModel).where(
                    EmployeeRunHistoryModel.organization_id == organization_id,
                    EmployeeRunHistoryModel.entry_id == question_id,
                    EmployeeRunHistoryModel.kind == "question",
                )
            )
            return _question(row) if row else None

    @db_operation("answer_employee_question")
    async def answer_question(
        self, question: StoredQuestion, answer: Literal["yes", "no"], user_id: str
    ) -> tuple[StoredQuestion, AddedEntry | None]:
        """The question as it is now, and the entry of this answer, also when the same person sends it again; None if it
        comes too late, also before the job has canceled the question. Until its step runs, a "no" takes back a yes."""
        async with self.Session() as session:
            employee = await _locked(session, question.organization_id, question.employee_id)
            row = await session.get_one(EmployeeRunHistoryModel, question.question_id)
            now = naive_utc_now()
            await _cancel_if_late(session, row, now)
            is_new = row.status == "open" or (answer, row.status) == ("no", "yes")
            entry = (
                await _answer(session, row, answer, user_id, now) if is_new else await _newest_answer(session, question)
            )
            newest = _question(row, entry)
            added = None
            if entry and (newest.status, newest.answered_by) == (answer, user_id):
                added = AddedEntry(entry, is_new, employee_is_active=employee.status == "active")
            await session.commit()
            return newest, added

    @db_operation("answer_employee_questions_in_words")
    async def answer_in_words(
        self,
        employee: StoredEmployee,
        answers: Sequence[tuple[str, Literal["yes", "no", "words"]]],
        user_id: str,
        *,
        text: str,
        client_id: str,
        picked: bool,
    ) -> list[AddedEntry]:
        """One entry for each of these questions that still waits, none if this text has become an entry already.
        `picked`: the person said which question they answer, so no AI had to find it out."""
        organization_id, employee_id = employee.organization_id, employee.employee_id
        key = f"message:{client_id}"
        async with self.Session() as session:
            is_active = (await _locked(session, organization_id, employee_id)).status == "active"
            if await _entry_with_key(session, organization_id, employee_id, key):
                return []
            added: list[AddedEntry] = []
            now = naive_utc_now()
            for question_id, answer in answers:
                question = await session.get_one(EmployeeRunHistoryModel, question_id)
                await _cancel_if_late(session, question, now)
                if question.status != "open":
                    continue
                typed: dict[str, Any] = {"text": text, "client_id": client_id, "picked": picked, "dedupe_key": key}
                if added:
                    typed |= {"dedupe_key": f"{key}:{question_id}", "repeats_message": True}
                entry = await _answer(session, question, answer, user_id, now, **typed)
                added.append(AddedEntry(entry, is_new=True, employee_is_active=is_active))
            await session.commit()
            return added

    @read_retry()
    @db_operation("list_employees_with_due_questions", log_errors=False)
    async def with_due_questions(self) -> list[tuple[str, str]]:
        """The account and the id of each employee for whom `take_due_questions` has something to do."""
        now = naive_utc_now()
        to_remind_of = and_(EmployeeModel.status == "active", EmployeeRunHistoryModel.remind_at <= now)
        due = exists().where(
            EmployeeRunHistoryModel.organization_id == EmployeeModel.organization_id,
            EmployeeRunHistoryModel.employee_id == EmployeeModel.employee_id,
            EmployeeRunHistoryModel.kind == "question",
            EmployeeRunHistoryModel.status == "open",
            or_(EmployeeRunHistoryModel.expires_at <= now, to_remind_of),
        )
        async with self.Session() as session:
            rows = await session.execute(
                select(EmployeeModel.organization_id, EmployeeModel.employee_id).where(
                    EmployeeModel.status != "archived", due
                )
            )
            return [(organization_id, employee_id) for organization_id, employee_id in rows]

    @db_operation("take_due_employee_questions")
    async def take_due_questions(self, employee: StoredEmployee) -> list[StoredQuestion]:
        """Cancel what nobody has answered in time. Returns the open questions to remind of, until `set_reminded`."""
        now = naive_utc_now()
        its_open = _open_questions(employee.organization_id, [employee.employee_id])
        async with self.Session() as session:
            row = await _locked(session, employee.organization_id, employee.employee_id)
            for question in (await session.scalars(its_open)).all():
                await _cancel_if_late(session, question, now)
            questions = []
            if row.status == "active":
                to_remind_of = await session.scalars(its_open.where(EmployeeRunHistoryModel.remind_at <= now))
                questions = [_question(question) for question in to_remind_of]
            await session.commit()
            return questions

    @db_operation("set_employee_questions_reminded")
    async def set_reminded(self, employee: StoredEmployee, questions: Sequence[StoredQuestion]) -> None:
        async with self.Session() as session:
            await session.execute(
                update(EmployeeRunHistoryModel)
                .where(
                    EmployeeRunHistoryModel.organization_id == employee.organization_id,
                    EmployeeRunHistoryModel.entry_id.in_([question.question_id for question in questions]),
                )
                .values(remind_at=None)
            )
            await session.commit()

    @read_retry()
    @db_operation("has_employee_entry", log_errors=False)
    async def has_entry(self, employee: StoredEmployee, dedupe_key: str) -> bool:
        async with self.Session() as session:
            entry = await _entry_with_key(session, employee.organization_id, employee.employee_id, dedupe_key)
            return entry is not None

    @read_retry()
    @db_operation("list_employee_talk", log_errors=False)
    async def newest_talk(self, employee: StoredEmployee, *, limit: int) -> list[EmployeeEntry]:
        """The last things that were said, over all cases, the oldest first. An answer by a button has no words."""
        async with self.Session() as session:
            rows = await session.execute(
                _entries(employee.organization_id, employee.employee_id)
                .where(
                    EmployeeRunHistoryModel.kind.in_(("message", "question", "answer")),
                    EmployeeRunHistoryModel.text.is_not(None),
                    # A text that answered several questions is in there once.
                    EmployeeRunHistoryModel.dedupe_key.not_like("message:%:%"),
                )
                .order_by(EmployeeRunHistoryModel.created_at.desc(), EmployeeRunHistoryModel.entry_id.desc())
                .limit(limit)
            )
            return [_entry(*row) for row in rows][::-1]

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
