from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from skyvern.forge.sdk.employees.questions import Step
from skyvern.forge.sdk.workflow.schedules import as_utc

# Who wrote an entry or saved responsibilities. A person is there with their user id.
EMPLOYEE = "employee"
SKYVERN = "skyvern"
OUTSIDE = "outside"

EmployeeStatus = Literal["training", "active", "paused", "archived"]
CaseKind = Literal["email", "chat", "time"]
CaseState = Literal["open", "working", "waiting", "done", "error"]
LineHeading = Literal["does", "asks_first", "never"]
EntryKind = Literal[
    "message",
    "email_in",
    "email_out",
    "step",
    "held",
    "agent_started",
    "agent_finished",
    "question",
    "answer",
    "responsibilities_changed",
    "login_missing",
]

# The columns hold UTC without a zone, which a browser would read as its own time.
UTCDatetime = Annotated[datetime, AfterValidator(as_utc)]


class ResponsibilityLine(BaseModel):
    id: str
    heading: LineHeading
    text: str
    added_by: Literal["person", "employee", "skyvern"]


class Responsibilities(BaseModel):
    version: int
    lines: list[ResponsibilityLine]
    saved_by: str
    created_at: UTCDatetime


class EmployeeActivity(BaseModel):
    state: Literal["training", "working", "waiting", "asleep", "paused"]
    text: str | None = None
    until: UTCDatetime | None = None


class EmployeeNeed(BaseModel):
    """What an employee can't start without, such as an inbox."""

    kind: Literal["app", "login"]
    app: str | None
    what: str
    button: str
    ready: bool


class FollowedAgent(BaseModel):
    """An agent of the account whose results an employee reads."""

    workflow_permanent_id: str
    name: str


class _EmployeeFields(BaseModel):
    employee_id: str
    name: str
    title: str
    picture_key: str
    role_id: str | None
    status: EmployeeStatus
    monthly_budget_credits: int
    reminder_minutes: int
    cancel_minutes: int
    time_zone: str
    signature_says_ai: bool
    created_by: str
    created_at: UTCDatetime
    started_at: UTCDatetime | None
    responsibilities: Responsibilities


class StoredEmployee(_EmployeeFields):
    organization_id: str
    model: str | None
    workflow_permanent_id: str | None
    workflow_version: int | None
    working: bool

    @property
    def first_name(self) -> str:
        return self.name.split()[0]


class Employee(_EmployeeFields):
    """An employee as a page gets it."""

    activity: EmployeeActivity
    summary: str | None = None
    needs: list[EmployeeNeed]
    followed_agents: list[FollowedAgent]
    credits_used_this_month: int | None = None
    company_name: str
    can_change: bool


class NewQuestion(BaseModel):
    """What a run asks. The step is the exact call that waits for a yes, and None if the answer is words."""

    text: str
    detail: str | None
    yes_label: str | None
    link_label: str | None
    step: Step | None


class _QuestionFields(BaseModel):
    question_id: str
    employee_id: str
    case_id: str
    kind: Literal["step", "website", "address", "login", "responsibilities_change", "free", "budget"]
    text: str
    detail: str | None
    yes_label: str | None
    link_label: str | None
    status: Literal["open", "yes", "no", "answered", "expired", "replaced"]
    created_at: UTCDatetime
    expires_at: UTCDatetime | None
    answered_by: str | None
    answered_at: UTCDatetime | None


class StoredQuestion(_QuestionFields):
    organization_id: str
    step: Step | None
    # A yes counts once. It's used from right before its step runs, or when it's over.
    used: bool


class ShownStep(BaseModel):
    tool: str
    arguments: dict[str, Any]


class EmployeeQuestion(_QuestionFields):
    """A question as a page gets it."""

    step: ShownStep | None
    can_answer: bool


class EmployeeCase(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    case_id: str
    organization_id: str
    employee_id: str
    notes: str | None


class EmployeeEntry(BaseModel):
    entry_id: str
    case_id: str
    case_title: str | None
    kind: EntryKind
    written_by: str
    text: str | None
    data: dict[str, Any] | None
    status: Literal["started", "done", "failed"] | None
    workflow_run_id: str | None
    created_at: UTCDatetime
    read_by_run_id: str | None = Field(exclude=True)


class NewLine(BaseModel):
    heading: LineHeading
    text: str


class EditedLine(NewLine):
    id: str | None = None


class TrainRequest(BaseModel):
    """`description` is what somebody typed, `lines` come from the gallery. A request has one of them."""

    description: str | None = None
    lines: list[NewLine] | None = None
    role_id: str | None = None
    title: str | None = None
    name: str | None = None
    picture_key: str | None = None
    time_zone: str


class ChangeEmployeeRequest(BaseModel):
    name: str | None = None
    title: str | None = None
    picture_key: str | None = None
    monthly_budget_credits: Annotated[int, Field(ge=0)] | None = None
    reminder_minutes: Annotated[int, Field(gt=0)] | None = None
    cancel_minutes: int | None = None
    time_zone: str | None = None
    signature_says_ai: bool | None = None


class SaveResponsibilitiesRequest(BaseModel):
    lines: list[EditedLine]
    expected_version: int


class TalkEntry(BaseModel):
    by: Literal["person", "employee"]
    text: str


class LastChange(BaseModel):
    """The employee's last change to a line. `line` is None if they took it out, `was` is None if they added it."""

    line: int | None
    was: NewLine | None


class SuggestRequest(BaseModel):
    text: str
    lines: list[NewLine]
    talk: list[TalkEntry]
    last: list[LastChange]

    @model_validator(mode="after")
    def check_last(self) -> Self:
        for change in self.last:
            if change.line is not None and not 0 <= change.line < len(self.lines):
                raise ValueError("The last change refers to a line that isn't there.")
        return self


class LineChange(BaseModel):
    line: int | None
    heading: LineHeading
    text: str | None


class Suggestion(BaseModel):
    changes: list[LineChange]
    said: str


class MessageRequest(BaseModel):
    """With `question_id`, the text answers this question."""

    text: str
    client_id: UUID
    question_id: str | None = None


class AnswerRequest(BaseModel):
    answer: Literal["yes", "no"]


class EmployeesResponse(BaseModel):
    employees: list[Employee]
    questions: list[EmployeeQuestion]


class EntryResponse(BaseModel):
    entry: EmployeeEntry


class EntriesResponse(BaseModel):
    entries: list[EmployeeEntry]
    has_more: bool
