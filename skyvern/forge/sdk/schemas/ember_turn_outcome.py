"""Persisted, typed record of one workflow-copilot turn.

Lives under ``schemas/`` so chat-history schemas can embed it without pulling
in any ``copilot/`` business logic — derivation lives in
``skyvern/forge/sdk/ember/turn_outcome.py``.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ResponseKind(StrEnum):
    ANSWER = "answer"
    BUILD = "build"
    CLARIFY = "clarify"
    DIAGNOSE = "diagnose"
    REFUSE = "refuse"
    RECOVER = "recover"


class OutputPolicyReason(StrEnum):
    RAW_SECRET_LEAK = "raw_secret_leak"
    UNAPPROVED_CREDENTIAL_REFERENCE = "unapproved_credential_reference"
    PERSISTENCE_STATE_MISMATCH = "persistence_state_mismatch"
    OUTPUT_POLICY_CONTEXT_MISSING = "output_policy_context_missing"


class ConnectedAccountChoice(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    connection_id: str
    name: str
    state: str
    email_address: str | None = None


class DeliveredOutputFile(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    artifact_id: str
    filename: str


class ConnectedAccountChoiceReference(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    connection_id: str


EmberCancelSource = Literal["escape_key", "stop_button", "api"]
PersistedEmberComposerMode = Literal["ask", "build", "code"]


class EmberRunningBrowserSelection(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    state: Literal["selected", "cleared"]
    browser_session_id: str | None = Field(default=None, max_length=128)


class EmberBrowserAllocation(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    allocation_id: str = Field(min_length=1, max_length=128)
    browser_session_id: str | None = Field(default=None, max_length=128)
    created_this_request: Literal[True] | None = None


class EmberRequestBrowserAllocations(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    organization_id: str
    workflow_permanent_id: str
    workflow_copilot_chat_id: str
    turn_id: str
    request_cancel_token: str | None = None
    allocations: list[EmberBrowserAllocation] = Field(default_factory=list, max_length=64)
    recording_incomplete: bool = False
    truncated: bool = False


class TurnOutcome(BaseModel):
    # extra="ignore" so a rolling deploy that adds a new TurnOutcome field
    # does not make older readers silently treat freshly-written rows as None.
    model_config = ConfigDict(extra="ignore", frozen=True)

    response_kind: ResponseKind
    reason_code: str = ""
    output_policy_reasons: list[OutputPolicyReason] = Field(default_factory=list)
    actuation_obligation_key: str = ""
    normalized_reply_signature: str = ""
    tool_calls: list[str] = Field(default_factory=list)
    terminal_reason: str | None = None
    budget_expired: bool = False
    budget_expiry_source: Literal["deadline", "max_turns"] | None = None
    budget_expiry_report_produced: bool | None = None
    budget_expiry_staged_draft_id: str | None = None
    drain_fingerprint: str | None = None
    # Sits beside terminal_reason so cancel volume groups by gesture in the same
    # query that finds the cancels. None when the request named no source.
    cancel_source: EmberCancelSource | None = None
    blocked_signatures: list[str] = Field(default_factory=list)
    # Durable discriminator for the post-graduation runtime. Historical legacy
    # turns may carry the same effective mode, so analytics must not infer the
    # runtime from copilot_effective_mode alone.
    copilot_runtime: Literal["agent"] | None = None
    copilot_effective_mode: PersistedEmberComposerMode | None = None
    copilot_code_available: bool = False
    copilot_last_code_build_failed: bool = False
    copilot_pending_capability: str | None = None
    copilot_turn_id: str | None = None
    # Durable link back to this turn's opener row. This keeps history
    # correlation correct when concurrent turns finish out of order.
    user_message_id: str | None = None
    # Client-generated per-request correlation value. Retained after the pending
    # marker is cleared so a disconnected client can recover the exact chat.
    request_cancel_token: str | None = None
    request_browser_allocations: EmberRequestBrowserAllocations | None = None
    # True on an interrupted row no late finalizer can replace. Chat history serves every stored
    # interrupted row this way; False only reaches a client from a backend that still replaced rows.
    interrupted_row_final: bool = False
    idempotency_digest: str | None = None
    check_back_arm_id: str | None = None
    connected_account_choices: list[ConnectedAccountChoice] | None = None
    # The stored proposal a Test end-to-end turn left when it offered these choices. A pick refuses if this token
    # changed and becomes a plain turn if a run was bound since.
    test_proposal_owner_turn_id: str | None = None
    test_proposal_revision: int | None = None
    test_proposal_workflow_run_id: str | None = None
    # Hash of the canvas that Test turn submitted; a pick on an unchanged canvas resumes even when the editor never
    # showed the proposal.
    test_proposal_canvas_fingerprint: str | None = None
    # The person whose Test click approved that turn's exact proposal; only their own pick resumes it approved.
    test_proposal_click_approver: str | None = None
    output_files: list[DeliveredOutputFile] | None = None
    running_browser: EmberRunningBrowserSelection | None = None

    @field_validator("output_policy_reasons", mode="before")
    @classmethod
    def _drop_unknown_output_policy_reasons(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        known_reasons: list[OutputPolicyReason] = []
        for raw_reason in value:
            try:
                known_reasons.append(OutputPolicyReason(raw_reason))
            except (TypeError, ValueError):
                continue
        return known_reasons
