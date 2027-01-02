from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import structlog
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    field_serializer,
    field_validator,
    model_validator,
)

from skyvern.forge import app
from skyvern.forge.sdk.ember.connected_accounts import request_user_id
from skyvern.forge.sdk.ember.human_input_wait import pause_human_input
from skyvern.forge.sdk.ember.secret_scrub import scrub_secrets_from_text
from skyvern.forge.sdk.integrations.connected_accounts import (
    IncompleteConnectionRead,
    OrgConnection,
    org_connections,
)
from skyvern.forge.sdk.schemas.credentials import CredentialType
from skyvern.forge.sdk.schemas.ember_turn_outcome import ConnectedAccountChoice
from skyvern.forge.sdk.schemas.google_oauth import STATE_ACTIVE
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.schemas.workflow_run_groups import WorkflowRunGroupItemOutcome
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.raw_secret_redaction import redact_raw_secrets_for_prompt

if TYPE_CHECKING:
    from skyvern.forge.sdk.ember.context import EmberContext
    from skyvern.forge.sdk.ember.request_policy import RequestPolicy

LOG = structlog.get_logger()


class QuestionChoiceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    recommended: bool = Field(
        default=False,
        description="True for the one choice you would go with unless the user prefers another.",
    )
    detail_prompt: str | None = Field(
        default=None,
        description="Set when this choice cannot be acted on without more detail (e.g. 'Which restaurant?').",
    )
    connection_id: str | None = Field(
        default=None,
        description=(
            "Set only when picking this choice means using that connected Google account (its id from "
            "list_integrations); the pick then approves it. Leave it unset on a choice that declines, skips or means "
            "anything else."
        ),
    )

    @field_validator("detail_prompt")
    @classmethod
    def _blank_prompt_is_none(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None


class QuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1)
    choices: list[QuestionChoiceInput] = Field(default_factory=list)
    account_provider: Literal["google"] | None = Field(
        default=None,
        description=(
            "Set to ask the user to pick one of the organization's connected accounts of this provider. The server "
            "lists the accounts, so give no `choices`."
        ),
    )

    @model_validator(mode="after")
    def _account_part_has_no_choices(self) -> QuestionInput:
        if self.account_provider is not None and self.choices:
            raise ValueError("An account part takes no choices; the server lists the accounts")
        return self

    # Strict tool schemas are not enforced on every LiteLLM provider, so a bare label still parses.
    @field_validator("choices", mode="before")
    @classmethod
    def _accept_bare_labels(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [{"text": choice} if isinstance(choice, str) else choice for choice in value]


class AskUserArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parts: list[QuestionInput] = Field(min_length=1)


class QuestionChoice(BaseModel):
    choice_id: str
    text: str
    recommended: bool = Field(default=False, exclude_if=lambda recommended: not recommended)
    detail_prompt: str | None = Field(default=None, exclude_if=lambda prompt: prompt is None)
    # The server-read account a marked choice approves; the tray shows it beside the choice text.
    account: ConnectedAccountChoice | None = Field(default=None, exclude_if=lambda account: account is None)


class QuestionPart(BaseModel):
    part_id: str
    prompt: str
    choices: list[QuestionChoice] = Field(default_factory=list)
    account_provider: Literal["google"] | None = Field(default=None, exclude_if=lambda provider: provider is None)
    # Server-read rows; an answer picks one by putting its connection_id in choice_id.
    account_choices: list[ConnectedAccountChoice] = Field(default_factory=list, exclude_if=lambda choices: not choices)

    def account_choice(self, connection_id: str | None) -> ConnectedAccountChoice | None:
        return next((choice for choice in self.account_choices if choice.connection_id == connection_id), None)


class QuestionAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    part_id: str
    choice_id: str | None = None
    text: str | None = None


ACCOUNT_GROUP_SUBMIT_TOOL_NAME = "run_workflow_for_accounts"
ACCOUNT_GROUP_STATUS_TOOL_NAME = "get_account_group_status"
ACCOUNT_GROUP_CANCEL_TOOL_NAME = "cancel_account_group"
ACCOUNT_GROUP_HOLD_TOOL_NAME = "hold_account_group"
ACCOUNT_GROUP_RESUME_TOOL_NAME = "resume_account_group"
RUN_GROUP_CHECK_BACK_TOOL_NAME = "check_back_on_run_group"
RUN_GROUP_RESULTS_TOOL_NAME = "get_run_group_results"
SINGLE_RUN_TOOL_NAME = "run_saved_workflow"
INPUT_GROUP_TOOL_NAME = "run_workflow_for_inputs"
ASK_USER_TOOL_NAME = "ask_user"

REPEAT_RISK_OUTCOMES = (
    WorkflowRunGroupItemOutcome.completed,
    WorkflowRunGroupItemOutcome.unknown,
    WorkflowRunGroupItemOutcome.pending,
    WorkflowRunGroupItemOutcome.in_progress,
)

ROW_GROUP_PAGE_SIZE = 25


class AccountGroupDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved: bool
    credential_ids: list[str] = Field(default_factory=list)
    # An input group's row keys travel here, never in credential_ids, which the folder guard reads as logins.
    item_keys: list[str] | None = Field(default=None, exclude_if=lambda keys: keys is None)

    @property
    def selected_ids(self) -> list[str]:
        return self.item_keys if self.item_keys is not None else self.credential_ids


class AccountGroupRow(BaseModel):
    credential_id: str
    label: str
    identity: str = ""
    prior_outcome: WorkflowRunGroupItemOutcome | None = None
    last_group_id: str | None = None
    preselected: bool = True
    parameter_key: str | None = Field(default=None, exclude_if=lambda key: key is None)
    # A row group's label carries up to 80 characters of these values into tool results, and status reads labels
    # from any chat on the same workflow.
    inputs: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda inputs: inputs is None)


class RunCostFacts(BaseModel):
    runs_to_start: int | None = Field(default=None, exclude_if=lambda count: count is None)
    based_on_run_id: str | None = Field(default=None, exclude_if=lambda run_id: run_id is None)
    based_on_credits: int | None = Field(default=None, exclude_if=lambda credits: credits is None)
    blocks_completed: int | None = Field(default=None, exclude_if=lambda count: count is None)
    blocks_total: int | None = Field(default=None, exclude_if=lambda count: count is None)
    estimate_from_one_run: int | None = Field(default=None, exclude_if=lambda credits: credits is None)
    balance_credits: int | None = Field(default=None, exclude_if=lambda credits: credits is None)
    credits_note: str | None = Field(default=None, exclude_if=lambda note: note is None)
    stop_rule: str | None = Field(default=None, exclude_if=lambda rule: rule is None)

    def for_runs(self, count: int) -> RunCostFacts:
        if self.runs_to_start is None:
            return self
        estimate = (
            count * self.based_on_credits
            if self.estimate_from_one_run is not None and self.based_on_credits is not None
            else None
        )
        return self.model_copy(update={"runs_to_start": count, "estimate_from_one_run": estimate})

    def not_started(self) -> RunCostFacts:
        return self.model_copy(update={"runs_to_start": None, "estimate_from_one_run": None})


class AccountGroupReview(BaseModel):
    workflow_permanent_id: str
    workflow_id: str
    version: int
    workflow_title: str
    modified_at: datetime
    definition_hash: str
    credential_parameter_key: str
    action_summary: str
    common_inputs: dict[str, JsonValue] = Field(default_factory=dict)
    single_run: bool = Field(default=False, exclude_if=lambda single_run: not single_run)
    # One run per input row: a row's credential_id holds the row's key, and its inputs are that run's parameters.
    row_group: bool = Field(default=False, exclude_if=lambda row_group: not row_group)
    max_concurrency: int | None = Field(default=None, exclude_if=lambda count: count is None)
    credential_inputs: dict[str, str] = Field(default_factory=dict, exclude_if=lambda inputs: not inputs)
    workflow_run_id: str | None = Field(default=None, exclude_if=lambda run_id: run_id is None)
    # A single run that first saves the chat's unsaved draft, bound to the proposal token the user reviewed.
    saves_draft: bool = Field(default=False, exclude_if=lambda saves_draft: not saves_draft)
    proposal_owner_turn_id: str | None = Field(default=None, exclude_if=lambda turn_id: turn_id is None)
    proposal_revision: int | None = Field(default=None, exclude_if=lambda revision: revision is None)
    draft_tested: bool = Field(default=False, exclude_if=lambda tested: not tested)
    tested_workflow_run_id: str | None = Field(default=None, exclude_if=lambda run_id: run_id is None)
    cost: RunCostFacts | None = Field(default=None, exclude_if=lambda cost: cost is None)
    # On the card only: the tool results copy `cost`, never these values.
    based_on_inputs: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda inputs: inputs is None)
    saved_workflow_id: str | None = Field(default=None, exclude_if=lambda workflow_id: workflow_id is None)
    saved_version: int | None = Field(default=None, exclude_if=lambda version: version is None)
    run_started: bool | None = Field(default=None, exclude_if=lambda started: started is None)
    # The version an Accept of this card's exact proposal token saved while the card waited.
    accepted_workflow_id: str | None = Field(default=None, exclude_if=lambda workflow_id: workflow_id is None)
    accepted_version: int | None = Field(default=None, exclude_if=lambda version: version is None)
    accepted_modified_at: datetime | None = Field(default=None, exclude_if=lambda modified_at: modified_at is None)
    clean_group_run_id: str | None = None
    credential_parameter_used_by: list[str] = Field(default_factory=list)
    rows: list[AccountGroupRow]
    workflow_run_group_id: str | None = None
    # Stored here rather than on QuestionResponse, whose older versions forbid unknown fields.
    decision: AccountGroupDecision | None = Field(default=None, exclude_if=lambda decision: decision is None)

    def repeated_after_prior_effect(self, approved_ids: list[str]) -> list[AccountGroupRow]:
        return [
            row for row in self.rows if row.credential_id in approved_ids and row.prior_outcome in REPEAT_RISK_OUTCOMES
        ]


class AccountGroupRunRow(BaseModel):
    credential_id: str
    label: str
    workflow_run_id: str
    run_status: WorkflowRunStatus | None
    outcome: WorkflowRunGroupItemOutcome


class AccountGroupCancelReview(BaseModel):
    workflow_run_group_id: str
    unfinished_rows: list[AccountGroupRunRow]
    unfinished_count: int | None = Field(default=None, exclude_if=lambda count: count is None)
    decision: AccountGroupDecision | None = Field(default=None, exclude_if=lambda decision: decision is None)


class AccountGroupResumeReview(BaseModel):
    workflow_run_group_id: str
    version: int
    start_version: int | None
    pending_count: int
    workflow_id: str
    workflow_modified_at: datetime
    decision: AccountGroupDecision | None = Field(default=None, exclude_if=lambda decision: decision is None)


class SkillWriteReview(BaseModel):
    action: Literal["save", "delete"]
    name: str
    # The live version the save replaces or the delete removes; None when the save starts a new skill.
    live_version: int | None
    skill_md: str | None = Field(default=None, exclude_if=lambda text: text is None)
    # The save keeps the skill's source run ids, so `skill_md` may hold run data.
    from_runs: bool = False
    decision: AccountGroupDecision | None = Field(default=None, exclude_if=lambda decision: decision is None)


WORKFLOW_COPY_TOOL_NAME = "copy_saved_workflow"
WORKFLOW_COPY_UNKNOWN_NOTE = "The save did not report a result, so a copy may or may not have been saved."


class WorkflowCopyReview(BaseModel):
    workflow_permanent_id: str
    workflow_id: str
    version: int
    workflow_title: str
    modified_at: datetime
    pending_proposal_excluded: bool = Field(default=False, exclude_if=lambda excluded: not excluded)
    claimed_at: datetime | None = Field(default=None, exclude_if=lambda claimed: claimed is None)
    copy_workflow_permanent_id: str | None = Field(default=None, exclude_if=lambda copy_id: copy_id is None)
    # Why the server saved no copy. An approved card with neither this nor a copy id has an unknown result.
    failure: str | None = Field(default=None, exclude_if=lambda failure: failure is None)
    decision: AccountGroupDecision | None = Field(default=None, exclude_if=lambda decision: decision is None)


CREDENTIAL_DELETE_TOOL_NAME = "delete_saved_credentials"
MAX_CREDENTIALS_PER_CARD = 50
CREDENTIAL_DELETE_CONCURRENCY = 5
CREDENTIAL_DELETE_TIMEOUT = timedelta(seconds=30)
CREDENTIAL_DELETE_RECORD_ATTEMPTS = 3
CREDENTIAL_DELETE_RECORD_RETRY_DELAY = timedelta(seconds=1)
# Past this, a claim whose outcomes never arrived (the deleting process died) resolves with its entries failed. A
# workflow copy's claim shares it, and resolves with an unknown result.
CREDENTIAL_DELETE_CLAIM_LEASE = (
    math.ceil(MAX_CREDENTIALS_PER_CARD / CREDENTIAL_DELETE_CONCURRENCY) * CREDENTIAL_DELETE_TIMEOUT
    + CREDENTIAL_DELETE_RECORD_ATTEMPTS * CREDENTIAL_DELETE_RECORD_RETRY_DELAY
    + timedelta(minutes=1)
)
CREDENTIAL_DELETE_OUTCOME_NOTE = (
    "Only entries with outcome deleted are confirmed deleted. A failed entry may or may not still be saved, a "
    "not_found entry was already gone, and entries the user did not select were not touched."
)


class CredentialDeleteRow(BaseModel):
    credential_id: str
    name: str
    credential_type: CredentialType


class CredentialDeleteOutcome(BaseModel):
    credential_id: str
    # failed covers a vault error or timeout, after which the entry may or may not still be saved.
    outcome: Literal["deleted", "not_found", "failed"]


class CredentialDeleteReview(BaseModel):
    rows: list[CredentialDeleteRow]
    total_credential_count: int
    claimed_at: datetime | None = Field(default=None, exclude_if=lambda claimed: claimed is None)
    confirmed_by: str | None = Field(default=None, exclude_if=lambda user: user is None)
    approved_credential_ids: list[str] | None = Field(default=None, exclude_if=lambda ids: ids is None)
    outcomes: list[CredentialDeleteOutcome] | None = Field(default=None, exclude_if=lambda outcomes: outcomes is None)

    def outcome_rows(self) -> list[dict[str, str]]:
        names = {row.credential_id: row for row in self.rows}
        return [
            {
                "credential_id": item.credential_id,
                "name": names[item.credential_id].name,
                "credential_type": names[item.credential_id].credential_type.value,
                "outcome": item.outcome,
            }
            for item in self.outcomes or []
        ]


class QuestionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answers: list[QuestionAnswer] = Field(default_factory=list)
    text: str | None = None
    skipped: bool = False
    # Server-owned result of screening the free-text answer. It is persisted
    # with the interaction so active and reconstructed policies enforce the
    # same trust floor without retaining the detected literal.
    raw_secret_detected: bool = Field(default=False, exclude_if=lambda detected: not detected)
    # Server-owned: answered by the turn's starter, whose authority the turn's writes use. Stored only when False,
    # because a backend rolled back past this field reads stored responses with extra="forbid".
    from_starter: bool = Field(default=True, exclude_if=lambda from_starter: from_starter)


class QuestionInteraction(BaseModel):
    interaction_id: str
    turn_id: str
    tool_call_id: str
    parts: list[QuestionPart]
    status: Literal["pending", "resolved", "cancelled", "interrupted"] = "pending"
    response: QuestionResponse | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    resolved_at: datetime | None = None
    account_group_review: AccountGroupReview | None = Field(default=None, exclude_if=lambda review: review is None)
    account_group_cancel: AccountGroupCancelReview | None = Field(
        default=None, exclude_if=lambda review: review is None
    )
    account_group_resume: AccountGroupResumeReview | None = Field(
        default=None, exclude_if=lambda review: review is None
    )
    credential_delete_review: CredentialDeleteReview | None = Field(
        default=None, exclude_if=lambda review: review is None
    )
    skill_write_review: SkillWriteReview | None = Field(default=None, exclude_if=lambda review: review is None)
    workflow_copy_review: WorkflowCopyReview | None = Field(default=None, exclude_if=lambda review: review is None)

    @field_serializer("skill_write_review", mode="wrap")
    def _skill_text_only_while_pending(
        self, review: SkillWriteReview | None, handler: SerializerFunctionWrapHandler
    ) -> Any:
        # Only the pending approver needs the proposed text; kept in chat history, it would reach readers who may
        # not read the runs it came from.
        if review is not None and self.status != "pending":
            review = review.model_copy(update={"skill_md": None})
        return handler(review)

    @property
    def claimed_at(self) -> datetime | None:
        review = self.credential_delete_review or self.workflow_copy_review
        return review.claimed_at if review is not None else None

    @property
    def awaiting_answer(self) -> bool:
        # A confirmed deletion or copy stays pending while it runs, and nothing but its outcome may end it.
        return self.status == "pending" and self.claimed_at is None

    @property
    def last_activity_at(self) -> datetime | None:
        return max((at for at in (self.resolved_at, self.claimed_at) if at is not None), default=None)

    @property
    def claimed_credential_ids(self) -> list[str]:
        review = self.credential_delete_review
        if review is None or review.claimed_at is None:
            return []
        return list(review.approved_credential_ids or [])

    @property
    def account_group_decision(self) -> AccountGroupDecision | None:
        if self.account_group_review is not None:
            return self.account_group_review.decision
        if self.skill_write_review is not None:
            return self.skill_write_review.decision
        if self.workflow_copy_review is not None:
            return self.workflow_copy_review.decision
        if self.account_group_resume is not None:
            return self.account_group_resume.decision
        return self.account_group_cancel.decision if self.account_group_cancel is not None else None

    def _picked(self) -> list[tuple[QuestionPart, str]]:
        if self.status != "resolved" or self.response is None or self.response.skipped:
            return []
        parts = {part.part_id: part for part in self.parts}
        return [
            (parts[answer.part_id], answer.choice_id)
            for answer in self.response.answers
            if answer.part_id in parts and answer.choice_id is not None
        ]

    def account_picks(self) -> list[str]:
        return [
            account.connection_id
            for part, choice_id in self._picked()
            if (account := part.account_choice(choice_id)) is not None
        ]

    def picked_choice_connection_ids(self) -> list[str]:
        return [
            choice.account.connection_id
            for part, choice_id in self._picked()
            for choice in part.choices
            if choice.choice_id == choice_id and choice.account is not None
        ]

    def typed_texts(self) -> list[str]:
        if self.status != "resolved" or self.response is None or self.response.skipped:
            return []
        typed = [answer.text for answer in self.response.answers if answer.text]
        return [*typed, *([self.response.text] if self.response.text else [])]

    def tool_result(self) -> dict[str, Any]:
        if self.status != "resolved" or self.response is None:
            raise ValueError("Question has no accepted response")
        if self.account_group_review is not None and self.account_group_review.single_run:
            decision = self.account_group_decision
            approved = decision is not None and decision.approved
            review = self.account_group_review
            run_id = review.workflow_run_id
            result: dict[str, Any] = {
                "ok": True,
                "interaction_id": self.interaction_id,
                "tool_call_id": self.tool_call_id,
                "approved": approved,
                # The link is written before the run is created, so a linked run may not exist.
                "dispatched": True if review.run_started else None if run_id is not None else False,
                "workflow_run_id": run_id,
            }
            if review.saved_version is not None:
                result["saved_version"] = review.saved_version
            return result
        if self.account_group_review is not None:
            decision = self.account_group_decision
            approved_ids = decision.selected_ids if decision is not None and decision.approved else []
            group_id = self.account_group_review.workflow_run_group_id
            # None: approved, but no group is linked, so whether it was submitted is unknown.
            dispatched = True if group_id is not None else (None if approved_ids else False)
            if self.account_group_review.row_group:
                repeated = self.account_group_review.repeated_after_prior_effect(approved_ids)
                return {
                    "ok": True,
                    "interaction_id": self.interaction_id,
                    "tool_call_id": self.tool_call_id,
                    "approved": bool(approved_ids),
                    "approved_count": len(approved_ids),
                    "repeated_count": len(repeated),
                    "repeated_after_prior_effect": [
                        row.model_dump(mode="json", include={"label", "prior_outcome"})
                        for row in repeated[:ROW_GROUP_PAGE_SIZE]
                    ],
                    "dispatched": dispatched,
                    "workflow_run_group_id": group_id,
                }
            return {
                "ok": True,
                "interaction_id": self.interaction_id,
                "tool_call_id": self.tool_call_id,
                "approved": bool(approved_ids),
                "approved_credential_ids": approved_ids,
                "repeated_after_prior_effect": [
                    row.model_dump(mode="json", exclude={"identity"})
                    for row in self.account_group_review.repeated_after_prior_effect(approved_ids)
                ],
                "dispatched": dispatched,
                "workflow_run_group_id": group_id,
            }
        if self.credential_delete_review is not None:
            review = self.credential_delete_review
            return {
                "ok": True,
                "interaction_id": self.interaction_id,
                "tool_call_id": self.tool_call_id,
                "confirmed": review.outcomes is not None,
                "outcomes": review.outcome_rows(),
                "total_credential_count_at_review": review.total_credential_count,
                "note": CREDENTIAL_DELETE_OUTCOME_NOTE,
            }
        if self.account_group_cancel is not None:
            decision = self.account_group_decision
            return {
                "ok": True,
                "interaction_id": self.interaction_id,
                "tool_call_id": self.tool_call_id,
                "workflow_run_group_id": self.account_group_cancel.workflow_run_group_id,
                "cancel_approved": decision is not None and decision.approved,
            }
        if self.account_group_resume is not None:
            decision = self.account_group_decision
            return {
                "ok": True,
                "interaction_id": self.interaction_id,
                "tool_call_id": self.tool_call_id,
                "workflow_run_group_id": self.account_group_resume.workflow_run_group_id,
                "version": self.account_group_resume.version,
                "resume_approved": decision is not None and decision.approved,
            }
        if self.skill_write_review is not None:
            decision = self.account_group_decision
            return {
                "ok": True,
                "interaction_id": self.interaction_id,
                "tool_call_id": self.tool_call_id,
                "action": self.skill_write_review.action,
                "name": self.skill_write_review.name,
                "approved": decision is not None and decision.approved,
            }
        if self.workflow_copy_review is not None:
            copy_review = self.workflow_copy_review
            approved = copy_review.decision is not None and copy_review.decision.approved
            copied = (
                True
                if copy_review.copy_workflow_permanent_id is not None
                else None
                if approved and copy_review.failure is None
                else False
            )
            copy_result: dict[str, Any] = {
                "copied": copied,
                "approved": approved,
                "source_workflow_permanent_id": copy_review.workflow_permanent_id,
                "source_version": copy_review.version,
                "copy_workflow_permanent_id": copy_review.copy_workflow_permanent_id,
                "ok": True,
                "interaction_id": self.interaction_id,
                "tool_call_id": self.tool_call_id,
            }
            if copy_review.pending_proposal_excluded:
                copy_result["pending_proposal_excluded"] = True
            if copy_review.failure is not None:
                copy_result["failure"] = copy_review.failure
            if copied is None:
                copy_result["note"] = WORKFLOW_COPY_UNKNOWN_NOTE
            return copy_result
        answers = {answer.part_id: answer for answer in self.response.answers}
        parts = []
        for part in self.parts:
            answer = answers.get(part.part_id)
            if part.account_provider is not None:
                account = part.account_choice(answer.choice_id) if answer is not None else None
                parts.append(
                    {
                        "part_id": part.part_id,
                        "prompt": part.prompt,
                        "status": "answered" if answer is not None else "unanswered",
                        "choice": account.model_dump(exclude={"state"}) if account is not None else None,
                        "text": answer.text if answer is not None else None,
                    }
                )
                continue
            choice = next(
                (choice for choice in part.choices if answer is not None and choice.choice_id == answer.choice_id),
                None,
            )
            status = "answered" if answer is not None else "unanswered"
            # A client that predates detail_prompt sends the choice alone.
            if choice is not None and choice.detail_prompt and not (answer and answer.text and answer.text.strip()):
                status = "detail_missing"
            parts.append(
                {
                    "part_id": part.part_id,
                    "prompt": part.prompt,
                    "status": status,
                    "choice": choice.model_dump() if choice is not None else None,
                    "text": answer.text if answer is not None else None,
                }
            )
        general: dict[str, Any] = {
            "ok": True,
            "interaction_id": self.interaction_id,
            "tool_call_id": self.tool_call_id,
            "skipped": self.response.skipped,
            "text": self.response.text,
            "parts": parts,
        }
        if self.response.skipped:
            facts = ["The user skipped this question. No choice or text was sent."]
            for part in self.parts:
                lead = next((choice for choice in part.choices if choice.recommended), None)
                if part.account_provider is not None or lead is None or lead.account or lead.detail_prompt:
                    continue
                texts = [choice.text for choice in part.choices]
                joined = texts[0] if len(texts) == 1 else f"{', '.join(texts[:-1])} and {texts[-1]}"
                facts.append(
                    f'Your question was "{part.prompt}" with the choices {joined}. You marked {lead.text} as recommended.'
                )
            facts.append("Skipping approves no saved login or connected account.")
            general["facts"] = facts
        return general


QUESTION_HEARTBEAT_GRACE = timedelta(seconds=30)
QUESTION_CLIENT_GRACE = timedelta(minutes=5)
DETACHED_QUESTION_CLIENT_GRACE = timedelta(minutes=30)
QUESTION_POLL_SECONDS = 1.0
QUESTION_CLEANUP_TIMEOUT_SECONDS = 5.0
_PENDING_QUESTION_CLEANUPS: set[asyncio.Task[QuestionInteraction | None]] = set()


def _release_question_cleanup(task: asyncio.Task[QuestionInteraction | None]) -> None:
    _PENDING_QUESTION_CLEANUPS.discard(task)
    if not task.cancelled():
        task.exception()  # Database failures are logged by the repository.


def question_wait_is_live(heartbeat_at: datetime | None, now: datetime) -> bool:
    return heartbeat_at is not None and now - heartbeat_at < QUESTION_HEARTBEAT_GRACE


def create_question_interaction(
    arguments: AskUserArguments,
    *,
    turn_id: str,
    tool_call_id: str,
    ctx: EmberContext | None = None,
    account_choices: list[ConnectedAccountChoice] | None = None,
    marked_accounts: dict[str, ConnectedAccountChoice] | None = None,
) -> QuestionInteraction:
    def safe_text(text: str) -> str:
        if ctx is not None:
            text = scrub_secrets_from_text(ctx, text)
        return redact_raw_secrets_for_prompt(text)

    def choices(part: QuestionInput) -> list[QuestionChoice]:
        lead = next((choice for choice in part.choices if choice.recommended), None)
        return [
            QuestionChoice(
                choice_id=uuid4().hex,
                text=safe_text(choice.text),
                recommended=choice is lead,
                detail_prompt=safe_text(choice.detail_prompt) if choice.detail_prompt else None,
                account=(marked_accounts or {}).get(choice.connection_id) if choice.connection_id else None,
            )
            for choice in sorted(part.choices, key=lambda choice: choice is not lead)
        ]

    return QuestionInteraction(
        interaction_id=uuid4().hex,
        turn_id=turn_id,
        tool_call_id=tool_call_id,
        parts=[
            QuestionPart(
                part_id=uuid4().hex,
                prompt=safe_text(part.prompt),
                choices=choices(part),
                account_provider=part.account_provider,
                account_choices=list(account_choices or []) if part.account_provider is not None else [],
            )
            for part in arguments.parts
        ],
    )


def _validate_account_group_decision(
    interaction: QuestionInteraction, response: QuestionResponse, decision: AccountGroupDecision | None
) -> None:
    review = interaction.account_group_review
    if interaction.credential_delete_review is not None:
        if not response.skipped or decision is not None:
            raise ValueError("A credential deletion is confirmed on its card; this route only declines it")
        return
    if interaction.skill_write_review is not None:
        if response.answers or response.text is not None:
            raise ValueError("A skill review takes only a decision")
        if decision is None and not response.skipped:
            raise ValueError("A skill review requires a decision")
        if decision is not None and (decision.credential_ids or decision.item_keys is not None):
            raise ValueError("A skill review approves only the change it shows")
        return
    if interaction.workflow_copy_review is not None:
        if not response.skipped or decision is not None:
            raise ValueError("A copy is approved on its card; this route only declines it")
        return
    if interaction.account_group_cancel is not None:
        if response.answers or response.text is not None:
            raise ValueError("A cancel review takes only a decision")
        if decision is None and not response.skipped:
            raise ValueError("A cancel review requires a decision")
        if decision is not None and (decision.credential_ids or decision.item_keys is not None):
            raise ValueError("A cancel review stops the whole group, not chosen accounts")
        return
    if interaction.account_group_resume is not None:
        if response.answers or response.text is not None:
            raise ValueError("A resume review takes only a decision")
        if decision is None and not response.skipped:
            raise ValueError("A resume review requires a decision")
        if decision is not None and (decision.credential_ids or decision.item_keys is not None):
            raise ValueError("A resume review resumes the whole group, not chosen rows")
        return
    if review is None:
        if decision is not None:
            raise ValueError("This question has no account review")
        return
    if response.answers or response.text is not None:
        raise ValueError("An account review takes only a decision")
    if decision is None:
        if not response.skipped:
            raise ValueError("An account review requires a decision")
        return
    if decision.item_keys is not None and not review.row_group:
        raise ValueError("Only an input group review takes item_keys")
    if not decision.approved:
        if decision.credential_ids or decision.item_keys:
            raise ValueError("A declined review approves no accounts")
        return
    if review.single_run:
        if sorted(decision.credential_ids) != sorted(row.credential_id for row in review.rows):
            raise ValueError("A single run is approved with exactly the accounts it showed")
        return
    if review.row_group and (decision.credential_ids or decision.item_keys is None):
        raise ValueError("An input group approval lists its rows in item_keys")
    item = "row" if review.row_group else "account"
    selected = decision.selected_ids
    if not selected:
        raise ValueError(f"Approve at least one {item}")
    if len(set(selected)) != len(selected):
        raise ValueError(f"An approval lists the same {item} twice")
    if not set(selected) <= {row.credential_id for row in review.rows}:
        raise ValueError(f"An approval lists {item}s the review did not")


def resolve_question_response(
    interaction: QuestionInteraction,
    response: QuestionResponse,
    account_group_decision: AccountGroupDecision | None = None,
) -> QuestionInteraction:
    if not interaction.awaiting_answer:
        raise ValueError("Question is no longer pending")
    if response.skipped and (response.answers or response.text is not None or account_group_decision):
        raise ValueError("A skipped response cannot also contain answers")
    _validate_account_group_decision(interaction, response, account_group_decision)
    parts = {part.part_id: part for part in interaction.parts}
    answered: set[str] = set()
    for answer in response.answers:
        part = parts.get(answer.part_id)
        if part is None:
            raise ValueError("Unknown question part")
        if answer.part_id in answered:
            raise ValueError("A response contains a duplicate part")
        answered.add(answer.part_id)
        offered = {choice.choice_id for choice in part.choices} | {
            choice.connection_id for choice in part.account_choices if choice.state == STATE_ACTIVE
        }
        if answer.choice_id is not None and answer.choice_id not in offered:
            raise ValueError("Unknown choice for this part")
        if answer.choice_id is None and answer.text is None:
            raise ValueError("An answer requires a choice or text")
    decided: dict[str, Any] = {}
    if interaction.account_group_review is not None:
        decided["account_group_review"] = interaction.account_group_review.model_copy(
            update={"decision": account_group_decision}
        )
    if interaction.account_group_cancel is not None:
        decided["account_group_cancel"] = interaction.account_group_cancel.model_copy(
            update={"decision": account_group_decision}
        )
    if interaction.skill_write_review is not None:
        decided["skill_write_review"] = interaction.skill_write_review.model_copy(
            update={"decision": account_group_decision}
        )
    if interaction.account_group_resume is not None:
        decided["account_group_resume"] = interaction.account_group_resume.model_copy(
            update={"decision": account_group_decision}
        )
    return interaction.model_copy(
        update={
            "status": "resolved",
            "response": response.model_copy(deep=True),
            "resolved_at": datetime.now(UTC),
            **decided,
        }
    )


def claim_credential_deletion(
    interaction: QuestionInteraction, approved_ids: list[str], confirmed_by: str | None
) -> QuestionInteraction:
    review = interaction.credential_delete_review
    if review is None:
        raise ValueError("This question has no credential deletion")
    if not interaction.awaiting_answer:
        raise ValueError("This deletion was already answered")
    if not approved_ids:
        raise ValueError("Select at least one credential")
    if len(set(approved_ids)) != len(approved_ids):
        raise ValueError("A confirmation lists a credential twice")
    if not set(approved_ids) <= {row.credential_id for row in review.rows}:
        raise ValueError("A confirmation lists a credential the card did not")
    return interaction.model_copy(
        update={
            "credential_delete_review": review.model_copy(
                update={
                    "claimed_at": datetime.now(UTC),
                    "confirmed_by": confirmed_by,
                    "approved_credential_ids": list(approved_ids),
                }
            )
        }
    )


def finish_credential_deletion(
    interaction: QuestionInteraction, outcomes: list[CredentialDeleteOutcome]
) -> QuestionInteraction:
    review = interaction.credential_delete_review
    if review is None or review.claimed_at is None or interaction.status != "pending":
        raise ValueError("This deletion was not claimed")
    return interaction.model_copy(
        update={
            "status": "resolved",
            "response": QuestionResponse(),
            "resolved_at": datetime.now(UTC),
            "credential_delete_review": review.model_copy(update={"outcomes": list(outcomes)}),
        }
    )


def claim_workflow_copy(interaction: QuestionInteraction, from_starter: bool) -> QuestionInteraction:
    review = interaction.workflow_copy_review
    if review is None:
        raise ValueError("This question has no copy review")
    if not interaction.awaiting_answer:
        raise ValueError("This card was already answered")
    return interaction.model_copy(
        update={
            "response": QuestionResponse(from_starter=from_starter),
            "workflow_copy_review": review.model_copy(
                update={
                    "claimed_at": datetime.now(UTC),
                    "decision": AccountGroupDecision(approved=True, credential_ids=[]),
                }
            ),
        }
    )


def finish_workflow_copy(
    interaction: QuestionInteraction, *, copy_workflow_permanent_id: str | None = None, failure: str | None = None
) -> QuestionInteraction:
    review = interaction.workflow_copy_review
    if review is None or review.claimed_at is None or interaction.status != "pending":
        raise ValueError("This copy was not claimed")
    return interaction.model_copy(
        update={
            "status": "resolved",
            "resolved_at": datetime.now(UTC),
            "workflow_copy_review": review.model_copy(
                update={"copy_workflow_permanent_id": copy_workflow_permanent_id, "failure": failure}
            ),
        }
    )


def question_claim_lease_expired(interaction: QuestionInteraction, now: datetime) -> bool:
    return (
        interaction.status == "pending"
        and interaction.claimed_at is not None
        and now - interaction.claimed_at >= CREDENTIAL_DELETE_CLAIM_LEASE
    )


def settle_unrecorded_claim(interaction: QuestionInteraction) -> QuestionInteraction:
    if interaction.workflow_copy_review is not None:
        return finish_workflow_copy(interaction)
    return fail_unrecorded_credential_deletion(interaction)


def fail_unrecorded_credential_deletion(interaction: QuestionInteraction) -> QuestionInteraction:
    review = interaction.credential_delete_review
    if review is None:
        raise ValueError("This question has no credential deletion")
    recorded = list(review.outcomes or [])
    seen = {item.credential_id for item in recorded}
    failed = [
        CredentialDeleteOutcome(credential_id=credential_id, outcome="failed")
        for credential_id in interaction.claimed_credential_ids
        if credential_id not in seen
    ]
    return finish_credential_deletion(interaction, [*recorded, *failed])


async def wait_for_interaction(ctx: EmberContext, interaction: QuestionInteraction) -> QuestionInteraction:
    """Show one recorded interaction and return it once the user's response is accepted."""
    if ctx.workflow_copilot_chat_id is None or ctx.stream is None:
        raise ValueError("An Ember question requires an active Ember chat")
    repo = app.DATABASE.workflow_params
    chat_id = ctx.workflow_copilot_chat_id
    with pause_human_input(ctx, "question"):
        await repo.start_ember_question(ctx.organization_id, chat_id, interaction)
        try:
            await ctx.stream.send(
                {
                    "type": "question_required",
                    "turn_id": ctx.turn_id,
                    "workflow_copilot_chat_id": chat_id,
                    "ember_chat_id": chat_id,
                    "interactions": [interaction.model_dump(mode="json")],
                    "cancel_token": ctx.ember_cancel_token,
                }
            )
            while True:
                recorded = await repo.poll_ember_question(ctx.organization_id, chat_id, interaction.interaction_id)
                if recorded.status == "resolved":
                    if recorded.response is not None and not recorded.response.from_starter:
                        ctx.steered_by_another = True
                    await ctx.stream.send(
                        {
                            "type": "question_resolved",
                            "interaction": recorded.model_dump(mode="json"),
                            "continued": True,
                        }
                    )
                    return recorded
                if recorded.status != "pending":
                    raise asyncio.CancelledError("The question was cancelled or interrupted")
                await asyncio.sleep(QUESTION_POLL_SECONDS)
        finally:
            cleanup = asyncio.create_task(
                repo.interrupt_ember_question(ctx.organization_id, chat_id, interaction.interaction_id)
            )
            _PENDING_QUESTION_CLEANUPS.add(cleanup)
            cleanup.add_done_callback(_release_question_cleanup)
            try:
                _, pending = await asyncio.wait({cleanup}, timeout=QUESTION_CLEANUP_TIMEOUT_SECONDS)
                if pending:
                    with contained_effect("question cleanup timeout log"):
                        LOG.warning("Ember question cleanup timed out", interaction_id=interaction.interaction_id)
            finally:
                if not cleanup.done():
                    cleanup.cancel()


async def _google_account_rows(organization_id: str) -> list[OrgConnection] | None:
    """The org's Google rows, or None when they could not be read."""
    try:
        connections = await org_connections(organization_id, request_user_id(organization_id))
    except IncompleteConnectionRead as incomplete:
        if "google" in incomplete.failed:
            return None
        connections = incomplete.connections
    except Exception:
        LOG.warning("ember_question_account_part_lookup_failed", organization_id=organization_id, exc_info=True)
        return None
    return [connection for connection in connections if connection.provider == "google"]


async def approve_account_picks(
    policy: RequestPolicy, organization_id: str, interaction: QuestionInteraction
) -> list[dict[str, str]]:
    """Approve each account-part pick and marked choice that is still an active Google row, before any dispatch in this
    turn reads the approved set, and return the picks left unapproved."""
    picks = [(connection_id, "account_part") for connection_id in interaction.account_picks()]
    picks += [(connection_id, "marked_choice") for connection_id in interaction.picked_choice_connection_ids()]
    if not picks:
        return []
    rows = await _google_account_rows(organization_id)
    active = set() if rows is None else {connection.id for connection in rows if connection.active}
    unapproved: list[dict[str, str]] = []
    for connection_id, source in picks:
        if connection_id not in active:
            reason = "accounts_unreadable" if rows is None else "account_not_active"
            unapproved.append({"connection_id": connection_id, "reason": reason})
            continue
        policy.approve_connection_pick(connection_id)
        LOG.info(
            "ember_question_account_pick_approved",
            connection_id=connection_id,
            interaction_id=interaction.interaction_id,
            source=source,
        )
    return unapproved


async def ask_user(ctx: EmberContext, arguments: AskUserArguments, tool_call_id: str) -> dict[str, Any]:
    """Display one tool request and deliver its recorded response to this same invocation."""
    has_account_part = any(part.account_provider is not None for part in arguments.parts)
    marked_ids = {
        choice.connection_id for part in arguments.parts for choice in part.choices if choice.connection_id is not None
    }
    rows: list[OrgConnection] = []
    if has_account_part or marked_ids:
        if not ctx.client_supports_account_question_part:
            # An older client shows only the choice text, so the user could not see which account a pick approves.
            return {"ok": False, "status": "unsupported", "error": "This chat's client cannot display accounts."}
        # Only org-wide Google rows: the resolved question is shared chat history, and Microsoft rows are personal.
        google_rows = await _google_account_rows(ctx.organization_id)
        if google_rows is None:
            return {"ok": False, "status": "lookup_failed", "error": "The connected Google accounts could not be read."}
        rows = google_rows
    account_choices: list[ConnectedAccountChoice] = []
    if has_account_part:
        if not any(connection.active for connection in rows):
            return {
                "ok": False,
                "status": "no_active_account",
                "error": (
                    "The organization has no active connected Google account. request_connection offers to connect one."
                ),
            }
        account_choices = [connection.choice() for connection in rows]
    marked_accounts = {
        connection.id: connection.choice() for connection in rows if connection.active and connection.id in marked_ids
    }
    if unknown := sorted(marked_ids - marked_accounts.keys()):
        return {
            "ok": False,
            "status": "unknown_account",
            "error": (
                f"Not an active connected Google account: {', '.join(unknown)}. A choice can mark only an active "
                "Google account."
            ),
        }
    interaction = create_question_interaction(
        arguments,
        turn_id=ctx.turn_id,
        tool_call_id=tool_call_id,
        ctx=ctx,
        account_choices=account_choices,
        marked_accounts=marked_accounts,
    )
    recorded = await wait_for_interaction(ctx, interaction)
    unapproved: list[dict[str, str]] = []
    if ctx.request_policy is not None:
        before = len(ctx.request_policy.canonical_user_message.strip())
        ctx.request_policy.project_question_response(recorded)
        after = len(ctx.request_policy.canonical_user_message.strip())
        ctx.answered_questions.append((before, after, recorded))
        unapproved = await approve_account_picks(ctx.request_policy, ctx.organization_id, recorded)
    if recorded.response is not None and not recorded.response.skipped:
        ctx.credential_recovery_armed = True
    result = recorded.tool_result()
    if unapproved:
        result["accounts_not_approved"] = unapproved
    return result
