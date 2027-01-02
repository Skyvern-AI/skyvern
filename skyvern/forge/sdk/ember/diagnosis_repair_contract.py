from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from skyvern.forge.sdk.ember.build_test_outcome import (
    ACTION_TRACE_PER_TASK_LIMIT,
    SOLVER_ATTEMPT_KEY,
    SOLVER_RESULTS,
    ChallengeEffects,
    Lever,
    SolverFacts,
    SolverReceipt,
    failed_block_bound_credential_ids,
    governing_solver_receipt,
    recovered_agent_step_child_ids,
    solver_receipt,
)
from skyvern.forge.sdk.ember.build_test_outside_cancel import outside_cancel_from_result
from skyvern.forge.sdk.ember.challenge_evidence import (
    ANTI_BOT_CHALLENGE_ALIAS_CATEGORIES,
    carrier_backed_anti_bot_categories,
    stamped_challenge_frame_hosts,
    typed_challenge_kind,
)
from skyvern.forge.sdk.ember.completion_verification import CompletionVerificationResult
from skyvern.forge.sdk.ember.composition_evidence import interactive_challenge_controls
from skyvern.forge.sdk.ember.context import CodeAuthoringRepairContext
from skyvern.forge.sdk.ember.failure_tracking import (
    RepairRootCauseIdentity,
    compute_repair_root_cause_signature,
)
from skyvern.forge.sdk.ember.request_policy import redact_raw_secrets_for_prompt
from skyvern.forge.sdk.ember.run_outcome import trusted_terminal_challenge_category_name
from skyvern.forge.sdk.ember.runtime import AgentContext
from skyvern.forge.sdk.ember.runtime_authoring_repair import (
    post_run_inspection_cleanly_matches,
    run_challenge_is_runtime_clearable,
    run_id_from_result_data,
    same_run_typed_challenge_kind,
)
from skyvern.forge.sdk.ember.workflow_credential_utils import URL_CANDIDATE_RE, url_origin
from skyvern.schemas.proxy_location import GeoTarget, ProxyLocationInput
from skyvern.schemas.workflows import BlockType
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import ActionStatus

if TYPE_CHECKING:
    from skyvern.forge.sdk.ember.context import EmberContext

_TEXT_MAX = 240
_SUMMARY_MAX = 180
_MAX_ITEMS = 20
# Slots inside _MAX_ITEMS held for failures that precede the newest rows, so a long run that failed
# early still names it without the row list growing with the failure count.
_EARLY_FAILURE_MAX_ITEMS = 5
_FAILED_STATUSES = {"failed", "terminated", "canceled", "timed_out"}
_PRE_RUN_CREDENTIAL_FAILURE_CATEGORIES = {"CREDENTIAL_ERROR", "PARAMETER_BINDING_ERROR"}
_REPAIRABLE_RUNTIME_CATEGORIES = {"AUTH_FAILURE"}
_AUTHORING_REPAIR_SIGNATURE_VERSION = "authoring_repair_context:v1"
_AUTHORING_REPAIR_CATEGORY = "CODE_AUTHORING_REPAIR"
_SOLVER_FAILURE_MAX = 200


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DiagnosisFailureType(StrEnum):
    NO_FAILURE = "no_failure"
    FAILED_RUN = "failed_run"
    SUSPICIOUS_SUCCESS = "suspicious_success"
    TERMINAL_CHALLENGE_BLOCKER = "terminal_challenge_blocker"
    MISSING_CREDENTIAL_OR_INIT = "missing_credential_or_init"
    REPAIRABLE_BLOCK_FAILURE = "repairable_block_failure"
    UNRECOVERABLE_TOOL_ERROR = "unrecoverable_tool_error"
    RUN_CANCELED = "run_canceled"
    UNKNOWN = "unknown"


class RepairNextAction(StrEnum):
    REPAIR = "repair"
    ASK = "ask"
    STOP = "stop"
    ESCALATE = "escalate"
    NO_CHANGE = "no_change"


class DiagnosisInput(StrictModel):
    user_goal: str = ""
    source_tool: str
    workflow_updated: bool = False
    workflow_run_id: str | None = None
    run_status: str | None = None
    requested_block_labels: list[str] = Field(default_factory=list)
    executed_block_labels: list[str] = Field(default_factory=list)
    frontier_start_label: str | None = None
    failed_block_labels: list[str] = Field(default_factory=list)
    failure_categories: list[str] = Field(default_factory=list)
    browser_page_state: dict[str, Any] = Field(default_factory=dict)


class DiagnosisResult(StrictModel):
    suspected_failure_type: DiagnosisFailureType = DiagnosisFailureType.UNKNOWN
    root_cause_summary: str = ""
    root_cause_identity: RepairRootCauseIdentity = Field(default_factory=RepairRootCauseIdentity)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence_references: list[str] = Field(default_factory=list)
    missing_context: list[str] = Field(default_factory=list)


class RepairDecision(StrictModel):
    next_action: RepairNextAction = RepairNextAction.NO_CHANGE
    target_blocks: list[str] = Field(default_factory=list)
    proposed_change_summary: str = ""
    required_authority: list[str] = Field(default_factory=list)
    completion_check: str = ""


class VerificationResult(StrictModel):
    run_status: str | None = None
    user_goal_satisfied: bool | None = None
    completion_contract_satisfied: bool | None = None
    remaining_blocker: str | None = None


class DiagnosisRepairContract(StrictModel):
    diagnosis_input: DiagnosisInput
    diagnosis_result: DiagnosisResult
    repair_decision: RepairDecision
    verification_result: VerificationResult
    challenge: ChallengeEffects | None = None
    levers: list[Lever] = Field(default_factory=list)

    def to_trace_data(self) -> dict[str, Any]:
        identity = self.diagnosis_result.root_cause_identity
        return {
            "failure_type": self.diagnosis_result.suspected_failure_type.value,
            "root_cause_signature": identity.root_cause_signature,
            "root_cause_primary_category": identity.primary_category,
            "root_cause_categories": list(identity.failure_categories),
            "root_cause_error_class": identity.error_class,
            "root_cause_selector_kind": identity.selector_kind,
            "root_cause_selector": identity.selector,
            "next_action": self.repair_decision.next_action.value,
            "confidence": self.diagnosis_result.confidence,
            "source_tool": self.diagnosis_input.source_tool,
            "workflow_updated": self.diagnosis_input.workflow_updated,
            "run_status": self.verification_result.run_status,
            "failed_block_count": len(self.diagnosis_input.failed_block_labels),
            "failure_categories": list(self.diagnosis_input.failure_categories),
            "target_block_count": len(self.repair_decision.target_blocks),
            "missing_context": list(self.diagnosis_result.missing_context),
            "user_goal_satisfied": self.verification_result.user_goal_satisfied,
            "completion_contract_satisfied": self.verification_result.completion_contract_satisfied,
            "challenge_solver_result": self.challenge.solver_result if self.challenge else None,
            "challenge_basis": self.challenge.basis if self.challenge else None,
            "levers": [lever.mechanism for lever in self.levers],
        }


def build_diagnosis_repair_contract(
    *,
    source_tool: str,
    result: dict[str, Any],
    ctx: EmberContext,
    workflow_updated: bool = False,
    executed_workflow_yaml: str | None = None,
    executed_parameter_values: Mapping[str, object] | None = None,
) -> DiagnosisRepairContract:
    data = _dict(result.get("data")) if isinstance(result, dict) else {}
    raw_blocks = data.get("blocks")
    # Rows arrive chronologically, so the cap keeps the tail: the failing block the run stopped on
    # has to survive it.
    blocks: list[Any] = _capped_blocks(raw_blocks) if isinstance(raw_blocks, list) else []

    run_ok = bool(result.get("ok", False))
    suspicious = run_ok and ctx.last_test_suspicious_success
    raw_rows: list[Any] = raw_blocks if isinstance(raw_blocks, list) else []
    recovered_ids = recovered_agent_step_child_ids([block for block in raw_rows if isinstance(block, dict)])
    unrecovered_blocks = _capped_blocks(
        [
            block
            for block in raw_rows
            if not isinstance(block, dict) or block.get("workflow_run_block_id") not in recovered_ids
        ]
    )
    run_canceled_outside_chat = outside_cancel_from_result(result) is not None
    failed_blocks = [] if run_canceled_outside_chat else _failed_block_labels(unrecovered_blocks)
    carrier_categories = carrier_backed_anti_bot_categories(data.get("failure_categories"))
    categories = _failure_categories(carrier_categories)
    terminal_challenge_categories = _trusted_terminal_challenge_categories(carrier_categories)
    run_status = _safe_str(data.get("overall_status"))
    workflow_run_id = _safe_str(data.get("workflow_run_id"))
    summary = _failure_summary(result, data, unrecovered_blocks)
    repair_context = _current_code_authoring_repair_context(data)
    bound_credential_ids = (
        failed_block_bound_credential_ids(executed_workflow_yaml or ctx.workflow_yaml, data, executed_parameter_values)
        if failed_blocks
        else set()
    )
    root_cause_identity = _repair_context_root_cause_identity(repair_context) or compute_repair_root_cause_signature(
        failure_categories=categories,
        failure_reason=_safe_str(data.get("failure_reason")),
        error_texts=[_safe_str(result.get("error"))],
        blocks=[block for block in blocks if isinstance(block, dict)],
        detected_challenge=bool(ctx.last_test_anti_bot),
    )
    # Interactive authoring runs are classified from their run result. Completion
    # verification is retained only for unattended self-heal and cannot rewrite
    # the diagnosis or repair decision for this tool boundary.
    completion_verification = None
    completion_verification_failed = False
    failure_type = _failure_type(
        run_ok,
        suspicious,
        completion_verification_failed,
        failed_blocks,
        categories,
        terminal_challenge_categories,
        result,
        data,
        repair_context,
        challenge_runtime_clearable=run_challenge_is_runtime_clearable(ctx, run_id_from_result_data(data)),
    )
    next_action = _next_action(failure_type, ctx, data, repair_context)
    challenge = _challenge_effects(ctx, blocks, categories, data, run_passed=run_ok and not suspicious)
    frontier = _safe_str(data.get("frontier_start_label"))
    target_blocks = failed_blocks or ([frontier] if frontier else []) if next_action == RepairNextAction.REPAIR else []
    if next_action == RepairNextAction.REPAIR and not target_blocks and repair_context is not None:
        target_blocks = [repair_context.block_label]
    user_goal_satisfied, completion_contract_satisfied = _verification_satisfaction(
        ctx,
        run_ok,
        suspicious,
        run_status,
        completion_verification,
        data,
        failure_type,
    )
    remaining_blocker = (
        None
        if (
            next_action == RepairNextAction.NO_CHANGE
            and user_goal_satisfied is True
            and completion_contract_satisfied is True
        )
        else summary or "Run did not pass."
    )
    confidence = (
        0.9
        if failure_type == DiagnosisFailureType.NO_FAILURE
        else 0.85
        if categories
        else 0.75
        if failed_blocks
        else 0.65
        if run_status
        else 0.2
        if failure_type == DiagnosisFailureType.UNKNOWN
        else 0.55
    )
    decision_summary = {
        RepairNextAction.NO_CHANGE: "No repair needed.",
        RepairNextAction.ASK: "Ask the user for the missing context before changing the workflow.",
        RepairNextAction.STOP: "Stop retrying the current failure and report the blocker.",
        RepairNextAction.ESCALATE: "Escalate because the current evidence is insufficient for an autonomous repair.",
    }.get(next_action, _safe_text(f"Repair the workflow based on: {summary}", _SUMMARY_MAX))
    if next_action == RepairNextAction.REPAIR and failure_type == DiagnosisFailureType.SUSPICIOUS_SUCCESS:
        decision_summary = "Repair the data-producing block so completion is proven by meaningful output."
    elif failure_type == DiagnosisFailureType.TERMINAL_CHALLENGE_BLOCKER:
        decision_summary = (
            "Stop retrying because structured evidence shows the workflow path is blocked by a site challenge."
        )
    if (
        next_action == RepairNextAction.NO_CHANGE
        and user_goal_satisfied is True
        and completion_contract_satisfied is True
    ):
        completion_check = "Current run already satisfies the goal."
    else:
        completion_check = {
            RepairNextAction.NO_CHANGE: "No repair selected; completion remains unverified.",
            RepairNextAction.ASK: "Resume diagnosis after the user supplies the missing context.",
            RepairNextAction.STOP: "Do not rerun unchanged; user-visible blocker must be resolved first.",
        }.get(
            next_action,
            f"Run repaired block labels and confirm success: {', '.join(target_blocks)}"
            if target_blocks
            else "Run the repaired workflow path and confirm the requested goal is satisfied.",
        )
    return DiagnosisRepairContract(
        diagnosis_input=DiagnosisInput(
            user_goal=_safe_text(ctx.user_message),
            source_tool=source_tool,
            workflow_updated=workflow_updated,
            workflow_run_id=workflow_run_id,
            run_status=run_status,
            requested_block_labels=_str_list(data.get("requested_block_labels")),
            executed_block_labels=_str_list(data.get("executed_block_labels")),
            frontier_start_label=_safe_str(data.get("frontier_start_label")),
            failed_block_labels=failed_blocks,
            failure_categories=categories,
            browser_page_state=_browser_page_state(data),
        ),
        diagnosis_result=DiagnosisResult(
            suspected_failure_type=failure_type,
            root_cause_summary=summary,
            root_cause_identity=root_cause_identity,
            confidence=confidence,
            evidence_references=(
                ([f"workflow_run:{workflow_run_id}"] if workflow_run_id else [])
                + [f"failed_block:{label}" for label in failed_blocks[:_MAX_ITEMS]]
                + [f"failure_category:{category}" for category in categories[:_MAX_ITEMS]]
            ),
            missing_context=_missing_context(result, data, failure_type),
        ),
        repair_decision=RepairDecision(
            next_action=next_action,
            target_blocks=target_blocks,
            proposed_change_summary=decision_summary,
            required_authority=[],
            completion_check=completion_check,
        ),
        verification_result=VerificationResult(
            run_status=run_status,
            user_goal_satisfied=user_goal_satisfied,
            completion_contract_satisfied=completion_contract_satisfied,
            remaining_blocker=remaining_blocker,
        ),
        challenge=challenge,
        levers=_levers(ctx, challenge, failure_type, data, categories, bound_credential_ids=bound_credential_ids),
    )


def solver_facts_from_traces(blocks: Sequence[object], *, code_block_only: bool = False) -> SolverFacts:
    """A completed row with no boolean means the step ran, not that the challenge cleared, since the no-solver
    fallback also reports success. An absent history is unresolved, not a non-attempt, because the lookup
    swallows its own failures."""
    saw_history = False
    truncated = False
    rows: list[Mapping[str, Any]] = []
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if code_block_only and str(block.get("block_type") or "").upper() != BlockType.CODE.name:
            continue
        trace = block.get("action_trace")
        if not isinstance(trace, list):
            continue
        saw_history = True
        block_rows = [
            entry
            for entry in trace
            if isinstance(entry, Mapping) and entry.get("action") == ActionType.SOLVE_CAPTCHA.value
        ]
        if code_block_only and block_rows:
            # Blocks are chronological and each trace is newest-first, so this is the newest call; a raise
            # the code's own retry loop recovered from must not outrank it.
            rows = block_rows[:1]
            truncated = False
        elif code_block_only and len(trace) >= ACTION_TRACE_PER_TASK_LIMIT:
            # A full trace may have cut this block's own call, so an earlier block's row cannot stand in for it.
            truncated = True
        else:
            rows.extend(block_rows)
    if truncated:
        return {"attempted": False, "result": "unresolved", "failure": None}
    failed_row = next((row for row in rows if row.get("status") == ActionStatus.failed.value), None)
    if failed_row is not None:
        failure = _safe_text(_safe_str(failed_row.get("response")), _SOLVER_FAILURE_MAX) or None
        return {"attempted": True, "result": "failed", "failure": failure}
    if any(row.get("solver_cleared") is False for row in rows):
        return {"attempted": True, "result": "not_solved", "failure": None}
    if rows:
        return {"attempted": True, "result": "attempted", "failure": None}
    return {"attempted": False, "result": "not_attempted" if saw_history else "unresolved", "failure": None}


def _solver_facts(blocks: list[Any], data: dict[str, Any], *, code_block_only: bool = False) -> tuple[str, str | None]:
    record = data.get(SOLVER_ATTEMPT_KEY)
    if not isinstance(record, dict):
        facts = solver_facts_from_traces(blocks, code_block_only=code_block_only)
        return facts["result"], facts["failure"]
    carried = record.get("code_block") if code_block_only else record
    if not isinstance(carried, dict) or str(carried.get("result")) not in SOLVER_RESULTS:
        return "unresolved", None
    return str(carried["result"]), _safe_text(_safe_str(carried.get("failure")), _SOLVER_FAILURE_MAX) or None


def _governing_receipt(blocks: Sequence[Mapping[str, object]], data: dict[str, Any]) -> SolverReceipt | None:
    record = data.get(SOLVER_ATTEMPT_KEY)
    return solver_receipt(record.get("receipt")) if isinstance(record, dict) else governing_solver_receipt(blocks)


def _same_run_challenge_frame_hosts(ctx: EmberContext, data: dict[str, Any]) -> list[str]:
    """Vendor frame hosts from a packet observed after this very run, so a stale or foreign packet
    cannot report a wall this run did not reach."""
    evidence = ctx.composition_page_evidence
    if not post_run_inspection_cleanly_matches(evidence, run_id_from_result_data(data)):
        return []
    return stamped_challenge_frame_hosts(evidence)


def _challenge_effects(
    ctx: EmberContext, blocks: list[Any], categories: list[str], data: dict[str, Any], *, run_passed: bool
) -> ChallengeEffects | None:
    """Classify a run's challenge evidence as run_wall, solver_call, page_frames, or None."""
    frame_hosts = _same_run_challenge_frame_hosts(ctx, data)
    result, failure = _solver_facts(blocks, data)
    receipt = (
        None if run_passed else _governing_receipt([block for block in blocks if isinstance(block, Mapping)], data)
    )
    walled = any(category in ANTI_BOT_CHALLENGE_ALIAS_CATEGORIES for category in categories) or bool(
        ctx.last_test_anti_bot
    )
    if not walled and result == "not_solved":
        # A solve call made before anything mounted returns false too, so the solver's own refusal is
        # a wall only next to evidence from this same run that a challenge was there.
        walled = bool(frame_hosts) or (
            same_run_typed_challenge_kind(ctx.composition_page_evidence, run_id_from_result_data(data)) is not None
        )
    if not walled and not run_passed:
        code_result, code_failure = _solver_facts(blocks, data, code_block_only=True)
        if code_result in {"failed", "not_solved", "attempted"}:
            return ChallengeEffects(
                basis="solver_call",
                solver_attempted=True,
                solver_result=code_result,
                solver_failure=code_failure,
                solver_receipt=receipt,
                frame_hosts=frame_hosts or None,
            )
    if not walled:
        return ChallengeEffects(basis="page_frames", frame_hosts=frame_hosts) if frame_hosts else None
    kind = typed_challenge_kind(ctx.composition_page_evidence)
    return ChallengeEffects(
        basis="run_wall",
        kind=kind.value if kind is not None else None,
        solver_available=_solver_available_for_current_page(ctx, data),
        solver_attempted=None if result == "unresolved" else result in {"failed", "not_solved", "attempted"},
        solver_result=result,
        solver_failure=failure,
        solver_receipt=receipt,
        frame_hosts=frame_hosts or None,
    )


def _levers(
    ctx: EmberContext,
    challenge: ChallengeEffects | None,
    failure_type: DiagnosisFailureType,
    data: dict[str, Any],
    categories: list[str],
    *,
    bound_credential_ids: set[str] | None = None,
) -> list[Lever]:
    """Every product lever that exists for this wall, unordered, with availability read from existing state."""
    credential_shaped = (
        failure_type == DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT and "CREDENTIAL_ERROR" in categories
    )
    update_levers = [
        Lever(
            mechanism="credential_update",
            knowledge_topic="login_block",
            availability="already asked this turn" if ctx.credential_totp_update_asked else "available",
            credential_id=credential_id,
        )
        for credential_id in sorted(bound_credential_ids or ())
    ]
    # A mounted vendor frame is not a wall, so it buys no recourse inventory; the levers come back
    # the moment a carrier or an anti-bot category does.
    wall = challenge if challenge is not None and challenge.basis == "run_wall" else None
    if wall is None and not credential_shaped:
        return update_levers
    policy = ctx.request_policy
    approved = bool(policy and (policy.resolved_credentials or policy.selected_connected_account_id))
    credential_lever = Lever(
        mechanism="credential_totp_or_inbox",
        knowledge_topic="login_block",
        availability="credential approved this chat" if approved else "no credential approved this chat",
    )
    human_lever = Lever(mechanism="human_interaction", knowledge_topic="human_interaction_block")
    if wall is None:
        return [*update_levers, credential_lever, human_lever]
    solver_available = wall.solver_available
    return [
        Lever(
            mechanism="captcha_solver",
            knowledge_topic="captcha_solver",
            availability=(
                "unresolved" if solver_available is None else ("available" if solver_available else "unavailable")
            ),
        ),
        Lever(
            mechanism="proxy_location",
            knowledge_topic="proxy_location",
            availability=proxy_location_lever_label(ctx, data),
        ),
        Lever(mechanism="browser_profile", knowledge_topic="proxy_location"),
        *update_levers,
        credential_lever,
        human_lever,
    ]


def author_time_levers(ctx: EmberContext) -> list[Lever]:
    """The same lever inventory for a challenge seen at author time, before any run exists."""
    challenge = ChallengeEffects(
        basis="run_wall",
        kind=(kind.value if (kind := typed_challenge_kind(ctx.composition_page_evidence)) else None),
        solver_available=_solver_available_for_current_page(ctx),
    )
    return _levers(ctx, challenge, DiagnosisFailureType.UNKNOWN, {}, [])


def _solver_available_for_current_page(ctx: EmberContext, data: dict[str, Any] | None = None) -> bool | None:
    """Availability is resolved per page, so a value resolved for another URL says nothing here.

    Post-run composition evidence is only stored under the code-only browser policy, so the run
    result's own URL stands in for it; without either URL the answer stays unresolved."""
    available = ctx.captcha_solver_available
    if available is None:
        return None
    resolved_for = ctx.captcha_solver_available_for_url
    evidence = ctx.composition_page_evidence
    current = (evidence.get("current_url") or evidence.get("inspected_url")) if isinstance(evidence, dict) else None
    if not current and isinstance(data, dict):
        current = _safe_str(data.get("current_url"))
    if not (resolved_for and current and resolved_for == current):
        return None
    # The remote browser vendor refuses a solver extension on a session with no proxy, so a
    # no-proxy run's browser may have had none regardless of the org-level answer.
    return None if available and _may_have_had_no_proxy(ctx, data) else available


_NO_PROXY_VALUES = {"NONE", "NULL", "NO_PROXY"}


def _raw_proxy_location(ctx: AgentContext, session_proxy_location: ProxyLocationInput = None) -> ProxyLocationInput:
    """The proxy the failing hop acted through. A browser session's own proxy overrides the
    workflow's declared one, the same override real_browser_manager applies when a session is
    attached; the workflow answers only when no session made the hop."""
    if session_proxy_location is not None:
        return session_proxy_location
    if ctx.effective_workflow_proxy_location is not None:
        return ctx.effective_workflow_proxy_location
    if ctx.last_workflow is not None:
        return ctx.last_workflow.proxy_location
    return None


def _ran_in_a_session(ctx: EmberContext, data: dict[str, Any] | None) -> bool:
    return bool(data and data.get("workflow_run_id") and ctx.last_run_proxy_from_session)


def _lever_proxy_location(ctx: EmberContext, data: dict[str, Any] | None) -> ProxyLocationInput:
    """Without a run in the result, ctx can still hold an earlier run's proxy, so only the workflow answers.
    A session whose proxy is unknown answers None; the workflow's setting would name a proxy the run never used."""
    if _ran_in_a_session(ctx, data):
        return ctx.last_run_proxy_location
    return _raw_proxy_location(ctx)


def _may_have_had_no_proxy(ctx: EmberContext, data: dict[str, Any] | None) -> bool:
    """True for a no-proxy location and for a session whose proxy is unknown, never for a workflow
    that leaves its proxy unset."""
    raw = _lever_proxy_location(ctx, data)
    if raw is None:
        return _ran_in_a_session(ctx, data)
    if isinstance(raw, (dict, GeoTarget)):
        return False
    return raw.strip().upper() in _NO_PROXY_VALUES


def proxy_location_label(proxy_location: ProxyLocationInput) -> str | None:
    """A non-secret label for a proxy. Any dict is a custom proxy whose URL can embed credentials, so
    it is named by shape and never serialized; a geo target is named by country alone, because
    joining subdivision and city narrows the label past what naming the failing hop needs."""
    if proxy_location is None:
        return None
    if isinstance(proxy_location, dict):
        return "custom proxy"
    if isinstance(proxy_location, GeoTarget):
        country = (proxy_location.country or "").strip()
        return country or None
    value = proxy_location.strip()
    return None if not value or value.upper() in _NO_PROXY_VALUES else value


def effective_proxy_label(ctx: AgentContext, session_proxy_location: ProxyLocationInput = None) -> str | None:
    return proxy_location_label(_raw_proxy_location(ctx, session_proxy_location))


def proxy_location_lever_label(ctx: EmberContext, data: dict[str, Any]) -> str | None:
    """The lever's availability has to tell one geo target from another or the model can re-propose
    the location it just ran on, so it keeps the subdivision and city the hop label drops."""
    raw = _lever_proxy_location(ctx, data)
    if not isinstance(raw, GeoTarget):
        return proxy_location_label(raw)
    parts = [str(part).strip() for part in (raw.country, raw.subdivision, raw.city) if part and str(part).strip()]
    return "-".join(parts) or None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _safe_str(value: Any) -> str | None:
    text = "" if value is None else str(value).strip()
    return text or None


def _safe_text(value: str | None, max_chars: int = _TEXT_MAX) -> str:
    text = redact_raw_secrets_for_prompt((value or "").strip())
    text = URL_CANDIDATE_RE.sub(lambda m: url_origin(m.group(0)) or "[URL]", text)
    return text if len(text) <= max_chars else text[: max_chars - 3].rstrip() + "..."


def _safe_identity_list(values: list[str]) -> list[str]:
    return sorted(dict.fromkeys(item for value in values for item in [_safe_text(str(value), 80)] if item))


def _page_value_binding_labels(bindings: list[str]) -> list[str]:
    """The label half of each binding: a figure ticks between runs, so only the page's shape joins the signature."""
    return [binding.split("=", 1)[0] for binding in bindings]


def _identity_token(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", value.strip().lower()).strip("_") or "unknown"


def _repair_context_root_cause_identity(
    repair_context: CodeAuthoringRepairContext | None,
) -> RepairRootCauseIdentity | None:
    if repair_context is None:
        return None
    reason_code = _safe_text(repair_context.reason_code, 80)
    if not reason_code:
        return None
    block_label = _safe_text(repair_context.block_label, 80)
    selector = ""
    selector_kind = ""
    payload: dict[str, Any] = {
        "version": _AUTHORING_REPAIR_SIGNATURE_VERSION,
        "reason_code": reason_code,
        "block_label": block_label,
    }
    if reason_code == "ambiguous_bare_selector":
        selector = _safe_text(repair_context.selector, 120)
        refiner_selector = _safe_text(repair_context.refiner_selector, 120)
        payload["selector"] = selector
        payload["refiner_selector"] = refiner_selector
        selector_kind = "selector" if selector else ""
    elif reason_code == "runtime_block_failure":
        runtime_failure_class = _safe_text(repair_context.runtime_failure_class, 80)
        payload["runtime_failure_class"] = runtime_failure_class
        payload["failed_block_status"] = _safe_text(repair_context.failed_block_status, 80)
        payload["current_origin"] = _safe_text(repair_context.current_origin, 120)
        payload["page_evidence_source"] = _safe_text(repair_context.page_evidence_source, 80)
        payload["observed_after_workflow_run"] = repair_context.observed_after_workflow_run
        payload["page_form_summaries"] = _safe_identity_list(repair_context.page_form_summaries)
        payload["page_value_bindings"] = _safe_identity_list(
            _page_value_binding_labels(repair_context.page_value_bindings)
        )
        payload["page_result_summaries"] = _safe_identity_list(repair_context.page_result_summaries)
        payload["page_action_summaries"] = _safe_identity_list(repair_context.page_action_summaries)
        payload["page_challenge_summaries"] = _safe_identity_list(repair_context.page_challenge_summaries)
        payload["page_obstruction_summaries"] = _safe_identity_list(repair_context.page_obstruction_summaries)
    elif reason_code == "runtime_missing_output_dependency":
        payload["missing_output_key"] = _safe_text(repair_context.missing_output_key, 120)
        payload["available_output_keys"] = _safe_identity_list(repair_context.available_output_keys)
        payload["current_block_parameter_keys"] = _safe_identity_list(repair_context.current_block_parameter_keys)
        payload["output_dependency_failure_class"] = _safe_text(repair_context.output_dependency_failure_class, 80)
    elif repair_context.unresolved_names:
        payload["unresolved_names"] = _safe_identity_list(repair_context.unresolved_names)

    error_class_suffix = _identity_token(reason_code)
    if reason_code == "runtime_block_failure" and repair_context.runtime_failure_class:
        error_class_suffix = f"{error_class_suffix}_{_identity_token(repair_context.runtime_failure_class)}"
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return RepairRootCauseIdentity(
        root_cause_signature=hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
        primary_category=_AUTHORING_REPAIR_CATEGORY,
        failure_categories=(_AUTHORING_REPAIR_CATEGORY,),
        error_class=f"code_authoring_{error_class_suffix}",
        selector_kind=selector_kind,
        selector=selector,
    )


def _str_list(value: Any) -> list[str]:
    return (
        [_safe_text(str(item), 80) for item in value[:_MAX_ITEMS] if str(item).strip()]
        if isinstance(value, list)
        else []
    )


def _failure_categories(raw: list[Any]) -> list[str]:
    return list(
        dict.fromkeys(
            category
            for entry in raw[:_MAX_ITEMS]
            if isinstance(entry, dict)
            for category in [_safe_str(entry.get("category"))]
            if category
        )
    )


def _trusted_terminal_challenge_categories(raw: list[Any]) -> list[str]:
    return list(
        dict.fromkeys(
            category
            for entry in raw[:_MAX_ITEMS]
            if isinstance(entry, dict)
            for category in [trusted_terminal_challenge_category_name(entry)]
            if category
        )
    )


def _capped_blocks(raw_blocks: list[Any]) -> list[Any]:
    """At most ``_MAX_ITEMS`` rows: the newest failures preceding the tail, then the tail itself.
    Rows arrive chronologically, so a plain tail keeps the block the run stopped on but loses an
    earlier failure the contract exists to name; a plain head does the reverse. A run that fails
    many blocks must not grow this list — it feeds a model prompt."""
    if len(raw_blocks) <= _MAX_ITEMS:
        return list(raw_blocks)
    early = [
        block
        for block in raw_blocks[:-_MAX_ITEMS]
        if isinstance(block, dict) and str(block.get("status") or "").lower() in _FAILED_STATUSES
    ]
    reserved = early[-_EARLY_FAILURE_MAX_ITEMS:]
    return reserved + raw_blocks[len(reserved) - _MAX_ITEMS :]


def _failed_block_labels(blocks: list[Any]) -> list[str]:
    return list(
        dict.fromkeys(
            label
            for block in blocks
            if isinstance(block, dict) and str(block.get("status") or "").lower() in _FAILED_STATUSES
            for label in [_safe_str(block.get("label"))]
            if label
        )
    )


def _failure_summary(result: dict[str, Any], data: dict[str, Any], blocks: list[Any]) -> str:
    candidates = [result.get("error"), result.get("message"), data.get("failure_reason")]
    candidates += [block.get("failure_reason") for block in blocks if isinstance(block, dict)]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return _safe_text(candidate, _SUMMARY_MAX)
    return "Run completed." if bool(result.get("ok", False)) else "No failure reason was provided."


def _failure_type(
    run_ok: bool,
    suspicious: bool,
    completion_verification_failed: bool,
    failed_blocks: list[str],
    categories: list[str],
    terminal_challenge_categories: list[str],
    result: dict[str, Any],
    data: dict[str, Any],
    repair_context: CodeAuthoringRepairContext | None,
    challenge_runtime_clearable: bool = False,
) -> DiagnosisFailureType:
    if outside_cancel_from_result(result) is not None:
        return DiagnosisFailureType.RUN_CANCELED
    # A paused run is waiting on a person, not failing: classifying it as a failure would tell the
    # model to repair a workflow whose only problem is that nobody has approved it yet.
    if (data.get("control_signal") or {}).get("kind") == "watchdog_paused":
        return DiagnosisFailureType.NO_FAILURE
    # Trusted challenge categories win over a clean-looking run status because
    # verified challenge evidence means the apparent success is not usable.
    if terminal_challenge_categories and not challenge_runtime_clearable:
        return DiagnosisFailureType.TERMINAL_CHALLENGE_BLOCKER
    category_set = set(categories)
    error_text = " ".join(str(value).lower() for value in (result.get("error"), data.get("failure_reason")) if value)
    if (
        "UNRECOVERABLE_TOOL_ERROR" in categories
        or "browser session not found" in error_text
        or "no browser context" in error_text
        or ("session not found" in error_text and "browser" in error_text)
        or ("404" in error_text and "browser session" in error_text)
    ):
        return DiagnosisFailureType.UNRECOVERABLE_TOOL_ERROR
    if (
        category_set & _PRE_RUN_CREDENTIAL_FAILURE_CATEGORIES
        or "organization not found" in error_text
        or "workflow not found" in error_text
        or "browser session" in error_text
    ):
        return DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
    if _safe_str(data.get("failure_type")) == "missing_credential_or_init":
        return DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
    if repair_context is not None:
        return DiagnosisFailureType.REPAIRABLE_BLOCK_FAILURE
    if failed_blocks:
        return DiagnosisFailureType.REPAIRABLE_BLOCK_FAILURE
    if category_set & _REPAIRABLE_RUNTIME_CATEGORIES:
        return DiagnosisFailureType.REPAIRABLE_BLOCK_FAILURE
    if completion_verification_failed:
        return DiagnosisFailureType.SUSPICIOUS_SUCCESS
    if run_ok:
        return DiagnosisFailureType.SUSPICIOUS_SUCCESS if suspicious else DiagnosisFailureType.NO_FAILURE
    if "credential" in error_text:
        return DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
    return DiagnosisFailureType.FAILED_RUN if result.get("ok") is False else DiagnosisFailureType.UNKNOWN


def _next_action(
    failure_type: DiagnosisFailureType,
    ctx: EmberContext,
    data: dict[str, Any],
    repair_context: CodeAuthoringRepairContext | None,
) -> RepairNextAction:
    if failure_type in (DiagnosisFailureType.NO_FAILURE, DiagnosisFailureType.RUN_CANCELED):
        return RepairNextAction.NO_CHANGE
    if failure_type == DiagnosisFailureType.UNRECOVERABLE_TOOL_ERROR:
        return RepairNextAction.STOP
    if failure_type == DiagnosisFailureType.TERMINAL_CHALLENGE_BLOCKER:
        return RepairNextAction.STOP
    if ctx.last_test_non_retriable_nav_error:
        return RepairNextAction.STOP
    if (
        _last_test_anti_bot_is_terminal(ctx)
        and not run_challenge_is_runtime_clearable(ctx, run_id_from_result_data(data))
        and failure_type
        in {
            DiagnosisFailureType.FAILED_RUN,
            DiagnosisFailureType.REPAIRABLE_BLOCK_FAILURE,
            DiagnosisFailureType.SUSPICIOUS_SUCCESS,
        }
    ):
        return RepairNextAction.STOP
    if repair_context is not None:
        return RepairNextAction.REPAIR
    if failure_type == DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT:
        return RepairNextAction.ASK
    if failure_type in {
        DiagnosisFailureType.REPAIRABLE_BLOCK_FAILURE,
        DiagnosisFailureType.SUSPICIOUS_SUCCESS,
        DiagnosisFailureType.FAILED_RUN,
    }:
        return RepairNextAction.REPAIR
    return RepairNextAction.ESCALATE


def _current_code_authoring_repair_context(data: dict[str, Any]) -> CodeAuthoringRepairContext | None:
    raw_context = data.get("authoring_repair_context")
    if not isinstance(raw_context, dict):
        return None
    try:
        return CodeAuthoringRepairContext.model_validate(raw_context)
    except ValidationError:
        return None


def _last_test_anti_bot_is_terminal(ctx: EmberContext) -> bool:
    anti_bot_reason = ctx.last_test_anti_bot
    if not isinstance(anti_bot_reason, str) or not anti_bot_reason.strip():
        return False

    evidence = ctx.composition_page_evidence
    if isinstance(evidence, dict) and evidence.get("observed_after_workflow_run") is True:
        challenge_state = evidence.get("challenge_state")
        if isinstance(challenge_state, dict) and (
            challenge_state.get("requires_human_verification") is True
            or challenge_state.get("gates_submit_controls") is True
        ):
            return True
        controls = evidence.get("challenge_controls")
        if isinstance(controls, list) and interactive_challenge_controls(controls):
            return True

    return False


def _verification_satisfaction(
    ctx: EmberContext,
    run_ok: bool,
    suspicious: bool,
    run_status: str | None,
    completion_verification: CompletionVerificationResult | None = None,
    data: dict[str, Any] | None = None,
    failure_type: DiagnosisFailureType | None = None,
) -> tuple[bool | None, bool | None]:
    if failure_type == DiagnosisFailureType.TERMINAL_CHALLENGE_BLOCKER:
        return False, False
    if failure_type == DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT:
        return False, False
    if failure_type in {
        DiagnosisFailureType.REPAIRABLE_BLOCK_FAILURE,
        DiagnosisFailureType.FAILED_RUN,
        DiagnosisFailureType.UNRECOVERABLE_TOOL_ERROR,
    }:
        return False, False
    user_goal_satisfied = (not suspicious) if run_ok else None if run_status is None else False
    return user_goal_satisfied, user_goal_satisfied


def _missing_context(result: dict[str, Any], data: dict[str, Any], failure_type: DiagnosisFailureType) -> list[str]:
    missing: list[str] = []
    if data.get("workflow_run_id") is None and failure_type not in {
        DiagnosisFailureType.NO_FAILURE,
        DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT,
    }:
        missing.append("workflow_run_id")
    if not data.get("blocks") and failure_type == DiagnosisFailureType.FAILED_RUN:
        missing.append("block_results")
    if not result.get("error") and not data.get("failure_reason") and failure_type != DiagnosisFailureType.NO_FAILURE:
        missing.append("failure_reason")
    return missing


def _browser_page_state(data: dict[str, Any]) -> dict[str, Any]:
    raw_url = _safe_str(data.get("current_url"))
    return {
        "current_origin": url_origin(raw_url) if raw_url else None,
        "has_current_url": bool(raw_url),
        "has_page_title": bool(_safe_str(data.get("page_title"))),
    }
