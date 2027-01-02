from __future__ import annotations

import ast
import hashlib
import json
import re
import textwrap
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from enum import StrEnum
from itertools import islice
from typing import Any, Literal, Protocol, TypedDict, TypeVar, get_args
from urllib.parse import urlsplit

import structlog
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from skyvern.exceptions import (
    CODE_BLOCK_BROWSER_ACCESS_REFUSED_ERROR_CODE,
    CODE_BLOCK_BROWSER_CAPTURE_FAILED_ERROR_CODE,
    CODE_BLOCK_BROWSER_NOT_ACQUIRED_ERROR_CODE,
    CODE_BLOCK_BROWSER_STAGE_ERROR_CODES,
)
from skyvern.forge.sdk.ember.agent_context import RegisteredDownloadTextError
from skyvern.forge.sdk.ember.build_test_connect_failure import (
    BuildTestConnectFailure,
    BuildTestConnectFailureState,
    build_test_connect_failure_sentence,
)
from skyvern.forge.sdk.ember.build_test_outside_cancel import outside_cancel_from_result, outside_cancel_sentence
from skyvern.forge.sdk.ember.challenge_evidence import (
    MAX_CHALLENGE_FRAME_HOSTS,
    carrier_backed_anti_bot_categories,
    interactive_challenge_controls,
)
from skyvern.forge.sdk.ember.completion_verification import (
    CompletionVerificationResult,
    CriterionVerdict,
    only_degraded_blocking,
)
from skyvern.forge.sdk.ember.composition_evidence import page_evidence_source_matches_run, workflow_target_url
from skyvern.forge.sdk.ember.context import CodeAuthoringRepairContext, PageObstruction
from skyvern.forge.sdk.ember.request_policy import redact_raw_secrets_for_prompt
from skyvern.forge.sdk.ember.run_outcome import RecordedRunOutcome
from skyvern.forge.sdk.ember.workflow_credential_utils import (
    block_credential_ids,
    credential_param_ids,
    parse_workflow_yaml,
    saved_credential_ids,
    workflow_blocks,
)
from skyvern.forge.sdk.workflow.models.code_block_recorder import FillTimeoutObservation, NavigationObservation
from skyvern.forge.sdk.workflow.response_value_caps import without_non_completed_envelopes
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.utils.secret_scrub import scrub_all_registered_from_text
from skyvern.utils.yaml_loader import safe_load_no_dates
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import ActionStatus
from skyvern.webeye.utils.captcha_solver import ChallengeArm, ChallengePageState, ChallengeStatus

LOG = structlog.get_logger()

BuildTestOutcomePhase = Literal["scout_evaluate", "persisted_block_run", "author_time_reject"]
BuildTestOutcomeVerdict = Literal[
    "progress_observed",
    "repairable_failure",
    "authoring_rejected",
    "not_authoritative",
]
BuildTestOutcomeReasonCode = Literal[
    "runtime_block_failure",
    "runtime_missing_output_dependency",
    "synthesized_parameter_binding_ambiguous",
    "code_safety_reject",
    "code_block_unrenderable",
    "credential_scout_reject",
    "schema_incompatibility",
    "verified_success",
    "outcome_not_demonstrated",
    "no_meaningful_output",
    "terminal_challenge_blocker",
    "blocker_reported",
    "failed_run",
    "run_completed_unevaluated",
    "unrecoverable_tool_error",
    "suspicious_success",
    "missing_structural_evidence",
    "unchanged_after_recorded_outcome",
    "metadata_reject",
    "scout_act_observe_hollow_after_interaction",
    "required_input_unbound",
    "definition_contract_unsatisfied",
    "fallback_floor_turn_unsatisfiable",
    "canceled_outside_chat",
]
_TERMINAL_CHALLENGE_REASON_CODES: frozenset[BuildTestOutcomeReasonCode] = frozenset({"terminal_challenge_blocker"})
PostRunPagePathKind = Literal["login", "challenge", "incomplete_navigation", "non_page_outcome"]
PostRunPagePathTargetKind = Literal["form_submit", "navigation", "clickable", "challenge"]
BuildTestPacketWorkflowSource = Literal[
    "accepted_write_readback",
    "turn_start_persisted_readback",
    "unavailable",
    "staged_execution_snapshot",
    "canonical_execution_snapshot",
]
BuildTestPacketUnfinishedKind = Literal[
    "unverified_block",
    "missing_requested_output",
    "requested_output_observation",
]
BuildTestPacketPageCaptureStatus = Literal["captured", "unavailable"]
BuildTestPacketPageCaptureOmission = Literal["screenshot_capture_failed", "page_capture_unavailable"]
BuildTestFailedOperationKind = Literal["browser_operation_failed"]
# Why a turn stopped: an empty model completion, a capacity limit, the failed
# operation's own kind, or the browser connection state the run could not get past.
TerminalCause = Literal[
    "empty_completion",
    "deadline_expired",
    "max_turns_exceeded",
    "browser_operation_failed",
    "already_closed",
    "provisioning_unavailable",
    "cdp_connect_failed",
    "browser_not_obtained",
    "browser_access_refused",
    "browser_capture_failed",
    "occupied",
    "billing_credit_admission_refusal",
    "fixed_ip_incompatible",
    "browser_requirement_unavailable",
    "saved_profile_unresolved",
    "saved_profile_not_applied",
    "unsaved_browser_profile_pick",
    "browser_start_capacity",
]
BuildTestPacketLocatorUnobservedReason = Literal[
    "worker_owned_run",
    "run_browser_unavailable",
    "run_page_unavailable",
    "observation_deadline_exceeded",
    "locator_resolution_failed",
    "identity_read_failed",
]

_STRUCTURAL_KEY_VERSION = "recorded_build_test_outcome:v1"
_AUTHORED_STRUCTURE_VERSION = "recorded_build_test_outcome_authored_structure:v1"
_TEXT_MAX = 180
_REF_TEXT_MAX = 96
_RECORDED_BLOCK_OUTCOME_FACT_LIMIT = 12
_RECORDED_BLOCK_OUTCOME_HEAD_ROWS = 4
_ExecutedRow = tuple[str, str, Mapping[str, object]]
_RECORDED_BLOCK_OUTCOME_FIELD_LIMIT = 8
_VALUE_EXCERPT_MAX = 700
_HISTORY_LIMIT = 8
_PAGE_RESULT_REF_MAX_ITEMS = 6
_INSPECT_PAGE_SOURCE_TOOL = "inspect_page_for_composition"
_UNRECOVERABLE_TOOL_ERROR_CATEGORY = "UNRECOVERABLE_TOOL_ERROR"
_BROWSER_OPERATION_FAILED: BuildTestFailedOperationKind = "browser_operation_failed"
_EXECUTED_BLOCK_STATUSES = frozenset(status.value for status in BlockStatus if status != BlockStatus.skipped)
_FAILED_BLOCK_STATUSES = frozenset({"failed", "terminated", "canceled", "timed_out"})
_COMPLETED_BLOCK_STATUSES = frozenset({BlockStatus.completed.value})
# Sandbox-process faults, not authored-code faults. ``timeout``, ``user_code_error``, and input
# reassembly OOM stay out: workflow edits can make each repairable. ``busy`` is in — a saturated
# runner gate says nothing about the code, so rewriting it cannot help.
INFRASTRUCTURE_RUNNER_ERROR_CODES: frozenset[str] = frozenset(
    {
        "runner_unavailable",
        "protocol_error",
        "internal_error",
        "child_exited",
        "child_no_request",
        "child_malformed_request",
        "busy",
        "parameter_transfer_failed",
    }
)

# The wider question: which failures no rewrite of the block could have prevented. The sandbox
# faults above, plus the two that end a run from outside it — the browser going away and the run
# being cancelled. Both can pass unchanged on the next attempt, so recording them as authored-code
# failures would hold the block open until an edit that had nothing to do with them.
_NOT_AUTHORED_CODE_ERROR_CODES: frozenset[str] = INFRASTRUCTURE_RUNNER_ERROR_CODES | {
    "browser_disconnected",
    "cancelled",
}
_PLAYWRIGHT_LOCATOR_WAIT_RE = re.compile(
    r"waiting for locator\((?P<quote>['\"])(?P<selector>.*?)(?P=quote)\)"
    r"(?P<locator_chain>(?:\.[A-Za-z_][A-Za-z0-9_]*(?:\([^)]*\))?)*)\s+to be (?P<state>[a-z_]+)",
    re.IGNORECASE,
)
_PLAYWRIGHT_HIDDEN_TAG_RE = re.compile(r"locator resolved to hidden <(?P<tag>[a-z0-9:-]+)", re.IGNORECASE)


class PostRunPagePathTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: PostRunPagePathTargetKind
    selector: str = Field(min_length=1)


class PostRunPagePathFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: PostRunPagePathKind
    workflow_run_id: str = Field(min_length=1)
    current_url: str = Field(min_length=1)
    continuation_targets: tuple[PostRunPagePathTarget, ...]
    enter_allowed: bool = False

    @property
    def is_page_path(self) -> bool:
        return self.kind != "non_page_outcome" and bool(self.continuation_targets)


class BuildTestPacketRunBrowser(BaseModel):
    """Which browser this run executed in, relative to the one the chat's tools drive."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ran_outside_this_chats_browser: bool
    note: str


LoopSelectedInput = Literal["loop_variable_reference", "loop_over_parameter_key", "none"]


class LoopInputFact(BaseModel):
    """One for_loop's declared input in the executed definition, and the loop_values its run rows recorded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    block_label: str
    enclosing_loop_label: str | None = None
    loop_over_parameter_key: str | None = None
    producer_block_label: str | None = None
    producer_output_parameter_id: str | None = None
    loop_variable_reference: str | None = None
    selected_input: LoopSelectedInput
    run_rows: int | None = None
    loop_values_counts: list[int | Literal["not_recorded"]] | None = None
    loop_values_counts_omitted: int | None = None


class LoopInputs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_run_id: str | None = None
    workflow_id: str
    workflow_permanent_id: str
    version: int
    loops: list[LoopInputFact]
    loops_omitted: int | None = None


class LoopInputsUnavailable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    executed_definition: Literal["unavailable"] = "unavailable"


UPSTREAM_OUTPUTS_NOT_SUPPLIED_KEY = "upstream_outputs_not_supplied"


class UpstreamOutputNotSupplied(BaseModel):
    """One earlier step's output that the run read and did not have."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    block_label: str
    output_key: str
    read_by: list[str]
    referenced_as: list[str]
    reason: str
    origin_workflow_run_id: str | None = None
    parameter_key: str | None = None
    changed_label: str | None = None
    changed_settings: list[str] | None = None


class SavedProfileNotLoaded(StrEnum):
    NOTHING_STORED = "nothing_stored"
    LOOKUP_FAILED = "lookup_failed"
    NEEDS_RUN_APPROVAL = "needs_run_approval"
    UNSAVED_PROFILE_PICK = "unsaved_profile_pick"
    NOT_LOADED = "not_loaded"
    NOT_CONFIRMED = "not_confirmed"
    FIXED_IP_INCOMPATIBLE = "fixed_ip_incompatible"
    BROWSER_NOT_STARTED = "browser_not_started"
    CHAT_BROWSER_USED = "chat_browser_used"
    EARLIER_TEST_BROWSER_USED = "earlier_test_browser_used"
    EARLIER_TEST_HAD_NO_PROFILE = "earlier_test_had_no_profile"
    BLANK_BROWSER_REQUESTED = "blank_browser_requested"


def saved_profile_not_loaded(browser_start: Mapping[str, object] | None) -> SavedProfileNotLoaded | None:
    reason = (browser_start or {}).get("saved_profile_not_loaded")
    return SavedProfileNotLoaded(reason) if isinstance(reason, str) else None


def started_on_empty_page(browser_start: Mapping[str, object] | None) -> bool:
    return (browser_start or {}).get("started_on_empty_page") is True


MISSED_FIXED_IP = (
    "This test's browser had another IP address than the saved login's fixed one. A normal run uses the fixed one."
)


def lacked_start(data: Mapping[str, Any]) -> bool:
    """Whether the step that failed could have needed something a saved run gives it and this test did not. An output
    or an open page that only a block after the failure needed does not count, unless no row says which block failed."""
    browser_start = data.get("browser_start") or {}
    rows = _block_dicts(data.get("blocks"))
    failed = newest_failed_block(rows)
    page_url = failed.get("final_url") if failed is not None else None
    # A block that ran after the failure can have opened the page the run ended on.
    if not page_url and (failed is None or failed is rows[-1]):
        page_url = data.get("current_url")
    if failed is not None:
        rows = rows[: next(index for index, row in enumerate(rows) if row is failed) + 1]
    ran = {row.get("label") for row in rows}

    def needed_by(labels: Iterable[str] | None) -> bool:
        """None is a result from before the steps were recorded, so any of them can have needed it."""
        return labels is None or any(failed is None or label in ran for label in labels)

    # A profile with nothing stored starts blank in a saved run too, and a test from a blank browser is asked to pass
    # without one.
    lacks_browser_settings = (
        saved_profile_not_loaded(browser_start)
        not in (None, SavedProfileNotLoaded.NOTHING_STORED, SavedProfileNotLoaded.BLANK_BROWSER_REQUESTED)
        or browser_start.get("workflow_proxy_not_used")
        or data.get("fixed_ip") == MISSED_FIXED_IP
    )
    if lacks_browser_settings and needed_by(browser_start.get("browser_used_by")):
        return True
    # The requested steps that did not run can leave something in the browser, on the desktop or in the run's files.
    if browser_start.get("earlier_steps_not_run") and needed_by(browser_start.get("state_used_by")):
        return True
    # A step that opened a page of its own did not need the one the step before it leaves.
    if (
        started_on_empty_page(browser_start)
        and not str(page_url or "").startswith("http")
        and needed_by(browser_start.get("page_expected_by"))
    ):
        return True
    return any(
        failed is None or needed_by(item["read_by"]) for item in data.get(UPSTREAM_OUTPUTS_NOT_SUPPLIED_KEY) or []
    )


class BuildTestPacketRun(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # Named apart from ``browser``, which already says whether the run used this chat's browser.
    browser_used: str | None = None
    workflow_run_id: str | None = None
    browser_session_id: str | None = None
    browser_family: str | None = None
    status: str | None = None
    browser: BuildTestPacketRunBrowser | None = None
    execution_source: dict[str, Any] | None = None
    browser_start: dict[str, Any] | None = None
    fixed_ip: str | None = None
    loop_inputs: LoopInputs | LoopInputsUnavailable | None = None
    credits_used: int | None = None
    upstream_outputs_not_supplied: list[UpstreamOutputNotSupplied] | None = None


class BuildTestPacketPageState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    current_origin: str | None = None
    current_url: str | None = None
    title: str | None = None
    evidence_source: str | None = None
    observed_after_workflow_run: bool = False
    rendered_value_excerpt: str | None = None
    form_summaries: list[str] = Field(default_factory=list)
    value_bindings: list[str] = Field(default_factory=list)
    result_summaries: list[str] = Field(default_factory=list)
    action_summaries: list[str] = Field(default_factory=list)
    challenge_summaries: list[str] = Field(default_factory=list)
    obstruction_summaries: list[str] = Field(default_factory=list)
    obstructions: list[PageObstruction] = Field(default_factory=list)


class BuildTestPacketPageCapture(BaseModel):
    """The factual result of trying to retain post-run page evidence.

    This is transport metadata only. It does not classify the run or choose a repair action.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: BuildTestPacketPageCaptureStatus
    omission: BuildTestPacketPageCaptureOmission | None = None

    @model_validator(mode="after")
    def validate_capture_state(self) -> BuildTestPacketPageCapture:
        if self.status == "unavailable" and self.omission != "page_capture_unavailable":
            raise ValueError("an unavailable page capture must carry page_capture_unavailable")
        if self.status == "captured" and self.omission == "page_capture_unavailable":
            raise ValueError("a captured page cannot carry a page-unavailable omission")
        return self


class BuildTestPacketLocatorObservation(BaseModel):
    """What one authored locator resolved to on the page the failure left behind.

    Capture order, no ranking: the count and the identities are reported, the repair is not chosen.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    authored_selector: str = Field(min_length=1)
    match_count: int | None = Field(default=None, ge=0, strict=True)
    match_index: Literal[0] | None = None
    observed_after_run: Literal[True] = True
    observed_candidates: list[str] | None = None
    unobserved_reason: BuildTestPacketLocatorUnobservedReason | None = None

    @model_validator(mode="after")
    def validate_observation_state(self) -> BuildTestPacketLocatorObservation:
        if self.unobserved_reason is not None:
            if self.match_count is not None or self.match_index is not None or self.observed_candidates is not None:
                raise ValueError("an unobserved locator cannot carry observed fields")
            return self
        if self.match_count is None:
            raise ValueError("a locator row must be observed or carry an unobserved reason")
        if self.match_count == 0:
            if self.match_index is not None or self.observed_candidates is not None:
                raise ValueError("a zero-match locator cannot carry an index or identities")
            return self
        if type(self.match_index) is not int or self.match_index != 0 or not self.observed_candidates:
            raise ValueError("a positive locator count requires match index zero and an identity")
        if any(not candidate for candidate in self.observed_candidates):
            raise ValueError("locator identities must be non-empty")
        return self


class BuildTestFailedOperation(BaseModel):
    """Exact runner-owned operation failure and the identities recorded with it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: BuildTestFailedOperationKind
    workflow_run_id: str | None = None
    workflow_run_block_id: str | None = None
    block_label: str | None = None
    failing_line: int | None = None
    block_association: str | None = Field(default=None, exclude=True, repr=False)

    @field_validator("block_label")
    @classmethod
    def redact_block_label(cls, value: str | None) -> str | None:
        return redacted_terminal_text(value)


_OBSERVATION_ADAPTERS: dict[str, TypeAdapter[NavigationObservation] | TypeAdapter[FillTimeoutObservation]] = {
    "navigation_observation": TypeAdapter(NavigationObservation),
    "fill_timeout_observation": TypeAdapter(FillTimeoutObservation),
}


def recorded_observations(source: object) -> dict[str, Any]:
    """The typed records a failed Code block left in ``source``; a missing or unreadable one is left out."""
    if not isinstance(source, Mapping):
        return {}
    observations: dict[str, Any] = {}
    for name, adapter in _OBSERVATION_ADAPTERS.items():
        value = source.get(name)
        try:
            record = asdict(adapter.validate_python(value))
        except ValidationError:
            continue
        # Secret scrubbing rewrites dict keys, and a defaulted field would then read as a null nobody recorded.
        if not isinstance(value, Mapping) or record.keys() <= value.keys():
            observations[name] = record
    return observations


class BuildTestPacketFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_run_block_id: str | None = None
    task_id: str | None = None
    step_id: str | None = None
    block_label: str | None = None
    block_type: str | None = None
    block_status: str | None = None
    reason: str | None = None
    final_url: str | None = None
    # The opened page a failure ran on when that is not the block's own page (final_url).
    receiver_url: str | None = None
    page_title: str | None = None
    covering_element: str | None = None
    navigation_observation: NavigationObservation | None = None
    fill_timeout_observation: FillTimeoutObservation | None = None
    error_codes: list[str] = Field(default_factory=list)
    failing_line: int | None = None
    failed_operation: BuildTestFailedOperation | None = None
    connect_failure: BuildTestConnectFailure | None = None
    action_trace: list[str] = Field(default_factory=list)
    page_state: BuildTestPacketPageState | None = None
    locator_observations: list[BuildTestPacketLocatorObservation] = Field(default_factory=list)

    @field_validator("navigation_observation", "fill_timeout_observation", mode="before")
    @classmethod
    def drop_unreadable_observation(cls, value: object, info: ValidationInfo) -> dict[str, Any] | None:
        # A rejected record would take the whole packet with it.
        return recorded_observations({info.field_name: value}).get(str(info.field_name))

    @field_serializer("navigation_observation", "fill_timeout_observation")
    def keep_unreported_values(
        self, value: NavigationObservation | FillTimeoutObservation | None
    ) -> dict[str, JsonValue] | None:
        # A null here means the browser did not report the value; exclude_none would drop it from a nested model.
        return asdict(value) if value is not None else None


class BuildTestPacketAiFallbackBlock(BaseModel):
    """A block whose code failed and that the AI fallback then handled; ``failure_text`` is the code's own error."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    block_label: str | None = None
    status: str
    task_id: str | None = None
    failing_line: int | None = None
    failure_text: str | None = None
    recovery_failure_text: str | None = None


class BuildTestPacketRegisteredOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str | None = None
    status: str | None = None
    output: JsonValue = None
    value_complete: bool = True


class _RegisteredOutputParameterValue(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    workflow_run_id: str | None = None
    output_parameter_id: str | None = None
    output_parameter_key: str | None = None
    block_label: str | None = None
    block_type: str | None = None
    value: JsonValue = None


class BuildTestPacketRequestedOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_run_id: str = Field(min_length=1)
    output_parameter_id: str = Field(min_length=1)
    output_parameter_key: str = Field(min_length=1)
    description: str | None = None
    block_label: str | None = None
    block_type: str | None = None


class BuildTestPacketDownload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str
    file_name: str | None = None
    # Rendered by the run's own code, so it is not evidence that a site delivered a file.
    generated: Literal[True] | None = None
    text: str | None = None
    page_count: int | None = None
    char_count: int | None = None
    truncated: bool | None = None
    text_layer_problem: str | None = None
    row_count: int | None = None
    # Columns that hold no value in any row.
    empty_columns: list[str] | None = None
    error: RegisteredDownloadTextError | None = None


DOWNLOAD_TEXT_PAST_FILE_LIMIT = "downloads[].text omitted for registered downloads past the per-run file limit."
DOWNLOAD_TEXT_OVER_SIZE_LIMIT = "downloads[].text omitted for a registered download over the per-file size limit."
DOWNLOAD_TEXT_PAST_CHAR_LIMIT = "downloads[].text omitted past the per-run download text limit."
DOWNLOAD_TEXT_AFTER_PARSE_TIMEOUT = (
    "downloads[].text omitted for registered downloads read after one exceeded its parse time limit."
)
DOWNLOAD_TEXT_AFTER_TIME_LIMIT = (
    "downloads[].text omitted for registered downloads not read before this turn's time limit."
)
DOWNLOAD_TEXT_WITHHELD = "downloads[].text withheld: this run's secret values are not registered for redaction yet."
DOWNLOAD_TEXT_OVER_PACKET_LIMIT = "downloads[].text shortened to keep the packet under its character limit."
DOWNLOAD_TEXT_OMISSION_NOTICES = frozenset(
    {
        DOWNLOAD_TEXT_PAST_FILE_LIMIT,
        DOWNLOAD_TEXT_OVER_SIZE_LIMIT,
        DOWNLOAD_TEXT_PAST_CHAR_LIMIT,
        DOWNLOAD_TEXT_AFTER_PARSE_TIMEOUT,
        DOWNLOAD_TEXT_AFTER_TIME_LIMIT,
        DOWNLOAD_TEXT_WITHHELD,
        DOWNLOAD_TEXT_OVER_PACKET_LIMIT,
    }
)


class BuildTestPacketScreenshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    present: bool
    provenance: str | None = None


class BuildTestPacketUnfinishedItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: BuildTestPacketUnfinishedKind
    label: str | None = None
    output_path: str | None = None
    reason_code: str | None = None


SOLVER_ATTEMPT_KEY = "solver_attempt"
ACTION_TRACE_PER_TASK_LIMIT = 15

SolverResult = Literal["failed", "not_solved", "attempted", "not_attempted", "unresolved"]
SOLVER_RESULTS: frozenset[str] = frozenset(get_args(SolverResult))


class SolverReceipt(BaseModel):
    """The shared solver's own typed receipt for one ``solve_captcha`` call; ``vendor`` is never page text, and
    ``landed_on`` is an address that the solver has cleaned."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    status: ChallengeStatus
    vendor: str | None = None
    arm: ChallengeArm | None = None
    page_state: ChallengePageState = "not_rechecked"
    attempts: str | None = None
    unread: str | None = None
    landed_on: str | None = None
    http_status: str | None = None
    landed_after_click: str | None = None
    landed_same_page: str | None = None
    landed_unread: str | None = None
    turnstiles: str | None = None
    other_captchas: str | None = None


def solver_receipt(value: object) -> SolverReceipt | None:
    try:
        return SolverReceipt.model_validate(value)
    except ValidationError:
        return None


_UNFINISHED_BLOCK_STATUSES = frozenset(
    {BlockStatus.failed.value, BlockStatus.terminated.value, BlockStatus.timed_out.value, BlockStatus.canceled.value}
)


def governing_solver_receipt(block_rows: Sequence[Mapping[str, object]]) -> SolverReceipt | None:
    """The newest ``solve_captcha`` receipt in the last block that did not finish, so a completed finally block
    after it never hides it; blocks are chronological and each trace is newest-first."""
    stopped = next(
        (row for row in reversed(block_rows) if str(row.get("status") or "").lower() in _UNFINISHED_BLOCK_STATUSES),
        None,
    )
    trace = stopped.get("action_trace") if stopped is not None else None
    if not isinstance(trace, list):
        return None
    solver_row = next(
        (entry for entry in trace if isinstance(entry, Mapping) and entry.get("action") == ActionType.SOLVE_CAPTCHA),
        None,
    )
    return solver_receipt(solver_row.get("challenge")) if solver_row is not None else None


class SolverFacts(TypedDict):
    attempted: bool
    result: SolverResult
    failure: str | None


class SolverAttempt(SolverFacts, total=False):
    code_block: SolverFacts
    receipt: dict[str, str | None]


class ChallengeEffects(BaseModel):
    """What the product observed and did about an anti-bot wall on this run; facts, not a verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str | None = None
    # ``page_frames`` means only a vendor frame the page mounted or declared built this record; it is
    # the default because the dump excludes the field, so a revalidated record cannot mint a wall.
    basis: Literal["run_wall", "page_frames", "solver_call"] = Field(default="page_frames", exclude=True, repr=False)
    solver_available: bool | None = None
    solver_attempted: bool | None = None
    solver_result: SolverResult | None = None
    solver_failure: str | None = None
    solver_receipt: SolverReceipt | None = None
    frame_hosts: list[str] | None = Field(default=None, max_length=MAX_CHALLENGE_FRAME_HOSTS)


def challenge_notices(challenge: ChallengeEffects | None, levers: list[Lever]) -> list[str]:
    """Prose facts for the typed record, so a reader that skips the keys still meets them; no ranking."""
    notices: list[str] = []
    if challenge is not None and challenge.basis == "page_frames":
        hosts = ", ".join(challenge.frame_hosts or [])
        notices.append(
            "challenge frames: the final page mounted or declared a frame served by a challenge vendor; that is "
            f"what the page holds, not a finding that this run was blocked. Frame hosts: {hosts}."
        )
    elif challenge is not None and challenge.basis == "solver_call":
        if challenge.solver_result == "failed":
            outcome = "raised (see `solver_failure`)"
        elif challenge.solver_result == "not_solved":
            outcome = "returned `false`, the solver's own report that it has no confirmed solve"
        else:
            outcome = "returned without error, which for either form only means it ran"
        frames = ""
        if challenge.frame_hosts:
            frames = f" Vendor frames on the final page: {', '.join(challenge.frame_hosts)}."
        notices.append(
            f"solver call: the last `solve_captcha` call in this run's code {outcome}; a call is an attempt, not "
            f"page advancement, so the final page and block status say whether the form moved on.{frames}"
        )
    elif challenge is not None:
        kind = challenge.kind or "unclassified"
        if challenge.solver_available is True:
            availability = "the managed captcha solver is available for this run"
        elif challenge.solver_available is False:
            availability = (
                "the managed captcha solver is not available for this page or run (an organization setting or a "
                "per-site exclusion)"
            )
        else:
            availability = "the managed captcha solver's availability was not resolved"
        if challenge.solver_result == "attempted":
            outcome = (
                "this run called `solve_captcha` and the call returned without an error, which does not by "
                "itself mean the challenge cleared: the no-solver fallback also returns success"
            )
        elif challenge.solver_result == "not_solved":
            outcome = (
                "this run called `solve_captcha` and the call returned `false`, the solver's own report that "
                "it has no confirmed solve; separately, a challenge was recorded for this run, and the call may have "
                "run before that challenge appeared"
            )
        elif challenge.solver_result == "failed":
            outcome = "this run called `solve_captcha` and the solver did not clear it"
            if challenge.solver_failure:
                outcome += f" ({challenge.solver_failure})"
        elif challenge.solver_result == "not_attempted":
            outcome = (
                "no `solve_captcha` call appears in this run's recorded actions; a code block reaches the "
                "solver only when its code calls that builtin"
            )
        else:
            outcome = "whether this run called `solve_captcha` is unresolved, so do not state either way"
        notices.append(f"challenge: {kind}; {availability}; {outcome}.")
    receipt = challenge.solver_receipt if challenge is not None else None
    if receipt is not None:
        notice = (
            f"solver receipt: the newest `solve_captcha` call reported status `{receipt.status.value}`, vendor "
            f"`{receipt.vendor or 'not identified'}`, arm `{receipt.arm or 'none'}`, and page state "
            f"`{receipt.page_state}` after its last arm."
        )
        # Unread first: a shortened older tool result keeps a notice's first 400 characters.
        if receipt.unread:
            notice += f" Looks that did not finish: `{receipt.unread}`."
        if receipt.landed_on:
            clicked = receipt.landed_after_click == "true"
            when = "after the solver clicked a checkbox" if clicked else "before any click on it"
            if receipt.landed_same_page == "true":
                seen = f"The challenge's script left the page, which stayed the same, {when}"
            elif receipt.landed_same_page == "false":
                seen = f"The challenge was gone {when}"
            else:
                seen = f"The solver clicked {'a checkbox' if clicked else 'nothing'}"
            if receipt.landed_unread == "true":
                page_then = f"moved on to the address `{receipt.landed_on}`, which the solver could not check"
            else:
                page_then = (
                    f"had HTTP status `{receipt.http_status or 'unknown'}` and the address `{receipt.landed_on}`"
                )
            notice += f" {seen}; the page then {page_then}."
        if receipt.turnstiles:
            notice += f" Cloudflare Turnstile widgets at the solver's last look: `{receipt.turnstiles}`."
        if receipt.other_captchas:
            notice += f" Other captchas on that page: `{receipt.other_captchas}`."
        if receipt.attempts:
            notice += f" Arms it started, as `arm:result` (a bare arm was cut off): `{receipt.attempts}`."
        notices.append(notice)
    if levers:
        names = ", ".join(lever.mechanism for lever in levers)
        notices.append(
            f"levers are the product capabilities that exist for this wall ({names}); each `knowledge_topic` is a "
            "`get_workflow_knowledge` topic id and `availability` is the current state, not a recommendation."
        )
    return notices


LeverMechanism = Literal[
    "captcha_solver",
    "proxy_location",
    "browser_profile",
    "credential_totp_or_inbox",
    "credential_update",
    "human_interaction",
]
LeverTopic = Literal["captcha_solver", "proxy_location", "login_block", "human_interaction_block"]


class Lever(BaseModel):
    """A product capability that exists for this wall, with its availability state; never a recommendation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mechanism: LeverMechanism
    knowledge_topic: LeverTopic
    availability: str | None = None
    credential_id: str | None = None


_ValueT = TypeVar("_ValueT")

BLOCK_FACT_MAX_LABELS = 12
BLOCK_FACT_MAX_OBSERVATIONS = 6
BLOCK_FACT_MAX_CHARS = 300


_RECORDED_FAILURE_OBSERVATION = re.compile(rf"\S+ {ActionStatus.failed.value} code_line=\d+[^:]*: ")


def recorded_failure_observation(observation: str) -> bool:
    """Whether a rendered action observation carries a code-block operation's recorded error, which native task
    rows never do."""
    return _RECORDED_FAILURE_OBSERVATION.match(observation) is not None


# An over-long URL is refused rather than cut everywhere it is bounded: a cut URL still parses, so
# it would be reported as a page the run reached while being unresumable.
BLOCK_FACT_URL_MAX_CHARS = 2000
# A notice describing the map must not outgrow the map: nothing downstream bounds omission_notices.
BLOCK_FACT_SCREEN_NOTICE_MAX_CHARS = 1000

SCREENSHOTS_NOT_KEPT = "Skyvern keeps no screenshots of this organization's runs."
SCREENSHOT_OMITTED_NOT_KEPT = f"screenshot omitted: {SCREENSHOTS_NOT_KEPT}"
FAILURE_OMITTED_NONE_RECORDED = "failure omitted: no failed run or failed block was recorded."
FAILURE_OMITTED_AGENT_STEP_CHILD = (
    "failure omitted: no run failure was recorded; the failed block rows are children of a completed agent_step block."
)
OBSERVED_BLOCK_END_URLS_WITHHELD = (
    "observed_block_end_urls withheld: this run touched a sensitive origin, so the pages its blocks "
    "ended on are not reported."
)
OBSERVED_BLOCK_END_URLS_UNREPORTABLE = (
    "observed_block_end_urls omitted: no recorded per-block end URL reduced to a reportable origin."
)
OBSERVED_BLOCK_END_URLS_EMPTY = "observed_block_end_urls empty: no per-block end URL was recorded for this run."
ACTION_OBSERVATIONS_EMPTY = "action_observations empty: no same-run typed action observation was recorded."

# block.py masks a secret in the at-failure URL before persisting it, so a login/MFA failure can
# leave a final_url that parses but is not the page: it cannot be resumed and must not be reported.
URL_SECRET_MASK = "*****"


def append_omission_notice(notices: list[str], notice: str) -> None:
    if notice not in notices:
        notices.append(notice)


def _usable_labelled_entries(
    value: object,
    *,
    field_name: str,
    notices: list[str] | None,
) -> list[tuple[str, object]]:
    """Entries of a label map whose label is present and inside the bound.
    An over-long label is dropped rather than clipped, because a clipped label can collide with a
    different block's and silently replace its facts."""
    if not isinstance(value, dict):
        return []
    usable = [
        (label, item)
        for label, item in value.items()
        if isinstance(label, str) and 0 < len(label) <= BLOCK_FACT_MAX_CHARS
    ]
    unusable = len(value) - len(usable)
    if unusable and notices is not None:
        append_omission_notice(
            notices, f"{field_name} omitted {unusable} block(s): the recorded label was missing or over-long."
        )
    return usable


def _newest_capped_entries(
    entries: list[tuple[str, _ValueT]],
    *,
    field_name: str,
    notices: list[str] | None,
) -> list[tuple[str, _ValueT]]:
    dropped = max(len(entries) - BLOCK_FACT_MAX_LABELS, 0)
    if dropped and notices is not None:
        append_omission_notice(notices, f"{field_name} shortened: the {dropped} oldest block(s) omitted.")
    return entries[-BLOCK_FACT_MAX_LABELS:]


def coerce_block_end_urls(value: object, notices: list[str] | None = None) -> dict[str, str]:
    """The newest labelled end URLs a raw run result carries."""
    entries = _usable_labelled_entries(value, field_name="observed_block_end_urls", notices=notices)
    kept = [(label, url) for label, url in entries if isinstance(url, str) and 0 < len(url) <= BLOCK_FACT_URL_MAX_CHARS]
    refused = len(entries) - len(kept)
    if refused and notices is not None:
        append_omission_notice(
            notices,
            f"observed_block_end_urls omitted {refused} block(s): the recorded URL was missing or exceeded "
            f"{BLOCK_FACT_URL_MAX_CHARS} characters.",
        )
    return dict(_newest_capped_entries(kept, field_name="observed_block_end_urls", notices=notices))


def coerce_block_action_observations(value: object, notices: list[str] | None = None) -> dict[str, list[str]]:
    """The newest labelled action observations a raw run result carries, newest-retained per label
    so a block's terminal action outlives its filler ones."""
    entries = _usable_labelled_entries(value, field_name="per_block_action_observations", notices=notices)
    usable: list[tuple[str, list[str]]] = []
    unusable = 0
    for label, observations in entries:
        if not isinstance(observations, list):
            unusable += 1
            continue
        retained_items = [item for item in observations if isinstance(item, str) and item]
        if not retained_items:
            unusable += 1
            continue
        usable.append((label, retained_items))
    if unusable and notices is not None:
        append_omission_notice(
            notices,
            f"per_block_action_observations omitted {unusable} block(s): no recorded observation was reportable.",
        )
    coerced: dict[str, list[str]] = {}
    dropped = 0
    clipped = 0
    for label, observations in _newest_capped_entries(
        usable, field_name="per_block_action_observations", notices=notices
    ):
        dropped += max(len(observations) - BLOCK_FACT_MAX_OBSERVATIONS, 0)
        retained: list[str] = []
        for item in observations[-BLOCK_FACT_MAX_OBSERVATIONS:]:
            if len(item) > BLOCK_FACT_MAX_CHARS:
                clipped += 1
                item = item[: BLOCK_FACT_MAX_CHARS - 3] + "..."
            retained.append(item)
        coerced[label] = retained
    if notices is not None and dropped:
        append_omission_notice(
            notices, f"per_block_action_observations shortened: the {dropped} oldest observation(s) omitted."
        )
    if notices is not None and clipped:
        append_omission_notice(notices, f"per_block_action_observations shortened: {clipped} text value(s) clipped.")
    return coerced


class BuildTestEvidencePacket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    contract_version: Literal["build_test_evidence_packet_v1"] = "build_test_evidence_packet_v1"
    workflow_permanent_id: str | None = None
    canonical_workflow_yaml: str | None = None
    canonical_workflow_source: BuildTestPacketWorkflowSource
    canonical_workflow_yaml_complete: bool = True
    attempted_block_labels: list[str] = Field(default_factory=list)
    executed_block_labels: list[str] = Field(default_factory=list)
    run: BuildTestPacketRun
    action_observations: list[str] = Field(default_factory=list)
    observed_block_end_urls: dict[str, str] = Field(default_factory=dict)
    per_block_action_observations: dict[str, list[str]] = Field(default_factory=dict)
    failure: BuildTestPacketFailure | None = None
    page_state: BuildTestPacketPageState | None = None
    page_capture: BuildTestPacketPageCapture | None = None
    requested_outputs: list[BuildTestPacketRequestedOutput] = Field(default_factory=list)
    registered_outputs: list[BuildTestPacketRegisteredOutput] = Field(default_factory=list)
    downloads: list[BuildTestPacketDownload] = Field(default_factory=list)
    screenshot: BuildTestPacketScreenshot
    unfinished_items: list[BuildTestPacketUnfinishedItem] = Field(default_factory=list)
    omission_notices: list[str] = Field(default_factory=list)
    challenge: ChallengeEffects | None = None
    levers: list[Lever] = Field(default_factory=list)
    challenge_notices: list[str] = Field(default_factory=list)
    ai_fallback_blocks: list[BuildTestPacketAiFallbackBlock] | None = None


class CodeSafetyRejectionFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    block_label: str
    reason_code: str
    surface: str
    submission_ref: str

    @field_validator("block_label", "reason_code", "surface")
    @classmethod
    def scrub_fact_value(cls, value: str) -> str:
        return redact_raw_secrets_for_prompt(scrub_all_registered_from_text(value))

    @field_validator("submission_ref")
    @classmethod
    def scrub_submission_ref(cls, value: str) -> str:
        return redact_raw_secrets_for_prompt(scrub_all_registered_from_text(value))


class RecordedBlockOutcomeFact(BaseModel):
    """One executed run-block row's own recorded output, projected verbatim. ``status`` is the
    runner's machine word for the row and carries no claim that the step achieved what it was
    authored for; ``output_fields`` keeps a recorded empty value as an empty string so an empty
    observation stays distinguishable from one that was never recorded.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    status: str
    output_recorded: bool
    output_fields: dict[str, str] = Field(default_factory=dict)
    fields_omitted: int = 0
    output_text: str = ""


class RecordedBuildTestOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase: BuildTestOutcomePhase
    attempted_tool: str = ""
    attempted_target: str = ""
    attempted_block_label: str = ""
    verdict: BuildTestOutcomeVerdict
    reason_code: BuildTestOutcomeReasonCode
    observed_evidence_summary: str = ""
    workflow_run_id: str | None = None
    block_labels: list[str] = Field(default_factory=list)
    requested_block_labels: list[str] = Field(default_factory=list)
    executed_block_labels: list[str] = Field(default_factory=list)
    # ``failed_operation`` is only populated for browser-operation failures, so it cannot stand in
    # for "this run had no failed block": a plain Python exception leaves it None.
    failed_block_labels: list[str] = Field(default_factory=list)
    block_shape_hashes: dict[str, str] = Field(default_factory=dict)
    structural_failure_identity: str = ""
    verified_progress_marker: str = ""
    page_evidence_refs: list[str] = Field(default_factory=list)
    page_capture: BuildTestPacketPageCapture | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    missing_requested_output_facts: list[dict[str, object]] = Field(default_factory=list)
    runtime_output_repair_facts: list[dict[str, object]] = Field(default_factory=list)
    recorded_block_outcome_facts: list[RecordedBlockOutcomeFact] = Field(default_factory=list)
    recorded_block_outcome_rows_omitted: int = 0
    code_safety_rejection_facts: list[CodeSafetyRejectionFact] = Field(default_factory=list)
    page_path_failure: PostRunPagePathFailure | None = None
    failed_operation: BuildTestFailedOperation | None = None
    connect_failure: BuildTestConnectFailure | None = None
    failed_operation_call_signature: str | None = Field(default=None, exclude=True, repr=False)
    failed_operation_code_signature: str | None = Field(default=None, exclude=True, repr=False)
    executed_block_associations: tuple[str, ...] = Field(default=(), exclude=True, repr=False)
    completed_block_associations: tuple[str, ...] = Field(default=(), exclude=True, repr=False)
    authored_structure_signature: str | None = None
    display_text: str = ""
    observed_page_value_excerpt: str = ""
    key_provenance: dict[str, str] = Field(default_factory=dict)
    ai_fallback_blocks: list[BuildTestPacketAiFallbackBlock] | None = None
    upstream_outputs_not_supplied: list[UpstreamOutputNotSupplied] = Field(default_factory=list)
    saved_profile_not_loaded: SavedProfileNotLoaded | None = None
    started_on_empty_page: bool = False
    workflow_proxy_not_used: SavedProfileNotLoaded | None = None
    earlier_steps_not_run: str | None = None
    missed_fixed_ip: bool = False
    # The test did not start with what a saved run gives the step, so its failure does not show the step is wrong.
    failed_after_lacking_start: bool = False

    @property
    def structural_key_payload(self) -> dict[str, object] | None:
        if not (
            self.structural_failure_identity
            or self.verified_progress_marker
            or self.page_evidence_refs
            or self.runtime_output_repair_facts
        ):
            return None
        return {
            "version": _STRUCTURAL_KEY_VERSION,
            "phase": self.phase,
            "attempted_tool": self.attempted_tool,
            "attempted_target": self.attempted_target,
            "reason_code": self.reason_code,
            "verdict": self.verdict,
            "structural_failure_identity": self.structural_failure_identity,
            "verified_progress_marker": self.verified_progress_marker,
            "page_evidence_refs": sorted(self.page_evidence_refs),
            "evidence_refs": sorted(self.evidence_refs),
            "missing_requested_output_facts": self.missing_requested_output_facts,
            "runtime_output_repair_facts": self.runtime_output_repair_facts,
        }

    @property
    def structural_key(self) -> str | None:
        payload = self.structural_key_payload
        if payload is None:
            return None
        return _stable_hash(payload)

    @property
    def is_authoritative(self) -> bool:
        return self.structural_key is not None


_AMBIGUOUS_NON_DEMONSTRATION_RUN_REASON_CODES: frozenset[BuildTestOutcomeReasonCode] = frozenset(
    {"outcome_not_demonstrated", "no_meaningful_output"}
)


def _recorded_outcome_degrade_eligible(
    recorded_run_outcome: RecordedRunOutcome,
    failed_block: Mapping[str, object] | None,
) -> bool:
    if failed_block is not None:
        return False
    reason_code = recorded_run_outcome.reason_code
    return reason_code is None or reason_code in _AMBIGUOUS_NON_DEMONSTRATION_RUN_REASON_CODES


class _RecordedBuildTestOutcomeContext(Protocol):
    workflow_yaml: str | None
    persisted_workflow_yaml: str | None
    staged_workflow_yaml: str | None
    latest_recorded_build_test_outcome: RecordedBuildTestOutcome | None
    runner_code_block_associations_by_label: dict[str, str]
    recorded_build_test_outcome_history: list[dict[str, object]]
    recorded_persisted_block_run_workflow_run_id: str | None


def _history_entry(ctx: _RecordedBuildTestOutcomeContext, outcome: RecordedBuildTestOutcome) -> dict[str, object]:
    return {
        "phase": outcome.phase,
        "reason_code": outcome.reason_code,
        "verdict": outcome.verdict,
        "structural_key": outcome.structural_key,
        "is_authoritative": outcome.is_authoritative,
        "workflow_run_id": outcome.workflow_run_id,
        "authored_structure_signature": outcome.authored_structure_signature,
        "block_labels": list(outcome.block_labels),
        "attempted_block_label": outcome.attempted_block_label,
        "attempted_block_signature": _attempted_block_signature(ctx, outcome),
        "attempted_block_code_hash": _attempted_block_code_hash(ctx, outcome),
        "code_safety_rejection_facts": [fact.model_dump(mode="json") for fact in outcome.code_safety_rejection_facts],
        "failed_operation": (
            outcome.failed_operation.model_dump(mode="json") if outcome.failed_operation is not None else None
        ),
        "connect_failure": (
            outcome.connect_failure.model_dump(mode="json") if outcome.connect_failure is not None else None
        ),
        "failed_operation_call_signature": outcome.failed_operation_call_signature,
        "executed_block_evidence": _executed_block_evidence(ctx, outcome),
    }


def _releasing_associations(
    ctx: _RecordedBuildTestOutcomeContext, failed_operation: BuildTestFailedOperation
) -> set[str]:
    """Identities whose completion resolves this failure.

    A full replacement mints a fresh identity for the same label, so the recorded association can
    never run again; without the label's current identity that repair shape has no way to clear.
    """
    releasing: set[str] = set()
    if failed_operation.block_association:
        releasing.add(failed_operation.block_association)
    if failed_operation.block_label:
        current = ctx.runner_code_block_associations_by_label.get(failed_operation.block_label)
        if current:
            releasing.add(current)
    return releasing


def record_build_test_outcome(ctx: _RecordedBuildTestOutcomeContext, outcome: RecordedBuildTestOutcome | None) -> None:
    if outcome is None:
        latest = getattr(ctx, "latest_recorded_build_test_outcome", None)
        if latest is None or (latest.failed_operation is None and latest.connect_failure is None):
            ctx.latest_recorded_build_test_outcome = None
        return
    prior = getattr(ctx, "latest_recorded_build_test_outcome", None)
    if not isinstance(prior, RecordedBuildTestOutcome):
        prior = None
    # Keyed on the failure itself, not on ``failed_operation``: that projection exists only for
    # browser-operation failures, so a block that died on an ordinary Python exception would
    # otherwise keep none of its diagnosis.
    # An acquisition failure that never reached a run names none, so it cannot contradict the prior
    # failure and merges into it; the merged record keeps that run's identity, since the rebase below
    # starts from it. Only a record naming a *different* run is a separate outcome.
    prior_same_run_block_failure = (
        prior is not None
        and prior.reason_code == "runtime_block_failure"
        and bool(prior.workflow_run_id)
        and outcome.workflow_run_id in (None, "", prior.workflow_run_id)
    )
    merged_into_prior_failure = False
    if outcome.connect_failure is not None and prior is not None and prior_same_run_block_failure:
        # An acquisition failure concluded nothing about the blocks, so the run's own failure record
        # stands and the acquisition fact rides along with it. Rebased on that record rather than
        # copied field by field: the repair prompt reads a dozen diagnostic fields -- evidence refs,
        # page capture, observed summary -- and a copy list would silently drop each one it grows.
        # The acquisition fact stays typed in ``connect_failure``; the repair prompt renders it from
        # there. Folding it into the summary would put two failures through one 160-character clip.
        # The page-path continuation is dropped: it binds the model to act on the page the prior run
        # left behind, and the browser holding that page is the one this record says was not acquired.
        outcome = prior.model_copy(update={"connect_failure": outcome.connect_failure, "page_path_failure": None})
        merged_into_prior_failure = True
    elif outcome.failed_operation is not None:
        source_yaml = _executed_workflow_yaml(ctx)
        association = outcome.failed_operation.block_association
        failed_code = _code_for_runner_association(ctx, source_yaml, association)
        outcome = outcome.model_copy(
            update={
                "failed_operation_call_signature": _failed_operation_call_signature(
                    failed_code, outcome.failed_operation.failing_line
                ),
                "failed_operation_code_signature": _stable_hash(failed_code) if failed_code else None,
            }
        )
    elif prior is not None and prior.failed_operation is not None:
        releasing = _releasing_associations(ctx, prior.failed_operation)
        failed_block_completed_later = (
            outcome.phase == "persisted_block_run"
            and outcome.workflow_run_id not in (None, prior.failed_operation.workflow_run_id)
            and bool(releasing & set(outcome.completed_block_associations))
        )
        if not failed_block_completed_later:
            outcome = outcome.model_copy(
                update={
                    "failed_operation": prior.failed_operation,
                    "failed_operation_call_signature": prior.failed_operation_call_signature,
                    "failed_operation_code_signature": prior.failed_operation_code_signature,
                }
            )
    ctx.latest_recorded_build_test_outcome = outcome
    raw_history = getattr(ctx, "recorded_build_test_outcome_history", None)
    history: list[dict[str, object]] = raw_history if isinstance(raw_history, list) else []
    # A merged record adds no block outcome -- the prior entry already holds this failure, snapshotted
    # against the code the run executed. Appending would re-snapshot it against the current draft,
    # so a later comparison would read the failure against code it never ran.
    if not merged_into_prior_failure:
        history.append(_history_entry(ctx, outcome))
    del history[:-_HISTORY_LIMIT]
    ctx.recorded_build_test_outcome_history = history
    if outcome.phase == "persisted_block_run" and outcome.is_authoritative and outcome.workflow_run_id:
        ctx.recorded_persisted_block_run_workflow_run_id = outcome.workflow_run_id
    LOG.info(
        "ember recorded build-test outcome stored",
        phase=outcome.phase,
        reason_code=outcome.reason_code,
        verdict=outcome.verdict,
        structural_key=outcome.structural_key,
        is_authoritative=outcome.is_authoritative,
        workflow_run_id=outcome.workflow_run_id,
        authored_structure_signature=outcome.authored_structure_signature,
        attempted_block_label=outcome.attempted_block_label,
        attempted_block_signature=_attempted_block_signature(ctx, outcome),
    )


def _attempted_block_signature(ctx: _RecordedBuildTestOutcomeContext, outcome: RecordedBuildTestOutcome) -> str:
    """YAML-derived so it stays comparable later; ``block_shape_hashes`` is built from block models
    and never hashes equal to a YAML-derived signature."""
    if outcome.reason_code != "runtime_block_failure" or not outcome.attempted_block_label:
        return ""
    return authored_block_signatures_from_workflow(_executed_workflow_yaml(ctx)).get(outcome.attempted_block_label, "")


def _attempted_block_code_hash(ctx: _RecordedBuildTestOutcomeContext, outcome: RecordedBuildTestOutcome) -> str:
    """Code text alone, so a parameter-only or output-metadata edit cannot read as a code change."""
    if outcome.reason_code != "runtime_block_failure" or not outcome.attempted_block_label:
        return ""
    return authored_block_code_hashes_from_workflow(_executed_workflow_yaml(ctx)).get(outcome.attempted_block_label, "")


def _executed_workflow_yaml(ctx: _RecordedBuildTestOutcomeContext) -> str | None:
    return ctx.staged_workflow_yaml or ctx.workflow_yaml


class ExecutedBlockEvidence(BaseModel):
    """Source binding for a block a run actually executed, captured when that run was recorded."""

    model_config = ConfigDict(extra="ignore")

    yaml_digest: str = "absent"


def _failed_block_labels(blocks: Sequence[Mapping[str, object]]) -> list[str]:
    return [
        label
        for block in blocks
        if _safe_str(block.get("status")).lower() in _FAILED_BLOCK_STATUSES and (label := _safe_str(block.get("label")))
    ]


def _executed_block_evidence(
    ctx: _RecordedBuildTestOutcomeContext, outcome: RecordedBuildTestOutcome
) -> dict[str, dict[str, object]]:
    """Bind the executed snapshot at record time; re-deriving it later would read a draft the run
    never ran. Digests and labels only -- ``_HISTORY_LIMIT`` bounds entry count, not entry size."""
    if not outcome.executed_block_labels:
        return {}
    executed_yaml = _executed_workflow_yaml(ctx)
    if not executed_yaml:
        return {}
    evidence = ExecutedBlockEvidence(yaml_digest=_yaml_digest(executed_yaml)).model_dump(mode="json")
    return {label: dict(evidence) for label in outcome.executed_block_labels}


def _code_for_runner_association(
    ctx: _RecordedBuildTestOutcomeContext,
    workflow_yaml: str | None,
    association: str | None,
) -> str | None:
    if association is None:
        return None
    associations = getattr(ctx, "runner_code_block_associations_by_label", {})
    if not isinstance(associations, dict):
        return None
    for label, candidate_association in associations.items():
        if candidate_association == association:
            return _code_blocks_by_label(workflow_yaml).get(label)
    return None


def _code_blocks_by_label(workflow_yaml: str | None) -> dict[str, str]:
    """Code text keyed by raw label for legacy user-facing failure disclosure only."""
    code_by_label: dict[str, str] = {}
    if not isinstance(workflow_yaml, str) or not workflow_yaml.strip():
        return code_by_label
    parsed = _parse_workflow_yaml(workflow_yaml)
    if not isinstance(parsed, Mapping):
        return code_by_label

    def walk(value: object) -> None:
        for block in _mapping_list(value):
            label = _safe_str(block.get("label"))
            code = block.get("code")
            if _safe_str(block.get("block_type")).lower() == "code" and label and isinstance(code, str):
                code_by_label[label] = code
            walk(block.get("blocks"))
            walk(block.get("loop_blocks"))
            for branch in _mapping_list(block.get("branch_conditions")):
                walk(branch.get("blocks"))

    walk(_dict(parsed.get("workflow_definition")).get("blocks"))
    return code_by_label


def _failed_operation_call_signature(code: str | None, failing_line: int | None) -> str | None:
    """Identity of the outermost browser operation covering the runner-stamped failing line."""
    if not code or type(failing_line) is not int or failing_line < 1:
        return None
    wrapper = _parse_block_code(code)
    if wrapper is None:
        return None
    wrapper_line = failing_line + 1
    candidates = [
        node
        for node in ast.walk(wrapper)
        if isinstance(node, ast.Call)
        and node.lineno <= wrapper_line <= (node.end_lineno if node.end_lineno is not None else node.lineno)
    ]
    if not candidates:
        return None
    outermost = min(
        candidates,
        key=lambda node: (
            node.lineno,
            node.col_offset,
            -(node.end_lineno or node.lineno),
            -(node.end_col_offset or node.col_offset),
        ),
    )
    return _stable_hash(ast.dump(outermost, include_attributes=False))


def _parse_block_code(code: str) -> ast.AsyncFunctionDef | None:
    """Block code is an async body, so it only parses inside a wrapper; None means unparseable."""
    try:
        wrapper = ast.parse("async def _block():\n" + textwrap.indent(code, "    ")).body[0]
    except Exception:
        # Deeply nested generated code raises MemoryError from the parser rather than SyntaxError,
        # and no caller may propagate a parse failure out of turn assembly.
        return None
    return wrapper if isinstance(wrapper, ast.AsyncFunctionDef) else None


def _yaml_digest(text: str | None) -> str:
    """Identity of a workflow's bytes, so sources can be compared without logging their content."""
    return hashlib.sha256((text or "").encode()).hexdigest()[:16] if text else "absent"


class PriorAttemptChangeIdentity(BaseModel):
    """Whether the code a failing run executed differs from the code the prior failing attempt ran.
    ``changed`` is ``None`` when ``basis`` is ``unavailable``, which is not the same as "unchanged"."""

    model_config = ConfigDict(frozen=True)

    prior_workflow_run_id: str
    block_label: str
    changed: bool | None
    basis: Literal["code_hash", "unavailable"]


def prior_attempt_change_identity(
    ctx: _RecordedBuildTestOutcomeContext,
    *,
    attempted_block_label: str,
    current_workflow_run_id: str,
) -> PriorAttemptChangeIdentity | None:
    """Compare two retained attempts of one block, never a retained attempt against the current draft.
    The draft moves between the run and the hand-back, so it would answer a different question."""
    if not attempted_block_label or not current_workflow_run_id:
        return None
    history = ctx.recorded_build_test_outcome_history
    current_index = _latest_runtime_failure_index(
        history, attempted_block_label, matching_run_id=current_workflow_run_id
    )
    if current_index is None:
        return None
    prior_index = _latest_runtime_failure_index(
        history[:current_index], attempted_block_label, excluded_run_id=current_workflow_run_id
    )
    if prior_index is None:
        return None
    current_hash = _safe_str(history[current_index].get("attempted_block_code_hash"))
    prior_entry = history[prior_index]
    prior_hash = _safe_str(prior_entry.get("attempted_block_code_hash"))
    comparable = bool(current_hash and prior_hash)
    return PriorAttemptChangeIdentity(
        prior_workflow_run_id=_safe_str(prior_entry.get("workflow_run_id")),
        block_label=attempted_block_label,
        changed=(current_hash != prior_hash) if comparable else None,
        basis="code_hash" if comparable else "unavailable",
    )


def _latest_runtime_failure_index(
    history: Sequence[Mapping[str, object]],
    block_label: str,
    *,
    matching_run_id: str | None = None,
    excluded_run_id: str | None = None,
) -> int | None:
    for index in range(len(history) - 1, -1, -1):
        entry = history[index]
        if entry.get("reason_code") != "runtime_block_failure":
            continue
        if _safe_str(entry.get("attempted_block_label")) != block_label:
            continue
        run_id = _safe_str(entry.get("workflow_run_id"))
        if not run_id:
            continue
        if matching_run_id is not None and run_id != matching_run_id:
            continue
        if excluded_run_id is not None and run_id == excluded_run_id:
            continue
        return index
    return None


def bind_post_run_page_path_failure(
    ctx: _RecordedBuildTestOutcomeContext,
    page_evidence: Mapping[str, object],
) -> bool:
    """Bind a fresh same-run page-path condition without changing the outcome's structural identity."""
    latest = getattr(ctx, "latest_recorded_build_test_outcome", None)
    if (
        not isinstance(latest, RecordedBuildTestOutcome)
        or not latest.is_authoritative
        or latest.phase != "persisted_block_run"
        or latest.reason_code not in _AMBIGUOUS_NON_DEMONSTRATION_RUN_REASON_CODES
        or latest.verdict != "repairable_failure"
        or not latest.workflow_run_id
    ):
        return False
    condition = _post_run_page_path_failure(
        page_evidence,
        latest.workflow_run_id,
        required_target_url=workflow_target_url(ctx.workflow_yaml),
    )
    if condition is None:
        return False
    ctx.latest_recorded_build_test_outcome = latest.model_copy(update={"page_path_failure": condition})
    return True


def bind_post_run_page_evidence(
    ctx: _RecordedBuildTestOutcomeContext,
    data: Mapping[str, object],
    page_evidence: Mapping[str, object] | None,
    *,
    regraded: RecordedBuildTestOutcome | None = None,
) -> bool:
    """Settle the outcome for this run now that post-run page evidence exists, replacing the
    entry recorded before it rather than appending a second one. Page evidence is a grading
    input rather than a decoration, so ``regraded`` supersedes a verdict reached without it."""
    run_id = _safe_str(data.get("workflow_run_id"))
    if not run_id:
        return False
    if regraded is not None and (regraded.phase != "persisted_block_run" or regraded.workflow_run_id != run_id):
        regraded = None
    latest = ctx.latest_recorded_build_test_outcome
    if latest is None or latest.phase != "persisted_block_run" or latest.workflow_run_id != run_id:
        # Grading before enrichment had no page to key on, so this run may have recorded nothing at all.
        if regraded is None:
            return False
        record_build_test_outcome(ctx, regraded)
        return True
    graded = page_evidence if _post_run_page_evidence_matches_result(data, page_evidence) else None
    page_fields: dict[str, object] = {
        "page_evidence_refs": _page_evidence_refs(graded),
        "page_capture": post_run_page_capture_from_result(data, graded),
        "page_path_failure": _post_run_page_path_failure(graded, run_id),
        "observed_page_value_excerpt": _observed_page_value_excerpt(graded),
    }
    if regraded is not None:
        # record_build_test_outcome resolved these against the executed code; the regrade cannot see it.
        carried = (
            {
                "failed_operation": latest.failed_operation,
                "failed_operation_call_signature": latest.failed_operation_call_signature,
                "failed_operation_code_signature": latest.failed_operation_code_signature,
            }
            if latest.failed_operation is not None
            else {}
        )
        updated = regraded.model_copy(update={**page_fields, **carried})
    else:
        updated = latest.model_copy(update=page_fields)
    ctx.latest_recorded_build_test_outcome = updated
    history = ctx.recorded_build_test_outcome_history
    if history and history[-1].get("workflow_run_id") == run_id:
        history[-1] = _history_entry(ctx, updated)
    if updated.is_authoritative:
        ctx.recorded_persisted_block_run_workflow_run_id = run_id
    return True


def authored_structure_signature_from_workflow(
    workflow_yaml: str | None,
    code_artifact_metadata: object = None,
) -> str | None:
    payload = _authored_structure_payload_from_workflow(workflow_yaml, code_artifact_metadata)
    if payload is None:
        return None
    return _stable_hash(payload)


def authored_block_signatures_from_workflow(
    workflow_yaml: str | None,
    code_artifact_metadata: object = None,
) -> dict[str, str]:
    payload = _authored_structure_payload_from_workflow(workflow_yaml, code_artifact_metadata)
    if payload is None:
        return {}
    signatures: dict[str, str] = {}
    code_blocks = payload.get("code_blocks")
    if not isinstance(code_blocks, list):
        return signatures
    for block in code_blocks:
        if not isinstance(block, Mapping):
            continue
        label = _safe_str(block.get("label"))
        if not label:
            continue
        signatures[label] = _stable_hash(
            {
                "code_hash": block.get("code_hash"),
                "parameter_keys": block.get("parameter_keys"),
                "output_metadata": block.get("output_metadata"),
            }
        )
    return signatures


def authored_block_code_hashes_from_workflow(workflow_yaml: str | None) -> dict[str, str]:
    payload = _authored_structure_payload_from_workflow(workflow_yaml, None)
    if payload is None:
        return {}
    code_blocks = payload.get("code_blocks")
    if not isinstance(code_blocks, list):
        return {}
    hashes: dict[str, str] = {}
    for block in code_blocks:
        if not isinstance(block, Mapping):
            continue
        label = _safe_str(block.get("label"))
        code_hash = _safe_str(block.get("code_hash"))
        if label and code_hash:
            hashes[label] = code_hash
    return hashes


def authored_block_parameter_keys_from_workflow(
    workflow_yaml: str | None,
    code_artifact_metadata: object = None,
) -> dict[str, list[str]]:
    payload = _authored_structure_payload_from_workflow(workflow_yaml, code_artifact_metadata)
    if payload is None:
        return {}
    result: dict[str, list[str]] = {}
    code_blocks = payload.get("code_blocks")
    if not isinstance(code_blocks, list):
        return result
    for block in code_blocks:
        if not isinstance(block, Mapping):
            continue
        label = _safe_str(block.get("label"))
        if not label:
            continue
        keys = block.get("parameter_keys")
        if isinstance(keys, list):
            result[label] = [_safe_str(key) for key in keys if _safe_str(key)]
    return result


def recorded_outcome_from_authoring_repair_context(
    repair_context: CodeAuthoringRepairContext,
) -> RecordedBuildTestOutcome:
    reason_code = _authoring_reason_code(repair_context.reason_code)
    identity_payload = {
        "reason_code": repair_context.reason_code,
        "unresolved_names": sorted(repair_context.unresolved_names),
        "parameter_keys": sorted(repair_context.parameter_keys),
        "available_parameter_keys": sorted(repair_context.available_parameter_keys),
        "binding_candidates": sorted(repair_context.binding_candidates),
        "missing_output_key": _bounded_ref(repair_context.missing_output_key),
        "available_output_keys": sorted(repair_context.available_output_keys),
        "current_block_parameter_keys": sorted(repair_context.current_block_parameter_keys),
        "output_dependency_failure_class": _bounded_ref(repair_context.output_dependency_failure_class),
        "selector": _bounded_ref(repair_context.selector),
        "refiner_selector": _bounded_ref(repair_context.refiner_selector),
        "runtime_failure_class": _bounded_ref(repair_context.runtime_failure_class),
        "failed_block_status": _bounded_ref(repair_context.failed_block_status),
    }
    page_refs = _page_refs_from_authoring_context(repair_context)
    return RecordedBuildTestOutcome(
        phase="author_time_reject",
        attempted_tool="update_workflow",
        attempted_block_label=repair_context.block_label,
        verdict="authoring_rejected",
        reason_code=reason_code,
        block_labels=[repair_context.block_label],
        workflow_run_id=repair_context.workflow_run_id,
        structural_failure_identity="authoring:" + _stable_hash(identity_payload),
        page_evidence_refs=page_refs,
        observed_evidence_summary=_bounded_text(repair_context.runtime_failure_reason or repair_context.reason_code),
        key_provenance={
            "structural_failure_identity": "CodeAuthoringRepairContext structural fields",
            "page_evidence_refs": "CodeAuthoringRepairContext bounded page fields",
        },
    )


def recorded_outcome_from_author_time_reject(
    *,
    reason_code: BuildTestOutcomeReasonCode,
    attempted_tool: str = "update_workflow",
    attempted_block_label: str = "",
    block_labels: Sequence[str] = (),
    structural_failure_identity: str = "",
    structural_payload: Mapping[str, object] | None = None,
    authored_structure_signature: str | None = None,
    observed_evidence_summary: str = "",
    observed_page_value_excerpt: str = "",
    page_evidence_refs: Sequence[str] = (),
    missing_requested_output_facts: Sequence[Mapping[str, object]] = (),
    code_safety_rejection_facts: Sequence[CodeSafetyRejectionFact] = (),
) -> RecordedBuildTestOutcome:
    if structural_payload is not None:
        structural_failure_identity = "author_time:" + _stable_hash(structural_payload)
    return RecordedBuildTestOutcome(
        phase="author_time_reject",
        attempted_tool=attempted_tool,
        attempted_block_label=attempted_block_label,
        verdict="authoring_rejected",
        reason_code=reason_code,
        block_labels=_clean_list(block_labels),
        structural_failure_identity=structural_failure_identity,
        authored_structure_signature=authored_structure_signature,
        missing_requested_output_facts=[dict(fact) for fact in missing_requested_output_facts],
        code_safety_rejection_facts=list(code_safety_rejection_facts),
        observed_evidence_summary=_bounded_text(observed_evidence_summary),
        observed_page_value_excerpt=" ".join(observed_page_value_excerpt.split())[:_VALUE_EXCERPT_MAX],
        page_evidence_refs=_clean_list(page_evidence_refs),
        key_provenance={
            "structural_failure_identity": "author-time validator structural reason",
            "page_evidence_refs": "author-time validator structural refs",
        },
    )


def recorded_outcome_from_scout_act_observe_hollow(
    *,
    interaction_tool: str,
    selector: str,
    current_url: str,
    source_url: str | None,
    page_evidence: Mapping[str, object] | None,
    recapture_attempted: bool,
    recapture_result: str,
) -> RecordedBuildTestOutcome:
    shape = _hollow_page_shape(page_evidence)
    source_origin = _origin_ref(source_url)
    current_origin = _origin_ref(current_url)
    bounded_recapture_result = _bounded_ref(recapture_result)
    value_excerpt = _observed_page_value_excerpt(page_evidence)
    LOG.info(
        "ember_hollow_value_carry",
        reason_code="scout_act_observe_hollow_after_interaction",
        value_excerpt_len=len(value_excerpt),
        value_excerpt_sha8=hashlib.sha256(value_excerpt.encode()).hexdigest()[:8] if value_excerpt else "",
        current_origin=current_origin,
    )
    structural_payload = {
        "interaction_tool": _bounded_ref(interaction_tool),
        "selector": _bounded_ref(selector),
        "source_origin": source_origin,
        "current_origin": current_origin,
        "shape": shape,
        "recapture_attempted": recapture_attempted,
        "recapture_result": bounded_recapture_result,
    }
    page_refs = list(dict.fromkeys(ref for ref in (source_origin, current_origin) if ref))
    page_refs.extend(
        [
            f"forms:{shape['form_count']}",
            f"navigation_targets:{shape['navigation_target_count']}",
            f"result_containers:{shape['result_container_count']}",
            f"clickable_controls:{shape['clickable_control_count']}",
            f"recapture_attempted:{str(recapture_attempted).lower()}",
            f"recapture_result:{bounded_recapture_result}",
        ]
    )
    return RecordedBuildTestOutcome(
        phase="scout_evaluate",
        attempted_tool="scout_interaction",
        attempted_target=_bounded_ref(selector),
        verdict="repairable_failure",
        reason_code="scout_act_observe_hollow_after_interaction",
        structural_failure_identity="scout_act_observe:" + _stable_hash(structural_payload),
        page_evidence_refs=page_refs,
        observed_evidence_summary="Scout interaction reached the page, but bounded page evidence stayed hollow.",
        observed_page_value_excerpt=value_excerpt,
        key_provenance={
            "structural_failure_identity": "scout interaction identity and bounded hollow page shape",
            "page_evidence_refs": "scout interaction source/current URL origins and structural counts",
        },
    )


def _required_input_unbound_identity(
    failed_block: Mapping[str, object] | None,
    referenced_unbound_keys: Sequence[str],
) -> str:
    return "required_input_unbound:" + _stable_hash(
        {
            "source": "required_input_unbound",
            "referenced_unbound_keys": sorted({str(key) for key in referenced_unbound_keys}),
            "block_label": _safe_str(failed_block.get("label")) if failed_block is not None else "",
            "block_status": _safe_str(failed_block.get("status")) if failed_block is not None else "",
        }
    )


def _required_input_unbound_outcome(
    failed_block: Mapping[str, object] | None,
    block_labels: list[str],
    requested_block_labels: list[str],
    executed_block_labels: list[str],
    block_shape_hashes: Mapping[str, str],
    workflow_run_id: str | None,
    page_capture: BuildTestPacketPageCapture | None,
    authored_structure_signature: str | None,
    referenced_unbound_keys: Sequence[str],
    failed_operation: BuildTestFailedOperation | None = None,
) -> RecordedBuildTestOutcome:
    return RecordedBuildTestOutcome(
        phase="persisted_block_run",
        attempted_tool="update_and_run_blocks",
        attempted_block_label=_safe_str(failed_block.get("label")) if failed_block is not None else "",
        verdict="repairable_failure",
        reason_code="required_input_unbound",
        workflow_run_id=workflow_run_id or None,
        block_labels=block_labels,
        requested_block_labels=requested_block_labels,
        executed_block_labels=executed_block_labels,
        block_shape_hashes=dict(block_shape_hashes),
        structural_failure_identity=_required_input_unbound_identity(failed_block, referenced_unbound_keys),
        page_capture=page_capture,
        authored_structure_signature=authored_structure_signature,
        failed_operation=failed_operation,
        observed_evidence_summary=_bounded_text(
            "unbound required inputs: " + ", ".join(_clean_list(referenced_unbound_keys))
        ),
        key_provenance={
            "structural_failure_identity": (
                "resolution-seam unbound required parameter keys referenced by the failed block"
                if failed_block is not None
                else "blank inputs that run-context init resolves as required login credential fields"
            )
        },
    )


def recorded_outcome_from_run_blocks_result(
    result: Mapping[str, object],
    *,
    page_evidence: Mapping[str, object] | None = None,
    recorded_run_outcome: RecordedRunOutcome | None = None,
    completion_verification: CompletionVerificationResult | None = None,
    authored_structure_signature: str | None = None,
    requested_output_parameter_payloads: Sequence[BuildTestPacketRequestedOutput] | None = None,
    registered_output_parameter_payloads: Sequence[Mapping[str, object]] | None = None,
    declared_goal_path_omissions: Sequence[Mapping[str, object]] | None = None,
    unbound_required_parameter_keys: Sequence[str] | None = None,
    block_parameter_keys: Mapping[str, Sequence[str]] | None = None,
    block_shape_hashes: Mapping[str, str] | None = None,
    block_associations_by_label: Mapping[str, str] | None = None,
    runtime_failure_class: str | None = None,
    blank_login_credential_input_keys: Sequence[str] = (),
) -> RecordedBuildTestOutcome | None:
    outcome = _recorded_outcome_from_run_blocks_result(
        result,
        page_evidence=page_evidence,
        recorded_run_outcome=recorded_run_outcome,
        completion_verification=completion_verification,
        authored_structure_signature=authored_structure_signature,
        requested_output_parameter_payloads=requested_output_parameter_payloads,
        registered_output_parameter_payloads=registered_output_parameter_payloads,
        declared_goal_path_omissions=declared_goal_path_omissions,
        unbound_required_parameter_keys=unbound_required_parameter_keys,
        block_parameter_keys=block_parameter_keys,
        block_shape_hashes=block_shape_hashes,
        block_associations_by_label=block_associations_by_label,
        runtime_failure_class=runtime_failure_class,
        blank_login_credential_input_keys=blank_login_credential_input_keys,
    )
    if outcome is None:
        return None
    facts, rows_omitted = _recorded_block_outcome_facts(_block_dicts(_dict(result.get("data")).get("blocks")))
    if not facts:
        return outcome
    return outcome.model_copy(
        update={"recorded_block_outcome_facts": facts, "recorded_block_outcome_rows_omitted": rows_omitted}
    )


def _recorded_outcome_from_run_blocks_result(
    result: Mapping[str, object],
    *,
    page_evidence: Mapping[str, object] | None = None,
    recorded_run_outcome: RecordedRunOutcome | None = None,
    completion_verification: CompletionVerificationResult | None = None,
    authored_structure_signature: str | None = None,
    requested_output_parameter_payloads: Sequence[BuildTestPacketRequestedOutput] | None = None,
    registered_output_parameter_payloads: Sequence[Mapping[str, object]] | None = None,
    declared_goal_path_omissions: Sequence[Mapping[str, object]] | None = None,
    unbound_required_parameter_keys: Sequence[str] | None = None,
    block_parameter_keys: Mapping[str, Sequence[str]] | None = None,
    block_shape_hashes: Mapping[str, str] | None = None,
    block_associations_by_label: Mapping[str, str] | None = None,
    runtime_failure_class: str | None = None,
    blank_login_credential_input_keys: Sequence[str] = (),
) -> RecordedBuildTestOutcome | None:
    data = _dict(result.get("data"))
    workflow_run_id = _safe_str(data.get("workflow_run_id"))
    blocks = _block_dicts(data.get("blocks"))
    failed_block = newest_failed_block(blocks)
    failed_operation = failed_operation_from_run_blocks_result(
        result, block_associations_by_label=block_associations_by_label
    )
    block_labels = [
        label for block in blocks if (label := redacted_terminal_text(_safe_str(block.get("label")))) is not None
    ]
    requested = data.get("requested_block_labels")
    requested_block_labels = (
        _clean_list(
            [redacted for label in requested if isinstance(label, str) if (redacted := redacted_terminal_text(label))]
        )
        if isinstance(requested, list)
        else []
    )
    connect_failure = connect_failure_from_run_blocks_result(result)
    if connect_failure is not None:
        return RecordedBuildTestOutcome(
            phase="persisted_block_run",
            attempted_tool="update_and_run_blocks",
            verdict="not_authoritative",
            reason_code="unrecoverable_tool_error",
            workflow_run_id=connect_failure.workflow_run_id,
            requested_block_labels=requested_block_labels,
            structural_failure_identity=f"build_test_connect:{connect_failure.state}",
            completed_block_associations=_block_associations(
                blocks, block_associations_by_label, _COMPLETED_BLOCK_STATUSES
            ),
            connect_failure=connect_failure,
            observed_evidence_summary=build_test_connect_failure_sentence(connect_failure),
            key_provenance={"structural_failure_identity": "typed build-test browser acquisition fact"},
        )
    executed_block_labels = _clean_list(
        [
            redacted
            for block in blocks
            if _safe_str(block.get("status")) in _EXECUTED_BLOCK_STATUSES
            if (redacted := redacted_terminal_text(_safe_str(block.get("label"))))
        ]
    )
    executed_block_associations = _block_associations(blocks, block_associations_by_label, _EXECUTED_BLOCK_STATUSES)
    completed_block_associations = _block_associations(blocks, block_associations_by_label, _COMPLETED_BLOCK_STATUSES)
    block_shape_hashes = dict(block_shape_hashes or {})
    outside_cancel = outside_cancel_from_result(result)
    if outside_cancel is not None:
        return RecordedBuildTestOutcome(
            phase="persisted_block_run",
            attempted_tool="update_and_run_blocks",
            verdict="not_authoritative",
            reason_code="canceled_outside_chat",
            workflow_run_id=workflow_run_id or None,
            block_labels=block_labels,
            requested_block_labels=requested_block_labels,
            executed_block_labels=executed_block_labels,
            block_shape_hashes=block_shape_hashes,
            executed_block_associations=executed_block_associations,
            completed_block_associations=completed_block_associations,
            authored_structure_signature=authored_structure_signature,
            observed_evidence_summary=outside_cancel_sentence(outside_cancel),
        )
    referenced_unbound_keys = _referenced_unbound_input_keys(
        result,
        failed_block,
        unbound_required_parameter_keys or [],
        block_parameter_keys or {},
        blank_login_credential_input_keys,
    )
    graded_page_evidence = page_evidence if _post_run_page_evidence_matches_result(data, page_evidence) else None
    page_refs = _page_evidence_refs(graded_page_evidence)
    page_capture = post_run_page_capture_from_result(data, graded_page_evidence)
    output_refs = _output_evidence_refs(blocks)
    verification_identity = _completion_verification_identity(completion_verification)
    authoritative_workflow_run_id = (
        recorded_run_outcome.workflow_run_id if recorded_run_outcome is not None else None
    ) or workflow_run_id
    requested_output_payloads = list(requested_output_parameter_payloads or [])
    if requested_output_parameter_payloads is None:
        for payload in _mapping_list(data.get("requested_output_parameter_definitions")):
            try:
                requested_output_payloads.append(BuildTestPacketRequestedOutput.model_validate(payload))
            except ValueError:
                continue
    raw_registered_output_payloads = data.get("registered_output_parameter_values")
    omission_registered_output_payloads = (
        registered_output_parameter_payloads
        if registered_output_parameter_payloads is not None
        else (
            _mapping_list(raw_registered_output_payloads) if isinstance(raw_registered_output_payloads, list) else None
        )
    )
    registered_output_models: list[_RegisteredOutputParameterValue] = []
    for payload in omission_registered_output_payloads or []:
        try:
            registered_output_models.append(_RegisteredOutputParameterValue.model_validate(payload))
        except ValueError:
            continue
    typed_output_omission_facts = _merge_missing_requested_output_facts(
        (
            _typed_requested_output_omission_facts(
                requested_output_payloads,
                registered_output_models,
                authoritative_workflow_run_id,
            )
            if omission_registered_output_payloads is not None
            else []
        ),
        _declared_goal_path_omission_facts(
            declared_goal_path_omissions or [],
            authoritative_workflow_run_id,
            blocks,
        ),
    )
    missing_output_facts = _merge_missing_requested_output_facts(
        _missing_requested_output_facts(completion_verification, blocks),
        typed_output_omission_facts,
    )
    page_path_failure = _post_run_page_path_failure(graded_page_evidence, authoritative_workflow_run_id or None)
    runtime_output_facts = _runtime_output_repair_facts(
        completion_verification,
        blocks,
        registered_output_parameter_payloads or _mapping_list(data.get("registered_output_parameter_values")),
        authoritative_workflow_run_id,
    )
    if recorded_run_outcome is not None and (
        failed_block is None or _run_outcome_reason_code(recorded_run_outcome) in _TERMINAL_CHALLENGE_REASON_CODES
    ):
        reason_code = _run_outcome_reason_code(recorded_run_outcome)
        if reason_code in _TERMINAL_CHALLENGE_REASON_CODES:
            return RecordedBuildTestOutcome(
                phase="persisted_block_run",
                attempted_tool="update_and_run_blocks",
                verdict="not_authoritative",
                reason_code=reason_code,
                workflow_run_id=recorded_run_outcome.workflow_run_id or workflow_run_id or None,
                block_labels=block_labels,
                requested_block_labels=requested_block_labels,
                executed_block_labels=executed_block_labels,
                block_shape_hashes=block_shape_hashes,
                executed_block_associations=executed_block_associations,
                completed_block_associations=completed_block_associations,
                page_capture=page_capture,
                authored_structure_signature=authored_structure_signature,
                failed_operation=failed_operation,
                observed_evidence_summary=recorded_run_outcome.display_reason or "",
                key_provenance={"structural_failure_identity": "terminal blocker precedence suppresses repair prompt"},
            )
        if recorded_run_outcome.verdict == "demonstrated":
            return RecordedBuildTestOutcome(
                phase="persisted_block_run",
                attempted_tool="update_and_run_blocks",
                verdict="progress_observed",
                reason_code="verified_success",
                workflow_run_id=recorded_run_outcome.workflow_run_id or workflow_run_id or None,
                block_labels=block_labels,
                requested_block_labels=requested_block_labels,
                executed_block_labels=executed_block_labels,
                block_shape_hashes=block_shape_hashes,
                executed_block_associations=executed_block_associations,
                completed_block_associations=completed_block_associations,
                verified_progress_marker=verification_identity or "run_completed_verified",
                page_capture=page_capture,
                evidence_refs=output_refs,
                authored_structure_signature=authored_structure_signature,
                failed_operation=failed_operation,
                observed_evidence_summary=recorded_run_outcome.display_reason or "Completion verification passed.",
                key_provenance={
                    "verified_progress_marker": "CompletionVerificationResult satisfied criteria",
                    "evidence_refs": "run output structure",
                },
            )
        if recorded_run_outcome.verdict == "not_evaluated":
            return RecordedBuildTestOutcome(
                phase="persisted_block_run",
                attempted_tool="update_and_run_blocks",
                verdict="not_authoritative",
                reason_code=reason_code,
                workflow_run_id=recorded_run_outcome.workflow_run_id or workflow_run_id or None,
                block_labels=block_labels,
                requested_block_labels=requested_block_labels,
                executed_block_labels=executed_block_labels,
                failed_block_labels=_failed_block_labels(blocks),
                block_shape_hashes=block_shape_hashes,
                executed_block_associations=executed_block_associations,
                completed_block_associations=completed_block_associations,
                page_capture=page_capture,
                # Only the excerpt: page_evidence_refs feed structural_key, which would mint
                # authority on an outcome whose whole point is that nothing was evaluated.
                observed_page_value_excerpt=_observed_page_value_excerpt(graded_page_evidence),
                authored_structure_signature=authored_structure_signature,
                failed_operation=failed_operation,
                observed_evidence_summary=recorded_run_outcome.display_reason or "",
                key_provenance={
                    "structural_failure_identity": "run outcome was not evaluated",
                    "observed_page_value_excerpt": "bounded post-run page evidence",
                },
            )
        if referenced_unbound_keys:
            return _required_input_unbound_outcome(
                failed_block,
                block_labels,
                requested_block_labels,
                executed_block_labels,
                block_shape_hashes,
                recorded_run_outcome.workflow_run_id or workflow_run_id or None,
                page_capture,
                authored_structure_signature,
                referenced_unbound_keys,
                failed_operation,
            )
        structural_identity = verification_identity or _typed_omission_identity(missing_output_facts)
        evidence_refs = output_refs
        if not structural_identity and not page_refs and not evidence_refs:
            return RecordedBuildTestOutcome(
                phase="persisted_block_run",
                attempted_tool="update_and_run_blocks",
                verdict="not_authoritative",
                reason_code=reason_code,
                workflow_run_id=recorded_run_outcome.workflow_run_id or workflow_run_id or None,
                block_labels=block_labels,
                requested_block_labels=requested_block_labels,
                executed_block_labels=executed_block_labels,
                block_shape_hashes=block_shape_hashes,
                executed_block_associations=executed_block_associations,
                completed_block_associations=completed_block_associations,
                page_capture=page_capture,
                authored_structure_signature=authored_structure_signature,
                failed_operation=failed_operation,
                observed_evidence_summary=recorded_run_outcome.display_reason or "",
                key_provenance={"structural_failure_identity": "no typed verification/page/output identity available"},
            )
        if (
            completion_verification is not None
            and only_degraded_blocking(completion_verification)
            and _recorded_outcome_degrade_eligible(recorded_run_outcome, failed_block)
        ):
            return RecordedBuildTestOutcome(
                phase="persisted_block_run",
                attempted_tool="update_and_run_blocks",
                verdict="not_authoritative",
                reason_code="fallback_floor_turn_unsatisfiable",
                workflow_run_id=recorded_run_outcome.workflow_run_id or workflow_run_id or None,
                block_labels=block_labels,
                requested_block_labels=requested_block_labels,
                executed_block_labels=executed_block_labels,
                block_shape_hashes=block_shape_hashes,
                executed_block_associations=executed_block_associations,
                completed_block_associations=completed_block_associations,
                page_capture=page_capture,
                authored_structure_signature=authored_structure_signature,
                failed_operation=failed_operation,
                observed_evidence_summary=recorded_run_outcome.display_reason or "",
                key_provenance={"structural_failure_identity": "turn-unsatisfiable fallback floor, no reachable route"},
            )
        return RecordedBuildTestOutcome(
            phase="persisted_block_run",
            attempted_tool="update_and_run_blocks",
            verdict="repairable_failure",
            reason_code="no_meaningful_output" if missing_output_facts else reason_code,
            workflow_run_id=recorded_run_outcome.workflow_run_id or workflow_run_id or None,
            block_labels=block_labels,
            requested_block_labels=requested_block_labels,
            executed_block_labels=executed_block_labels,
            block_shape_hashes=block_shape_hashes,
            structural_failure_identity=structural_identity,
            page_evidence_refs=page_refs,
            page_capture=page_capture,
            evidence_refs=evidence_refs,
            missing_requested_output_facts=missing_output_facts,
            runtime_output_repair_facts=runtime_output_facts,
            page_path_failure=page_path_failure,
            authored_structure_signature=authored_structure_signature,
            failed_operation=failed_operation,
            executed_block_associations=executed_block_associations,
            completed_block_associations=completed_block_associations,
            observed_page_value_excerpt=_observed_page_value_excerpt(graded_page_evidence),
            observed_evidence_summary=recorded_run_outcome.display_reason or "",
            key_provenance={
                "structural_failure_identity": (
                    "same-run requested-output omission facts"
                    if typed_output_omission_facts
                    else "CompletionVerificationResult verdict structure"
                ),
                "observed_page_value_excerpt": "bounded post-run page evidence",
                "page_evidence_refs": "bounded post-run page evidence",
                "evidence_refs": "run output structure",
                "missing_requested_output_facts": (
                    "same-run requested output definitions and registered values"
                    if typed_output_omission_facts
                    else "CompletionVerificationResult unsatisfied output paths and run output shape"
                ),
                "runtime_output_repair_facts": "same-run registered output parameters and completion verdicts",
                "page_path_failure": "same-run bounded post-run page structure and executable continuations",
            },
        )
    run_status = _safe_str(data.get("overall_status"))
    failure_type = _safe_str(data.get("failure_type"))
    failure_categories = _failure_category_refs(carrier_backed_anti_bot_categories(data.get("failure_categories")))
    status = _safe_str(failed_block.get("status")) if failed_block is not None else run_status
    runtime_failure_identity = _runtime_failure_identity(failed_block, runtime_failure_class)
    failed_operation_identity = (
        _stable_hash(
            {
                "kind": failed_operation.kind,
                "block_label": failed_operation.block_label,
                "failing_line": failed_operation.failing_line,
            }
        )
        if failed_operation is not None
        else ""
    )
    if referenced_unbound_keys:
        return _required_input_unbound_outcome(
            failed_block,
            block_labels,
            requested_block_labels,
            executed_block_labels,
            block_shape_hashes,
            workflow_run_id or None,
            page_capture,
            authored_structure_signature,
            referenced_unbound_keys,
            failed_operation,
        )
    if not (
        failure_categories
        or failure_type
        or runtime_failure_identity
        or failed_operation_identity
        or page_refs
        or output_refs
        or missing_output_facts
    ):
        return None
    structural_identity_payload: dict[str, object] = {
        "failure_type": failure_type,
        "failure_categories": failure_categories,
        "runtime_failure_identity": runtime_failure_identity,
        "status": status,
    }
    if failed_operation_identity:
        structural_identity_payload["failed_operation_identity"] = failed_operation_identity
    structural_identity = (
        _stable_hash(structural_identity_payload)
        if failure_categories or failure_type or runtime_failure_identity or failed_operation_identity
        else ""
    )
    if not structural_identity:
        structural_identity = _typed_omission_identity(missing_output_facts)
    verdict: BuildTestOutcomeVerdict = (
        "repairable_failure"
        if bool(result.get("ok")) is False or failed_block is not None or missing_output_facts
        else "progress_observed"
    )
    if not structural_identity and not page_refs and not output_refs:
        verdict = "not_authoritative"
    reason_code = (
        "runtime_block_failure"
        if failed_block is not None or not bool(result.get("ok"))
        else ("no_meaningful_output" if missing_output_facts else "run_completed_unevaluated")
    )
    if any(ref.split(":", 1)[0] == _UNRECOVERABLE_TOOL_ERROR_CATEGORY for ref in failure_categories):
        # The run failed on the tool plane, not on what was authored, so it is not test
        # signal: dropping the identity keys it out of outcome dedup and grounding too.
        verdict = "not_authoritative"
        reason_code = "unrecoverable_tool_error"
        structural_identity = ""
        page_refs = []
    has_runtime_failure_evidence = bool(
        failure_categories or failure_type or runtime_failure_identity or failed_operation_identity or failed_block
    )
    if (
        verdict == "repairable_failure"
        and not has_runtime_failure_evidence
        and completion_verification is not None
        and only_degraded_blocking(completion_verification)
    ):
        verdict = "not_authoritative"
        reason_code = "fallback_floor_turn_unsatisfiable"
    return RecordedBuildTestOutcome(
        phase="persisted_block_run",
        attempted_tool="update_and_run_blocks",
        attempted_block_label=redacted_terminal_text(_safe_str(failed_block.get("label"))) or ""
        if failed_block is not None
        else "",
        verdict=verdict,
        reason_code=reason_code,
        workflow_run_id=workflow_run_id or None,
        block_labels=block_labels,
        requested_block_labels=requested_block_labels,
        executed_block_labels=executed_block_labels,
        failed_block_labels=_clean_list(
            [redacted for label in _failed_block_labels(blocks) if (redacted := redacted_terminal_text(label))]
        ),
        block_shape_hashes=block_shape_hashes,
        structural_failure_identity=structural_identity,
        page_evidence_refs=page_refs,
        page_capture=page_capture,
        evidence_refs=output_refs,
        missing_requested_output_facts=missing_output_facts,
        authored_structure_signature=authored_structure_signature,
        failed_operation=failed_operation,
        executed_block_associations=executed_block_associations,
        completed_block_associations=completed_block_associations,
        observed_page_value_excerpt=_observed_page_value_excerpt(graded_page_evidence),
        # The failed block's recorded reason carries the exception and its line; the run status is
        # the word "failed" and says nothing a repair can act on.
        observed_evidence_summary=(
            _bounded_text(failed_block.get("failure_reason")) if failed_block is not None else ""
        )
        or _bounded_text(run_status),
        key_provenance={
            "structural_failure_identity": (
                "typed runtime failure structure"
                if runtime_failure_identity or failed_operation_identity
                else "typed failure categories or failure_type"
            ),
            "page_evidence_refs": "bounded post-run page evidence",
            "evidence_refs": "run output structure",
            "missing_requested_output_facts": "same-run requested output definitions and registered values",
        },
    )


def failed_operation_from_run_blocks_result(
    result: Mapping[str, object],
    *,
    block_associations_by_label: Mapping[str, str] | None = None,
) -> BuildTestFailedOperation | None:
    """Project the runner's exact browser-operation code without interpreting failure prose."""

    if outside_cancel_from_result(result) is not None:
        return None
    data = _dict(result.get("data"))
    failed_block = newest_failed_block(_block_dicts(data.get("blocks")))
    if failed_block is None:
        return None
    error_codes = failed_block.get("error_codes")
    if not isinstance(error_codes, list) or _BROWSER_OPERATION_FAILED not in error_codes:
        return None
    failing_line = data.get("failing_code_line")
    return BuildTestFailedOperation(
        kind="browser_operation_failed",
        workflow_run_id=_safe_str(data.get("workflow_run_id")) or None,
        workflow_run_block_id=_safe_str(failed_block.get("workflow_run_block_id")) or None,
        block_label=_safe_str(failed_block.get("label")) or None,
        failing_line=failing_line if type(failing_line) is int else None,
        block_association=(block_associations_by_label or {}).get(_safe_str(failed_block.get("label"))),
    )


def failed_block_bound_credential_ids(
    workflow_yaml: str | None,
    run_data: Mapping[str, object],
    run_parameter_values: Mapping[str, object] | None = None,
) -> set[str]:
    """The one saved credential bound to the run's failed code block, or nothing when it is not exactly one."""
    failed_block = newest_failed_block(_block_dicts(run_data.get("blocks")))
    if failed_block is None:
        return set()
    parsed = parse_workflow_yaml(workflow_yaml or "")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("workflow_definition"), dict):
        return set()
    parameters = parsed["workflow_definition"].get("parameters") or []
    credential_params_by_key = credential_param_ids(parameters)
    declared_credential_keys = {
        parameter.get("key")
        for parameter in parameters
        if isinstance(parameter, dict)
        and (
            _safe_str(parameter.get("parameter_type")).lower() == "credential"
            or _safe_str(parameter.get("workflow_parameter_type")).lower() == "credential_id"
        )
    }
    # A value the run was given for a credential parameter is the credential it bound, not the default,
    # and the only one when the parameter declares no default.
    credential_params_by_key.update(
        {
            key: {value}
            for key, value in (run_parameter_values or {}).items()
            if key in declared_credential_keys and isinstance(value, str) and value
        }
    )
    for parameter in parameters:
        fallbacks = parameter.get("fallback_credential_ids") if isinstance(parameter, dict) else None
        if isinstance(fallbacks, list) and parameter.get("key") in credential_params_by_key:
            credential_params_by_key[parameter["key"]] |= {item for item in fallbacks if isinstance(item, str)}
    label = _safe_str(failed_block.get("label"))
    code_blocks = [
        block
        for block in workflow_blocks(parsed, {label})
        if block.get("label") == label and _safe_str(block.get("block_type")).lower() == BlockType.CODE.value
    ]
    if not code_blocks:
        return set()
    credential_ids = block_credential_ids(code_blocks[0], credential_params_by_key)
    # A rotation pool or a fallback list picks its credential per run, out of reach here, so naming any
    # member could send the user to edit a credential the site never saw. A vault-item binding has no card.
    return credential_ids if len(credential_ids) == 1 and saved_credential_ids(credential_ids) else set()


def connect_failure_from_run_blocks_result(result: Mapping[str, object]) -> BuildTestConnectFailure | None:
    data = _dict(result.get("data"))
    payload = data.get("build_test_connect_failure")
    if not isinstance(payload, Mapping):
        return _code_block_browser_not_acquired(result, data)
    try:
        return BuildTestConnectFailure.model_validate(payload)
    except ValueError:
        return None


_LOOP_BLOCK_TYPE_NAMES = frozenset({BlockType.FOR_LOOP.name, BlockType.WHILE_LOOP.name})
_BROWSER_STAGE_STATES: dict[str, BuildTestConnectFailureState] = {
    CODE_BLOCK_BROWSER_NOT_ACQUIRED_ERROR_CODE: "browser_not_obtained",
    CODE_BLOCK_BROWSER_ACCESS_REFUSED_ERROR_CODE: "browser_access_refused",
    CODE_BLOCK_BROWSER_CAPTURE_FAILED_ERROR_CODE: "browser_capture_failed",
}


def _code_block_browser_not_acquired(
    result: Mapping[str, object], data: Mapping[str, object]
) -> BuildTestConnectFailure | None:
    """The run stopped because CODE block runs never obtained their browser. Any other failed row, other than a
    loop enclosing one of them, means the run failed for its own reasons too, so the fact is not claimed then."""
    run_failed = result.get("ok") is False or _safe_str(data.get("overall_status")).lower() in _FAILED_BLOCK_STATUSES
    workflow_run_id = _safe_str(data.get("workflow_run_id"))
    if not run_failed or not workflow_run_id or data.get("control_signal") is not None:
        return None
    blocks = _block_dicts(data.get("blocks"))
    failed = [block for block in blocks if _safe_str(block.get("status")).lower() in _FAILED_BLOCK_STATUSES]
    matches = [
        (_safe_str(block.get("workflow_run_block_id")), code)
        for block in failed
        if _safe_str(block.get("block_type")).upper() == BlockType.CODE.name
        for code in undeclared_browser_stage_codes(block)
    ]
    match_ids = [block_id for block_id, _ in matches]
    if not match_ids or not all(match_ids) or set(match_ids) & recovered_agent_step_child_ids(blocks):
        return None
    rows_by_id = {block_id: block for block in blocks if (block_id := _safe_str(block.get("workflow_run_block_id")))}
    allowed_failed_ids = set(match_ids)
    for match_id in match_ids:
        seen: set[str] = set()
        parent_id = _safe_str(rows_by_id[match_id].get("parent_workflow_run_block_id"))
        while parent_id in rows_by_id and parent_id not in seen:
            seen.add(parent_id)
            parent = rows_by_id[parent_id]
            if _safe_str(parent.get("block_type")).upper() in _LOOP_BLOCK_TYPE_NAMES:
                allowed_failed_ids.add(parent_id)
            parent_id = _safe_str(parent.get("parent_workflow_run_block_id"))
    if any(_safe_str(block.get("workflow_run_block_id")) not in allowed_failed_ids for block in failed):
        return None
    return BuildTestConnectFailure(
        state=_BROWSER_STAGE_STATES[matches[0][1]], workflow_run_id=workflow_run_id, workflow_run_block_id=match_ids[0]
    )


def _stable_hash(payload: object) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _authored_structure_payload_from_workflow(
    workflow_yaml: str | None,
    code_artifact_metadata: object,
) -> dict[str, object] | None:
    if not isinstance(workflow_yaml, str) or not workflow_yaml.strip():
        return None
    parsed = _parse_workflow_yaml(workflow_yaml)
    if not isinstance(parsed, Mapping):
        return None
    definition = _dict(parsed.get("workflow_definition"))
    code_blocks = _code_block_signature_payloads(definition.get("blocks"))
    if not code_blocks:
        return None
    metadata_by_label = _artifact_metadata_by_label(code_artifact_metadata)
    return {
        "version": _AUTHORED_STRUCTURE_VERSION,
        "workflow_parameter_keys": _workflow_parameter_keys(definition),
        "code_blocks": [
            {
                **block,
                "output_metadata": _artifact_output_metadata_signature(metadata_by_label.get(str(block["label"]))),
            }
            for block in code_blocks
        ],
    }


def _parse_workflow_yaml(workflow_yaml: str) -> object:
    try:
        return safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return None


def _workflow_parameter_keys(definition: Mapping[str, object]) -> list[str]:
    keys: list[str] = []
    for parameter in _mapping_list(definition.get("parameters")):
        key = _safe_str(parameter.get("key"))
        if key:
            keys.append(key)
    return sorted(dict.fromkeys(keys))


def _code_block_signature_payloads(value: object) -> list[dict[str, object]]:
    payloads: list[dict[str, object]] = []
    for block in _mapping_list(value):
        block_type = _safe_str(block.get("block_type")).lower()
        if block_type == "code":
            label = _safe_str(block.get("label"))
            code = block.get("code")
            if label and isinstance(code, str):
                payloads.append(
                    {
                        "label": label,
                        "code_hash": _stable_hash(_normalized_code_text(code)),
                        "parameter_keys": _string_list(block.get("parameter_keys")),
                    }
                )
        for child_key in ("blocks", "loop_blocks"):
            payloads.extend(_code_block_signature_payloads(block.get(child_key)))
        for branch in _mapping_list(block.get("branch_conditions")):
            payloads.extend(_code_block_signature_payloads(branch.get("blocks")))
    return sorted(payloads, key=lambda item: str(item.get("label")))


def _authoring_reason_code(value: str) -> BuildTestOutcomeReasonCode:
    if value == "synthesized_parameter_binding_ambiguous":
        return "synthesized_parameter_binding_ambiguous"
    if value == "runtime_block_failure":
        return "runtime_block_failure"
    if value == "runtime_missing_output_dependency":
        return "runtime_missing_output_dependency"
    if value == "select_option_interaction_mismatch":
        # Select-option mismatches are author-time policy rejects, not a separate outcome class.
        return "code_safety_reject"
    return "code_safety_reject"


def _normalized_code_text(code: str) -> str:
    return "\n".join(line.rstrip() for line in textwrap.dedent(code).strip().splitlines())


def _artifact_metadata_by_label(code_artifact_metadata: object) -> dict[str, Mapping[str, object]]:
    rows: Iterable[tuple[object, object]]
    if isinstance(code_artifact_metadata, Mapping):
        rows = code_artifact_metadata.items()
    elif isinstance(code_artifact_metadata, list):
        rows = [(None, row) for row in code_artifact_metadata]
    else:
        return {}
    by_label: dict[str, Mapping[str, object]] = {}
    for fallback_label, row in rows:
        if not isinstance(row, Mapping):
            continue
        label = _safe_str(row.get("block_label")) or _safe_str(fallback_label)
        if label:
            by_label[label] = row
    return by_label


def _artifact_output_metadata_signature(artifact: Mapping[str, object] | None) -> dict[str, object]:
    if artifact is None:
        return {}
    return {
        "claimed_outcomes": _output_rows_signature(artifact.get("claimed_outcomes")),
        "terminal_verifier_expectations": _output_rows_signature(artifact.get("terminal_verifier_expectations")),
    }


def _output_rows_signature(value: object) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for row in _mapping_list(value):
        rows.append(
            {
                "goal_value_paths": _string_list(row.get("goal_value_paths")),
                "extraction_schema_paths": _extraction_schema_paths(row.get("extraction_schema")),
            }
        )
    return rows


def _extraction_schema_paths(value: object) -> list[str]:
    schema: object = value
    if isinstance(value, str):
        try:
            schema = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(schema, Mapping):
        return []
    paths: list[str] = []
    _collect_schema_paths(schema, prefix="", paths=paths)
    return sorted(dict.fromkeys(paths))


def _collect_schema_paths(schema: Mapping[str, object], *, prefix: str, paths: list[str]) -> None:
    schema_type = _safe_str(schema.get("type"))
    if prefix:
        paths.append(f"{prefix}:{schema_type or 'unknown'}")
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for key, child in sorted(properties.items(), key=lambda item: str(item[0])):
            if isinstance(child, Mapping):
                child_prefix = f"{prefix}.{key}" if prefix else str(key)
                _collect_schema_paths(child, prefix=child_prefix, paths=paths)
    items = schema.get("items")
    if isinstance(items, Mapping):
        _collect_schema_paths(items, prefix=f"{prefix}[]" if prefix else "[]", paths=paths)


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted(dict.fromkeys(item for item in value if isinstance(item, str)))


def _bounded_text(value: object, max_chars: int = _TEXT_MAX) -> str:
    if not isinstance(value, str):
        return ""
    text = redact_raw_secrets_for_prompt(" ".join(value.split()))
    return text[:max_chars]


def redacted_terminal_text(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    redacted = redact_raw_secrets_for_prompt(scrub_all_registered_from_text(value))
    return redacted or None


def _recorded_output_field_text(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, separators=(",", ":"))
    return (redacted_terminal_text(text) or "")[:_TEXT_MAX]


def scrubbed_slice(text: str, limit: int) -> str:
    """`text` bounded to `limit`, with registered secrets taken out before the bound can cut one.

    A registered value is matched whole, so cutting one leaves a prefix that no later pass knows to
    redact. The scrub runs whatever the length, because a value that fits here can still be cut once
    it is escaped: one accented character renders as six.
    """
    return scrub_all_registered_from_text(text)[:limit]


def _retained_rows(executed: list[_ExecutedRow]) -> tuple[list[_ExecutedRow], int]:
    """The run's first rows and its last, in run order, with the count dropped between them.

    A long run keeps both ends because that is where the answer is: the step that was to establish
    the session runs early and the step that failed runs last. Nothing here reads a row to decide
    which is which; the position is the whole rule.
    """
    if len(executed) <= _RECORDED_BLOCK_OUTCOME_FACT_LIMIT:
        return executed, 0
    tail = _RECORDED_BLOCK_OUTCOME_FACT_LIMIT - _RECORDED_BLOCK_OUTCOME_HEAD_ROWS
    retained = executed[:_RECORDED_BLOCK_OUTCOME_HEAD_ROWS] + executed[-tail:]
    return retained, len(executed) - _RECORDED_BLOCK_OUTCOME_FACT_LIMIT


def _disambiguated(key: str, taken: Mapping[str, object]) -> str:
    """A key that scrubbing or bounding made identical to one already used, numbered so both survive."""
    if key not in taken:
        return key
    suffix = 2
    while f"{key} ({suffix})" in taken:
        suffix += 1
    return f"{key} ({suffix})"


def _recorded_block_outcome_facts(
    blocks: Sequence[Mapping[str, object]],
) -> tuple[list[RecordedBlockOutcomeFact], int]:
    """Project each executed row's recorded output without reading its keys. Nothing here
    interprets what a field means, so a row whose recorded output happens to describe a page the
    step never got past reaches the model as the row's own words rather than as a verdict.
    """
    executed: list[_ExecutedRow] = []
    for block in blocks:
        label = redacted_terminal_text(_safe_str(block.get("label")))
        status = _safe_str(block.get("status"))
        if not label or status not in _EXECUTED_BLOCK_STATUSES:
            continue
        executed.append((label, status, block))
    facts: list[RecordedBlockOutcomeFact] = []
    retained, rows_omitted = _retained_rows(executed)
    for label, status, block in retained:
        output = block.get("output")
        fields: dict[str, str] = {}
        output_text = ""
        fields_omitted = 0
        if isinstance(output, Mapping):
            fields_omitted = max(0, len(output) - _RECORDED_BLOCK_OUTCOME_FIELD_LIMIT)
            for key, value in islice(output.items(), _RECORDED_BLOCK_OUTCOME_FIELD_LIMIT):
                # A key is as free-form as a value, so it gets both passes its value gets before it is
                # bounded — a generic secret shape cut at 96 characters is no longer a shape — and two keys
                # that come out alike keep both rows rather than one replacing the other.
                screened_key = _bounded_ref(redacted_terminal_text(str(key)) or "")
                fields[_disambiguated(screened_key, fields)] = _recorded_output_field_text(value)
        elif output is not None:
            output_text = _recorded_output_field_text(output)
        facts.append(
            RecordedBlockOutcomeFact(
                label=label,
                status=status,
                output_recorded=output is not None,
                output_fields=fields,
                output_text=output_text,
                fields_omitted=fields_omitted,
            )
        )
    return facts, rows_omitted


def _bounded_ref(value: object, max_chars: int = _REF_TEXT_MAX) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:max_chars]


def _safe_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _dict(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _block_dicts(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _block_associations(
    blocks: Sequence[Mapping[str, object]],
    block_associations_by_label: Mapping[str, str] | None,
    statuses: frozenset[str],
) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            association
            for block in blocks
            if _safe_str(block.get("status")) in statuses
            if (association := (block_associations_by_label or {}).get(_safe_str(block.get("label"))))
        )
    )


def recovered_agent_step_child_ids(blocks: Sequence[Mapping[str, object]]) -> set[str]:
    """Failed rows whose parent is a completed agent_step row in the same result: the agent ran past them."""
    completed_agent_step_ids = {
        block_id
        for block in blocks
        if _safe_str(block.get("block_type")).upper() == BlockType.AGENT_STEP.name
        and _safe_str(block.get("status")).lower() in _COMPLETED_BLOCK_STATUSES
        and (block_id := _safe_str(block.get("workflow_run_block_id")))
    }
    return {
        block_id
        for block in blocks
        if _safe_str(block.get("status")).lower() in _FAILED_BLOCK_STATUSES
        and _safe_str(block.get("parent_workflow_run_block_id")) in completed_agent_step_ids
        and (block_id := _safe_str(block.get("workflow_run_block_id")))
    }


def undeclared_browser_stage_codes(block: Mapping[str, object]) -> list[str]:
    """Skyvern's own "Code block never got its browser" codes on a row, unless the block's code declared it."""
    declared = _dict(block.get("output")).get("declared_error_code")
    return [
        code
        for code in _string_list(block.get("error_codes"))
        if code in CODE_BLOCK_BROWSER_STAGE_ERROR_CODES and code != declared
    ]


def newest_failed_block(blocks: Sequence[Mapping[str, object]]) -> Mapping[str, object] | None:
    """``data["blocks"]`` is chronological, so the run's newest failure is the last match: the
    failed operation must name the failure the run stopped on, not an earlier survivable one."""
    recovered_ids = recovered_agent_step_child_ids(blocks)
    for block in reversed(blocks):
        if (
            _safe_str(block.get("status")).lower() in _FAILED_BLOCK_STATUSES
            and _safe_str(block.get("workflow_run_block_id")) not in recovered_ids
        ):
            return block
    return None


def _referenced_unbound_input_keys(
    result: Mapping[str, object],
    failed_block: Mapping[str, object] | None,
    unbound_required_parameter_keys: Sequence[str],
    block_parameter_keys: Mapping[str, Sequence[str]],
    blank_login_credential_input_keys: Sequence[str],
) -> list[str]:
    if bool(result.get("ok")) is not False:
        return []
    if failed_block is None:
        data = _dict(result.get("data"))
        # Login credentials resolve at run-context init, which fails before any block runs or a watchdog acts.
        if data.get("blocks") == [] and data.get("control_signal") is None:
            return list(dict.fromkeys(blank_login_credential_input_keys))
        return []
    label = _safe_str(failed_block.get("label"))
    referenced = block_parameter_keys.get(label) if label else None
    if not referenced:
        return []
    referenced_set = set(referenced)
    return [key for key in dict.fromkeys(unbound_required_parameter_keys) if key in referenced_set]


def _runtime_failure_identity(
    failed_block: Mapping[str, object] | None, runtime_failure_class: str | None = None
) -> str:
    if failed_block is None:
        return ""
    return _locator_wait_failure_identity(failed_block) or _code_execution_failure_identity(
        failed_block, runtime_failure_class
    )


def _is_code_block_failure(failed_block: Mapping[str, object] | None) -> bool:
    """A native block's failure is the agent's run, not authored code, and has no code signature."""
    return failed_block is not None and _safe_str(failed_block.get("block_type")).upper() == BlockType.CODE.name


def _runner_authored_reason(failure_reason: str) -> str:
    """The part of a runner failure reason this repository wrote, without the exception's own words.

    ``codeblock/workflow.py::_with_failure_detail`` builds the reason as a fixed phrase, optionally
    ``at line N``, then ``": "`` and the raised exception's message. Only the part before that
    delimiter is ours; the message after it is authored by the failing code, so a value it quotes
    would otherwise decide whether two runs count as the same failure.
    """
    return failure_reason.split(": ", 1)[0].strip()


def _code_execution_failure_identity(
    failed_block: Mapping[str, object], runtime_failure_class: str | None = None
) -> str:
    """Identity of a generated-code execution failure: the runner's typed error codes plus either the
    classifier's ``runtime_failure_class`` or, absent one, the runner's own account of the raise."""
    if not _is_code_block_failure(failed_block):
        return ""
    error_codes = _clean_list(_string_list(failed_block.get("error_codes")))
    if (
        not error_codes
        or any(code in _NOT_AUTHORED_CODE_ERROR_CODES for code in error_codes)
        or undeclared_browser_stage_codes(failed_block)
    ):
        return ""
    payload: dict[str, object] = {
        "source": "generated_code_execution",
        "error_codes": error_codes,
        "block_label": _safe_str(failed_block.get("label")),
        "block_status": _safe_str(failed_block.get("status")),
    }
    if runtime_failure_class:
        payload["failure_class"] = _bounded_ref(runtime_failure_class)
    else:
        payload["runner_reason"] = _runner_authored_reason(_safe_str(failed_block.get("failure_reason")))
    return _stable_hash(payload)


def _locator_wait_failure_identity(failed_block: Mapping[str, object]) -> str:
    failure_reason = _safe_str(failed_block.get("failure_reason"))
    if not failure_reason:
        return ""
    locator_wait_match = _PLAYWRIGHT_LOCATOR_WAIT_RE.search(failure_reason)
    if locator_wait_match is None:
        return ""
    hidden_tag_match = _PLAYWRIGHT_HIDDEN_TAG_RE.search(failure_reason)
    selector = _bounded_ref(locator_wait_match.group("selector"))
    locator_chain = _bounded_ref(locator_wait_match.group("locator_chain"))
    state = _bounded_ref(locator_wait_match.group("state").casefold())
    hidden_tag = _bounded_ref(hidden_tag_match.group("tag").casefold()) if hidden_tag_match is not None else ""
    return _stable_hash(
        {
            "source": "playwright_locator_wait",
            "selector": selector,
            "locator_chain": locator_chain,
            "state": state,
            "hidden_tag": hidden_tag,
            "block_label": _safe_str(failed_block.get("label")),
            "block_status": _safe_str(failed_block.get("status")),
        }
    )


def _clean_list(values: Sequence[str]) -> list[str]:
    return [cleaned for value in values for cleaned in [_bounded_ref(value)] if cleaned]


def _origin_ref(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    parsed = urlsplit(value)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"origin:{parsed.scheme}://{parsed.netloc}"


def _observed_page_value_excerpt(page_evidence: Mapping[str, object] | None) -> str:
    evidence = page_evidence or {}
    for key in ("visible_text_excerpt", "visible_text", "bodyText"):
        text = _safe_str(evidence.get(key))
        if text.strip():
            return " ".join(text.split())[:_VALUE_EXCERPT_MAX]
    return ""


def observed_value_extraction_scaffold_lines(observed_values: str, output_paths: Sequence[str]) -> list[str]:
    observed_values = " ".join(observed_values.split())[:_VALUE_EXCERPT_MAX]
    if not observed_values:
        return []
    paths = [path for path in dict.fromkeys(str(p).strip() for p in output_paths) if path]
    if not paths:
        return [f"observed_page_values: {observed_values}"]
    lines = [
        (
            "OBSERVED PAGE VALUES CONTRACT: author a keyed extraction over the on-screen values below and bind "
            "each required output_path to the element that showed it."
        ),
        (
            "These values were read after the last run and may already have changed. Locate each one on the page "
            "at run time; never carry an observed value into the code as a literal."
        ),
        f"observed_values: {observed_values}",
        "bind_output_paths:",
    ]
    lines.extend(f"- {path}: <observed value>" for path in paths[:8])
    return lines


def _hollow_page_shape(page_evidence: Mapping[str, object] | None) -> dict[str, object]:
    evidence = page_evidence or {}
    challenge_state = evidence.get("challenge_state")
    return {
        "page_title_present": bool(_safe_str(evidence.get("page_title"))),
        "schema_empty_page": evidence.get("schema_empty_page") is True,
        "body_has_markup": bool(_safe_str(evidence.get("body")) or _safe_str(evidence.get("html"))),
        "visible_text_present": bool(_safe_str(evidence.get("visible_text")) or _safe_str(evidence.get("bodyText"))),
        "form_count": _bounded_len(evidence.get("forms")),
        "navigation_target_count": _bounded_len(evidence.get("navigation_targets")),
        "result_container_count": _bounded_len(evidence.get("result_containers")),
        "clickable_control_count": _bounded_len(evidence.get("clickable_controls")),
        "modal_overlay_count": _bounded_len(evidence.get("modal_overlays")),
        "challenge_detected": isinstance(challenge_state, Mapping) and challenge_state.get("detected") is True,
    }


def _bounded_len(value: object) -> int:
    return len(value) if isinstance(value, list) else 0


def _page_refs_from_authoring_context(repair_context: CodeAuthoringRepairContext) -> list[str]:
    refs: list[str] = []
    if repair_context.current_origin:
        refs.append(f"origin:{_bounded_ref(repair_context.current_origin)}")
    for summary in repair_context.page_form_summaries[:3]:
        refs.append(f"form:{_bounded_ref(summary)}")
    for summary in repair_context.page_result_summaries[:_PAGE_RESULT_REF_MAX_ITEMS]:
        refs.append(f"result:{_bounded_ref(summary)}")
    for summary in repair_context.page_action_summaries[:3]:
        refs.append(f"action:{_bounded_ref(summary)}")
    return refs


def _page_evidence_refs(page_evidence: Mapping[str, object] | None) -> list[str]:
    if page_evidence is None:
        return []
    refs: list[str] = []
    origin = _origin_ref(page_evidence.get("current_url")) or _origin_ref(page_evidence.get("inspected_url"))
    if origin:
        refs.append(origin)
    refs.extend(_form_refs(page_evidence.get("forms")))
    refs.extend(_result_refs(page_evidence.get("result_containers")))
    refs.extend(_action_refs(page_evidence.get("navigation_targets")))
    return refs[:12]


def post_run_page_capture_from_result(
    data: Mapping[str, object],
    page_evidence: Mapping[str, object] | None,
) -> BuildTestPacketPageCapture | None:
    """Read only the typed post-run capture fact carried by the run result.

    A usable page packet establishes that capture reached the page. Screenshot availability is a
    separate fact, so its omission must not erase the page or action facts already retained.
    """
    raw_capture = data.get("post_run_page_capture")
    if isinstance(raw_capture, Mapping):
        try:
            return BuildTestPacketPageCapture.model_validate(raw_capture)
        except ValueError:
            return None
    if not _post_run_page_evidence_matches_result(data, page_evidence):
        return None
    assert page_evidence is not None
    omissions = page_evidence.get("visual_capture_omissions")
    if isinstance(omissions, list) and "screenshot_capture_failed" in omissions:
        return BuildTestPacketPageCapture(status="captured", omission="screenshot_capture_failed")
    return BuildTestPacketPageCapture(status="captured")


def _post_run_page_evidence_matches_result(
    data: Mapping[str, object],
    page_evidence: Mapping[str, object] | None,
) -> bool:
    """Only evidence stamped after this result's run can establish that capture succeeded."""
    workflow_run_id = _safe_str(data.get("workflow_run_id"))
    return bool(
        page_evidence is not None
        and workflow_run_id
        and page_evidence.get("observed_after_workflow_run") is True
        and page_evidence.get("workflow_run_id") == workflow_run_id
        and page_evidence_source_matches_run(
            _safe_str(page_evidence.get("source_browser_session_id")),
            _safe_str(data.get("browser_session_id")),
        )
    )


def _post_run_page_path_failure(
    page_evidence: Mapping[str, object] | None,
    workflow_run_id: str | None,
    *,
    required_target_url: str | None = None,
) -> PostRunPagePathFailure | None:
    if (
        page_evidence is None
        or not workflow_run_id
        or page_evidence.get("observed_after_workflow_run") is not True
        or page_evidence.get("workflow_run_id") != workflow_run_id
    ):
        return None
    current_url = _safe_str(page_evidence.get("current_url")) or _safe_str(page_evidence.get("inspected_url"))
    if not current_url:
        return None

    def collect_targets(kind: PostRunPagePathTargetKind, controls: object) -> list[PostRunPagePathTarget]:
        return [
            PostRunPagePathTarget(kind=kind, selector=selector)
            for control in _mapping_list(controls)
            if control.get("disabled") is not True and (selector := _safe_str(control.get("selector")).strip())
        ]

    def structural_submit_controls(
        controls: Sequence[Mapping[str, object]],
    ) -> list[Mapping[str, object]]:
        return [
            control
            for control in controls
            if control.get("disabled") is not True and _safe_str(control.get("type")).strip().casefold() == "submit"
        ]

    def structural_challenge_controls(
        controls: Sequence[Mapping[str, object]],
    ) -> list[Mapping[str, object]]:
        # Admission must never key on page text: labels are untrusted, page-controlled
        # input. Only carrier membership plus typed control structure may mint a target.
        enabled = [control for control in controls if control.get("disabled") is not True]
        toggles = [
            control
            for control in enabled
            if _safe_str(control.get("tag")).strip().casefold() == "input"
            and _safe_str(control.get("type")).strip().casefold() in {"checkbox", "radio"}
            and control.get("checked") is not True
        ]
        non_toggle_controls = [
            control
            for control in enabled
            if (
                _safe_str(control.get("tag")).strip().casefold() == "button"
                or (
                    _safe_str(control.get("tag")).strip().casefold() == "input"
                    and _safe_str(control.get("type")).strip().casefold() in {"button", "submit"}
                )
            )
        ]
        submit_controls = structural_submit_controls(non_toggle_controls)
        return [*toggles, *submit_controls]

    forms = _mapping_list(page_evidence.get("forms"))
    login_targets: list[PostRunPagePathTarget] = []
    for form in forms:
        fields = _mapping_list(form.get("fields"))
        has_password_field = any(_safe_str(field.get("type")).strip().casefold() == "password" for field in fields)
        if not has_password_field:
            continue
        login_targets.extend(
            collect_targets(
                "form_submit",
                structural_submit_controls(_mapping_list(form.get("submit_controls"))),
            )
        )

    challenge_state = page_evidence.get("challenge_state")
    challenge_targets: list[PostRunPagePathTarget] = []
    if isinstance(challenge_state, Mapping):
        gated_submit_controls = _mapping_list(challenge_state.get("gated_submit_controls"))
        challenge_targets.extend(collect_targets("challenge", gated_submit_controls))
    challenge_targets.extend(
        collect_targets(
            "challenge",
            structural_challenge_controls(
                interactive_challenge_controls(_mapping_list(page_evidence.get("challenge_controls")))
            ),
        )
    )

    navigation_targets: list[PostRunPagePathTarget] = []
    if required_target_url:
        for control in _mapping_list(page_evidence.get("navigation_targets")):
            if not _same_navigation_target_url(_safe_str(control.get("href")), required_target_url):
                continue
            navigation_targets.extend(collect_targets("navigation", [control]))

    challenge_associated = isinstance(challenge_state, Mapping) and (
        challenge_state.get("gates_submit_controls") is True or bool(challenge_targets)
    )
    if challenge_associated and challenge_targets:
        kind: PostRunPagePathKind = "challenge"
        targets = _dedupe_page_path_targets(challenge_targets)
    elif login_targets:
        kind = "login"
        targets = _dedupe_page_path_targets(login_targets)
    elif navigation_targets:
        kind = "incomplete_navigation"
        targets = _dedupe_page_path_targets(navigation_targets)
    else:
        kind = "non_page_outcome"
        targets = []
    return PostRunPagePathFailure(
        kind=kind,
        workflow_run_id=workflow_run_id,
        current_url=current_url,
        continuation_targets=targets,
        enter_allowed=kind in {"login", "challenge"}
        and any(target.kind in {"form_submit", "challenge"} for target in targets),
    )


def _dedupe_page_path_targets(
    targets: Sequence[PostRunPagePathTarget],
) -> list[PostRunPagePathTarget]:
    deduped: list[PostRunPagePathTarget] = []
    seen: set[str] = set()
    for target in targets:
        if target.selector in seen:
            continue
        seen.add(target.selector)
        deduped.append(target)
    return deduped


def _same_navigation_target_url(left: str, right: str) -> bool:
    if not left or not right:
        return False
    left_parts = urlsplit(left)
    right_parts = urlsplit(right)
    return (
        left_parts.scheme.casefold(),
        left_parts.netloc.casefold(),
        left_parts.path.rstrip("/") or "/",
        left_parts.query,
        left_parts.fragment,
    ) == (
        right_parts.scheme.casefold(),
        right_parts.netloc.casefold(),
        right_parts.path.rstrip("/") or "/",
        right_parts.query,
        right_parts.fragment,
    )


def _form_refs(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    refs: list[str] = []
    for form in value[:3]:
        if not isinstance(form, Mapping):
            continue
        for field in _mapping_list(form.get("fields"))[:3]:
            label = _bounded_ref(field.get("label"))
            selector = _bounded_ref(field.get("selector"))
            if label or selector:
                refs.append(f"form:{' '.join(item for item in (label, selector) if item)}")
        for control in _mapping_list(form.get("submit_controls"))[:2]:
            text = _bounded_ref(control.get("text"))
            selector = _bounded_ref(control.get("selector"))
            if text or selector:
                refs.append(f"submit:{' '.join(item for item in (text, selector) if item)}")
    return refs


def _result_refs(value: object) -> list[str]:
    refs: list[str] = []
    for container in _mapping_list(value)[:4]:
        selector = _bounded_ref(container.get("selector")) or "unknown"
        row_count = container.get("row_count")
        row_text = str(row_count) if isinstance(row_count, int) else "unknown"
        refs.append(f"result:{selector} rows={row_text}")
    return refs


def _action_refs(value: object) -> list[str]:
    refs: list[str] = []
    for action in _mapping_list(value)[:4]:
        text = _bounded_ref(action.get("text"))
        selector = _bounded_ref(action.get("selector"))
        if text or selector:
            refs.append(f"action:{' '.join(item for item in (text, selector) if item)}")
    return refs


def _mapping_list(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _run_outcome_reason_code(recorded_run_outcome: RecordedRunOutcome) -> BuildTestOutcomeReasonCode:
    reason_code = recorded_run_outcome.reason_code
    if reason_code in {
        "outcome_not_demonstrated",
        "no_meaningful_output",
        "blocker_reported",
        *_TERMINAL_CHALLENGE_REASON_CODES,
    }:
        return reason_code
    if recorded_run_outcome.verdict == "demonstrated":
        return "verified_success"
    if recorded_run_outcome.verdict == "not_evaluated":
        return "run_completed_unevaluated"
    return "failed_run"


def _completion_verification_identity(completion_verification: CompletionVerificationResult | None) -> str:
    if completion_verification is None or completion_verification.status != "evaluated":
        return ""
    verdict_payload = [
        {
            "criterion_id": verdict.criterion_id,
            "state": verdict.state,
            "reason_code": verdict.reason_code,
            "output_path": verdict.output_path,
            "grounding_mode": verdict.grounding_mode,
            "expected_output_shape": verdict.expected_output_shape,
            "has_exact_value": verdict.has_exact_value,
        }
        for verdict in completion_verification.verdicts
    ]
    payload = {
        "criterion_ids": sorted(completion_verification.criterion_ids),
        "verdicts": verdict_payload,
        "no_gradeable_run_plane": completion_verification.no_gradeable_run_plane,
        "structural_unfired_criterion_ids": sorted(completion_verification.structural_unfired_criterion_ids),
    }
    return "completion:" + _stable_hash(payload)


def _missing_requested_output_facts(
    completion_verification: CompletionVerificationResult | None,
    blocks: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    if completion_verification is None or completion_verification.status != "evaluated":
        return []
    empty_output_block_labels = _empty_output_block_labels(blocks)
    facts: list[dict[str, object]] = []
    for verdict in completion_verification.verdicts:
        if verdict.satisfied or not verdict.output_path:
            continue
        if _has_presence_only_output_evidence(verdict):
            continue
        output_path = _bounded_ref(verdict.output_path)
        output_root = _output_path_root(output_path)
        if not output_root:
            continue
        fact: dict[str, object] = {
            "criterion_id": _bounded_ref(verdict.criterion_id),
            "output_path": output_path,
            "output_root": output_root,
            "reason_code": _bounded_ref(verdict.reason_code),
            "value_status": _output_path_value_status(blocks, output_path, verdict),
        }
        if verdict.grounding_mode:
            fact["grounding_mode"] = verdict.grounding_mode
        if verdict.expected_output_shape:
            fact["expected_output_shape"] = _bounded_ref(verdict.expected_output_shape)
        if empty_output_block_labels:
            fact["empty_output_block_labels"] = empty_output_block_labels
        partial_labels = _partial_output_block_labels(blocks, output_root)
        if partial_labels:
            fact["partial_output_block_labels"] = partial_labels
        facts.append(fact)
    return sorted(facts, key=lambda item: str(item.get("output_path") or ""))


def _typed_requested_output_omission_facts(
    requested_outputs: Sequence[BuildTestPacketRequestedOutput],
    registered_outputs: Sequence[_RegisteredOutputParameterValue],
    workflow_run_id: str,
) -> list[dict[str, object]]:
    if not workflow_run_id:
        return []
    registered_values_by_id: dict[str, list[JsonValue]] = {}
    registered_values_by_key: dict[str, list[JsonValue]] = {}
    for output in registered_outputs:
        if output.workflow_run_id != workflow_run_id:
            continue
        if output.output_parameter_id:
            registered_values_by_id.setdefault(output.output_parameter_id, []).append(output.value)
        if output.output_parameter_key:
            registered_values_by_key.setdefault(output.output_parameter_key, []).append(output.value)
    facts: list[dict[str, object]] = []
    for requested in requested_outputs:
        if requested.workflow_run_id != workflow_run_id:
            continue
        output_parameter_id = requested.output_parameter_id
        output_parameter_key = requested.output_parameter_key
        # Persisting a run snapshot regenerates output-parameter ids. The semantic key remains
        # stable across the in-memory draft and the run-pinned definition, so prefer it and retain
        # the id lookup for older payloads that did not carry a key.
        registered_values = registered_values_by_key.get(output_parameter_key)
        if registered_values is None:
            registered_values = registered_values_by_id.get(output_parameter_id)
        if registered_values is None:
            reason_code, value_status = "registered_output_missing", "not_registered"
        elif all(value is None for value in registered_values):
            # A retained row proves the block ran, not that it produced what was asked for.
            # Only a null retained value reads as absent: an empty collection is a value the
            # code returned, and whether it is the right answer is the model's call, not this one.
            reason_code, value_status = "registered_output_null", "null_registered_value"
        else:
            continue
        fact: dict[str, object] = {
            "output_path": f"output.{_bounded_ref(output_parameter_key)}",
            "output_root": _bounded_ref(output_parameter_key),
            "output_parameter_id": _bounded_ref(output_parameter_id),
            "reason_code": reason_code,
            "value_status": value_status,
        }
        block_label = requested.block_label
        if block_label:
            fact["block_label"] = _bounded_ref(block_label)
        facts.append(fact)
    return sorted(facts, key=lambda item: str(item["output_path"]))


def _declared_path_returned_empty_scalar(
    blocks: Sequence[Mapping[str, object]],
    output_path: str,
    block_label: str,
) -> bool:
    """True when every value this path yielded is a blank string, which is the run reaching the page
    and reading nothing, unlike a null (nothing produced) or an empty collection (a real value).
    An unlabelled omission cannot be attributed to one block, so it stays the absent reading rather
    than borrowing a sibling's blank value."""
    if not block_label:
        return False
    returned: list[object] = []
    for block in blocks:
        if _bounded_ref(block.get("label")) != block_label:
            continue
        extracted = block.get("extracted_data")
        if extracted is None:
            continue
        value, present = _value_at_output_path(extracted, output_path)
        if not present or value is None:
            continue
        if "[]" in output_path and isinstance(value, list):
            returned.extend(value)
        else:
            returned.append(value)
    return bool(returned) and all(isinstance(value, str) and not value.strip() for value in returned)


def _declared_goal_path_omission_facts(
    declared_goal_path_omissions: Sequence[Mapping[str, object]],
    workflow_run_id: str,
    blocks: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Same-run declared goal-value paths the completed run retained no value for."""
    if not workflow_run_id:
        return []
    facts: list[dict[str, object]] = []
    for omission in declared_goal_path_omissions:
        # The declared path is bounded at the prose ceiling, not the shorter identifier one: the
        # repair prompt tells the model to copy it verbatim, so a clipped path names nothing that
        # exists and costs a repair round. Declared metadata paths carry no length limit of their own.
        output_path = _bounded_text(omission.get("output_path"))
        if not output_path:
            continue
        block_label = _bounded_ref(omission.get("block_label"))
        empty = _declared_path_returned_empty_scalar(blocks, output_path, block_label)
        fact: dict[str, object] = {
            "output_path": output_path,
            "reason_code": "declared_goal_path_empty" if empty else "declared_goal_path_absent",
            "value_status": "empty_typed_value" if empty else "no_typed_value",
        }
        # A top-level array path such as ``[].number`` has no root to group under. The root is
        # diagnostic grouping only, so its absence must not withhold the path itself.
        output_root = _output_path_root(output_path)
        if output_root:
            fact["output_root"] = output_root
        if block_label:
            fact["block_label"] = block_label
        facts.append(fact)
    return sorted(facts, key=lambda item: str(item["output_path"]))


def _merge_missing_requested_output_facts(
    *fact_groups: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    # Two blocks can declare and omit the same path, so the owning label is part of the identity;
    # a fact with no label keys as before, which keeps cross-source dedup on the path alone.
    merged: dict[tuple[str, str], dict[str, object]] = {}
    for fact in (fact for group in fact_groups for fact in group):
        output_path = fact.get("output_path")
        if isinstance(output_path, str) and output_path:
            block_label = fact.get("block_label")
            key = (output_path, block_label if isinstance(block_label, str) else "")
            merged.setdefault(key, dict(fact))
    return [merged[key] for key in sorted(merged)]


def _typed_omission_identity(facts: Sequence[Mapping[str, object]]) -> str:
    return "typed_output_omission:" + _stable_hash(list(facts)) if facts else ""


def _runtime_output_repair_facts(
    completion_verification: CompletionVerificationResult | None,
    blocks: Sequence[Mapping[str, object]],
    registered_output_parameter_payloads: Sequence[Mapping[str, object]],
    workflow_run_id: str,
) -> list[dict[str, object]]:
    if completion_verification is None or completion_verification.status != "evaluated" or not workflow_run_id:
        return []
    facts: list[dict[str, object]] = []
    for verdict in completion_verification.verdicts:
        if not verdict.output_path:
            continue
        output_path = _bounded_ref(verdict.output_path)
        if not _output_path_has_child(output_path):
            continue
        output_root = _output_path_root(output_path)
        if not output_root:
            continue
        values, evidence_refs, block_labels = _runtime_output_values_for_path(
            blocks,
            registered_output_parameter_payloads,
            workflow_run_id,
            output_path,
        )
        owner_labels = _runtime_output_owner_labels(blocks, block_labels, verdict)
        if verdict.satisfied:
            if not owner_labels:
                continue
            value_status = "satisfied"
        else:
            value_status = _runtime_output_value_status(values, verdict)
        fact: dict[str, object] = {
            "workflow_run_id": _bounded_ref(workflow_run_id),
            "output_path": output_path,
            "output_root": output_root,
            "criterion_id": _bounded_ref(verdict.criterion_id),
            "reason_code": _bounded_ref(verdict.reason_code),
            "value_status": value_status,
        }
        if verdict.satisfied or len(owner_labels) > 1:
            fact["owner_labels"] = owner_labels
        if len(owner_labels) == 1:
            fact["block_label"] = owner_labels[0]
        if verdict.grounding_mode:
            fact["grounding_mode"] = verdict.grounding_mode
        if verdict.expected_output_shape:
            fact["expected_output_shape"] = _bounded_ref(verdict.expected_output_shape)
        if evidence_refs:
            fact["evidence_refs"] = evidence_refs
        facts.append(fact)
    return sorted(facts, key=lambda item: str(item.get("output_path") or ""))


def _has_presence_only_output_evidence(verdict: CriterionVerdict) -> bool:
    return (
        verdict.reason_code == "structurally_abstained"
        and verdict.grounding_mode == "missing"
        and isinstance(verdict.evidence_ref, str)
        and bool(verdict.evidence_ref.strip())
    )


def _output_path_root(output_path: str) -> str:
    return _bounded_ref(output_path.split(".", 1)[0].split("[", 1)[0])


def _output_path_has_child(output_path: str) -> bool:
    return "." in output_path or "[]" in output_path


def _output_path_value_status(
    blocks: Sequence[Mapping[str, object]],
    output_path: str,
    verdict: object,
) -> str:
    values: list[object] = []
    for block in blocks:
        extracted = block.get("extracted_data")
        if extracted is None:
            continue
        value, present = _value_at_output_path(extracted, output_path)
        if present:
            values.append(value)
    if not values:
        return "no_typed_value"
    if all(_is_empty_output_value(value) for value in values):
        return "empty_typed_value"
    grounding_mode = getattr(verdict, "grounding_mode", None)
    has_exact_value = getattr(verdict, "has_exact_value", False)
    if grounding_mode in {"shape", "judgment_boolean"} and not has_exact_value:
        return "presence_only_evidence"
    return "typed_value_unverified"


def _runtime_output_values_for_path(
    blocks: Sequence[Mapping[str, object]],
    registered_output_parameter_payloads: Sequence[Mapping[str, object]],
    workflow_run_id: str,
    output_path: str,
) -> tuple[list[object], list[str], list[str]]:
    values: list[object] = []
    evidence_refs: list[str] = []
    block_labels: list[str] = []
    current_labels = {label for block in blocks for label in [_bounded_ref(block.get("label"))] if label}
    for item in registered_output_parameter_payloads:
        item_run_id = _safe_str(item.get("workflow_run_id"))
        if item_run_id != workflow_run_id:
            continue
        value, present = _registered_output_value_for_path(item, output_path)
        if not present:
            continue
        values.append(value)
        label = _registered_output_owner_label(item, current_labels)
        key = _bounded_ref(item.get("output_parameter_key"))
        if label:
            block_labels.append(label)
        if label or key:
            evidence_refs.append(f"registered_output:{label or 'unknown'}:{key or output_path}")
    for block in blocks:
        extracted = block.get("extracted_data")
        if extracted is None:
            continue
        value, present = _value_at_output_path(extracted, output_path)
        if not present:
            continue
        values.append(value)
        label = _bounded_ref(block.get("label"))
        if label:
            block_labels.append(label)
            evidence_refs.append(f"output:{label}")
    return values, list(dict.fromkeys(evidence_refs)), sorted(dict.fromkeys(block_labels))


def _registered_output_owner_label(item: Mapping[str, object], current_labels: set[str]) -> str:
    label = _bounded_ref(item.get("block_label"))
    if label in current_labels:
        return label
    return ""


def _runtime_output_owner_labels(
    blocks: Sequence[Mapping[str, object]],
    block_labels: Sequence[str],
    verdict: CriterionVerdict,
) -> list[str]:
    if not verdict.satisfied and verdict.requested_output_evidence_source == "independent_run_evidence":
        return []
    current_labels = {label for block in blocks for label in [_bounded_ref(block.get("label"))] if label}
    labels = {label for label in block_labels if label in current_labels}
    evidence_label = _block_output_evidence_ref_label(verdict.evidence_ref)
    if evidence_label in current_labels:
        labels.add(evidence_label)
    return sorted(labels)


def _block_output_evidence_ref_label(evidence_ref: str | None) -> str:
    if not evidence_ref or not evidence_ref.startswith("block_outputs:"):
        return ""
    return _bounded_ref(evidence_ref.removeprefix("block_outputs:").split(".", 1)[0])


def registered_output_payload_binds_output_path(
    payloads: Sequence[Mapping[str, object]],
    output_path: str,
) -> bool:
    for item in payloads:
        value, present = _registered_output_value_for_path(item, output_path)
        if present and not _is_empty_output_value(value):
            return True
    return False


def _registered_output_value_for_path(item: Mapping[str, object], output_path: str) -> tuple[object | None, bool]:
    value = without_non_completed_envelopes(item.get("value"))
    key = _safe_str(item.get("output_parameter_key"))
    if key == output_path:
        return value, True
    if output_path.startswith("output.") and key == output_path.split(".", 1)[1]:
        return value, True
    if isinstance(value, Mapping):
        if output_path.startswith("output."):
            unwrapped_value, unwrapped_present = _value_at_output_path(value, output_path.split(".", 1)[1])
            if unwrapped_present:
                return unwrapped_value, True
        return _value_at_output_path(value, output_path)
    return None, False


def _runtime_output_value_status(values: Sequence[object], verdict: CriterionVerdict) -> str:
    if values:
        if any(value is None for value in values):
            return "null"
        expected_shape = (verdict.expected_output_shape or "").casefold()
        if expected_shape in {"string", "str"} and any(not isinstance(value, str) for value in values):
            return "type_mismatch"
        if expected_shape in {"array", "list"} and any(not isinstance(value, list) for value in values):
            return "shape_mismatch"
        if expected_shape in {"object", "dict"} and any(not isinstance(value, Mapping) for value in values):
            return "shape_mismatch"
        return "no_typed_value" if not verdict.has_exact_value else "type_mismatch"
    if verdict.reason_code == "structurally_abstained":
        return "structural_abstained"
    return "no_typed_value"


def _value_at_output_path(value: object, output_path: str) -> tuple[object | None, bool]:
    current = without_non_completed_envelopes(value)
    for segment in [part for part in re.split(r"\.|\[\]", output_path) if part]:
        if isinstance(current, Mapping):
            if segment not in current:
                return None, False
            current = current[segment]
            continue
        if isinstance(current, list):
            found_values = [item.get(segment) for item in current if isinstance(item, Mapping) and segment in item]
            if not found_values:
                return None, False
            current = found_values
            continue
        return None, False
    return current, True


def _is_empty_output_value(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _empty_output_block_labels(blocks: Sequence[Mapping[str, object]]) -> list[str]:
    labels: list[str] = []
    for block in blocks:
        extracted = block.get("extracted_data")
        if extracted is None:
            continue
        if _is_empty_output_value(extracted):
            label = _bounded_ref(block.get("label"))
            if label:
                labels.append(label)
    return labels


def _partial_output_block_labels(blocks: Sequence[Mapping[str, object]], output_root: str) -> list[str]:
    labels: list[str] = []
    for block in blocks:
        extracted = block.get("extracted_data")
        if not isinstance(extracted, Mapping) or output_root in extracted or not extracted:
            continue
        label = _bounded_ref(block.get("label"))
        if label:
            labels.append(label)
    return labels


def _failure_category_refs(value: object) -> list[str]:
    refs: list[str] = []
    for entry in _mapping_list(value):
        category = _bounded_ref(entry.get("category"))
        reason = _bounded_ref(entry.get("reason_code"))
        if category or reason:
            refs.append(":".join(part for part in (category, reason) if part))
    return refs


def _output_evidence_refs(blocks: Sequence[Mapping[str, object]]) -> list[str]:
    refs: list[str] = []
    for block in blocks[:8]:
        extracted = block.get("extracted_data")
        if extracted is None:
            continue
        refs.append("output:" + _stable_hash(_value_shape(extracted)))
    return refs


def _value_shape(value: object, *, depth: int = 0) -> object:
    if depth > 6:
        return "max_depth"
    if isinstance(value, Mapping):
        return {
            str(key): _value_shape(item, depth=depth + 1)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, list):
        return {
            "type": "list",
            "length": len(value),
            "items": [_value_shape(item, depth=depth + 1) for item in value[:3]],
        }
    if isinstance(value, bool):
        return {"type": "bool", "value": value}
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"type": type(value).__name__, "zero": value == 0}
    if isinstance(value, str):
        return {"type": "str", "empty": value == ""}
    if value is None:
        return "none"
    return type(value).__name__
