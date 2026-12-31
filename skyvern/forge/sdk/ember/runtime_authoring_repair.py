from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, TypeGuard
from urllib.parse import urlsplit, urlunsplit

import structlog
from pydantic import JsonValue, ValidationError

from skyvern.forge.sdk.ember.build_test_outcome import (
    BuildTestPacketPageState,
    append_omission_notice,
    lacked_start,
    newest_failed_block,
    undeclared_browser_stage_codes,
)
from skyvern.forge.sdk.ember.build_test_outside_cancel import outside_cancel_from_result
from skyvern.forge.sdk.ember.challenge_evidence import (
    RUNTIME_SOLVABLE_CHALLENGE_KINDS,
    ChallengeKind,
    interactive_challenge_controls,
    is_carrier_backed_category_entry,
    typed_challenge_kind,
)
from skyvern.forge.sdk.ember.code_block_preflight import wrapper_scope_facts
from skyvern.forge.sdk.ember.composition_evidence import (
    MAX_RESULT_CONTAINERS,
    OBSERVED_CHECKED_FIELD_TYPES,
    OBSERVED_VALUE_FIELD_TYPES,
    clearable_dismiss_texts,
    has_bounded_page_schema,
    model_visible_composition_evidence,
)
from skyvern.forge.sdk.ember.config import AuthoringCapability
from skyvern.forge.sdk.ember.context import CodeAuthoringRepairContext, EmberContext, PageObstruction
from skyvern.forge.sdk.ember.output_contracts import code_block_available_contracts_by_label
from skyvern.forge.sdk.ember.output_extraction_plan import candidate_relations_from_packet, page_value_binding_text
from skyvern.forge.sdk.ember.request_policy import redact_raw_secrets_for_prompt
from skyvern.forge.sdk.ember.run_outcome import trusted_terminal_challenge_category_name
from skyvern.forge.sdk.ember.runtime import AgentContext
from skyvern.forge.sdk.ember.workflow_credential_utils import url_origin

LOG = structlog.get_logger()

_RUNTIME_AUTHORING_REASON_CODE = "runtime_block_failure"
_MISSING_OUTPUT_DEPENDENCY_REASON_CODE = "runtime_missing_output_dependency"
_RUNTIME_SUMMARY_MAX_CHARS = 120
_RUNTIME_SUMMARY_MAX_ITEMS = 5
# Shared across result regions rather than spent on one, and tied to the scrape's region cap so no
# region can be dropped before its first item is projected. At the cap a page gets one item per
# region, which is the ceiling of this allocation.
_RUNTIME_RESULT_SUMMARY_MAX_ITEMS = MAX_RESULT_CONTAINERS
_OBSERVED_STATE_MAX_CHARS = 60
_RENDERED_VALUE_EXCERPT_MAX_CHARS = 300
_PAGE_VALUE_BINDING_MAX_ITEMS = 8
_PAGE_VALUE_BINDING_MAX_CHARS = 80
PAGE_VALUE_BINDING_TEXT_MAX_CHARS = 2 * _PAGE_VALUE_BINDING_MAX_CHARS + len("=")
_INSPECT_PAGE_SOURCE_TOOL = "inspect_page_for_composition"
_OBSTRUCTION_KEYS = ("kind", "text", "visual_location")
_OBSTRUCTION_CONTROL_KEYS = ("text",)
_OBSTRUCTION_FIELD_MAX_CHARS = 160
OBSTRUCTION_SUMMARY_MAX_CHARS = 1200
# A runner denial names its sanctioned replacement after the denied call (a listener denial runs to
# ~600 characters); a bound below that hands the repair turn the refusal without the route.
RUNTIME_FAILURE_REASON_MAX_CHARS = 640
REPAIR_INSTRUCTION_MAX_CHARS = 260
_NO_DISMISS_CONTROL_SUMMARY = "obstruction present, no dismiss control found in page evidence"
_KEY_ERROR_RE = re.compile(r"KeyError(?:\s*:|\()\s*['\"]([^'\"]+)['\"]")
# The runner's own reason format ("CodeBlock failed with <Class> at line N: <message>") and the
# interpreter's quoted name in a NameError / UnboundLocalError message.
_RUNNER_NAME_FAILURE_RE = re.compile(
    r"CodeBlock failed with (?P<cls>NameError|UnboundLocalError) at line (?P<line>\d+): (?P<message>.*)"
)
_QUOTED_NAME_RE = re.compile(r"'(?P<name>[^']+)'")
WRAPPER_SCOPE_FAILURE_CLASS = "wrapper_scope_name_resolution"
UNDECLARED_PRIOR_OUTPUT_FAILURE_CLASS = "undeclared_prior_block_output"
WRAPPER_SCOPE_REPAIR_INSTRUCTION = (
    "the block body is a wrapper function's body, so top-level names are locals `global` cannot reach; "
    "NameError and UnboundLocalError there are one scope defect. Use a flat top-level loop, or in the "
    "helper `nonlocal`, a return value, or a list/dict accumulator."
)


def is_runtime_authoring_repair_context(repair_context: object) -> TypeGuard[CodeAuthoringRepairContext]:
    return isinstance(repair_context, CodeAuthoringRepairContext) and repair_context.reason_code in {
        _RUNTIME_AUTHORING_REASON_CODE,
        _MISSING_OUTPUT_DEPENDENCY_REASON_CODE,
    }


def clear_runtime_authoring_repair_context(ember_ctx: Any) -> None:
    ember_ctx.pending_code_authoring_runtime_repair_context = None
    if is_runtime_authoring_repair_context(getattr(ember_ctx, "last_code_authoring_repair_context", None)):
        ember_ctx.last_code_authoring_repair_context = None


def _bounded_runtime_text(value: Any, max_chars: int = _RUNTIME_SUMMARY_MAX_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    text = redact_raw_secrets_for_prompt(" ".join(value.split()))
    return text[:max_chars]


def _missing_key_from_key_error(reason: str) -> str | None:
    match = _KEY_ERROR_RE.search(reason)
    if match is None:
        return None
    key = match.group(1).strip()
    return key if key else None


def _missing_output_dependency_context(
    *,
    workflow_yaml: str | None,
    block_label: str,
    failed_block_status: str | None,
    failure_reason: str,
    run_id: str,
) -> CodeAuthoringRepairContext | None:
    missing_key = _missing_key_from_key_error(failure_reason)
    if not missing_key or not isinstance(workflow_yaml, str) or not workflow_yaml.strip():
        return None
    contract = code_block_available_contracts_by_label(workflow_yaml).get(block_label)
    if contract is None:
        return None
    if not missing_key.endswith("_output"):
        return None
    if missing_key in contract.available_output_keys:
        return None
    if missing_key in contract.declared_workflow_parameter_keys:
        return None
    if missing_key in contract.available_binding_keys:
        return None
    if missing_key not in contract.parameter_keys:
        return None
    available_output_keys = list(contract.available_output_keys)
    return CodeAuthoringRepairContext(
        block_label=block_label,
        reason_code=_MISSING_OUTPUT_DEPENDENCY_REASON_CODE,
        parameter_keys=list(contract.parameter_keys),
        available_parameter_keys=list(contract.available_binding_keys),
        binding_candidates=available_output_keys,
        runtime_failure_reason=failure_reason,
        output_dependency_failure_class="missing_prior_block_output",
        missing_output_key=missing_key,
        available_output_keys=available_output_keys,
        current_block_parameter_keys=list(contract.parameter_keys),
        failed_block_status=failed_block_status or None,
        workflow_run_id=run_id,
        repair_instruction=(
            "repair the missing prior block output dependency by binding to an actual available prior output key "
            "or changing the producing/current code block so the dependency is real; do not invent a workflow "
            "parameter for this missing output key."
        ),
    )


def _undeclared_prior_output_key(workflow_yaml: str | None, block_label: str, failure_reason: str) -> str | None:
    """The prior block's output key when a NameError names that block's label or output key and this block does
    not list the key in parameter_keys; block outputs reach code only through declared parameter keys."""
    match = _RUNNER_NAME_FAILURE_RE.search(failure_reason)
    if match is None or match.group("cls") != "NameError":
        return None
    name_match = _QUOTED_NAME_RE.search(match.group("message"))
    if name_match is None:
        return None
    contract = code_block_available_contracts_by_label(workflow_yaml).get(block_label)
    if contract is None:
        return None
    name = name_match.group("name")
    output_key = name if name.endswith("_output") else f"{name}_output"
    if output_key not in contract.available_output_keys or output_key in contract.parameter_keys:
        return None
    return output_key


def _wrapper_scope_failure_class(workflow_yaml: str | None, block_label: str, failure_reason: str) -> str | None:
    """NameError on a nested ``global`` for a block-bound name, or UnboundLocalError where a helper
    declaring neither ``global`` nor ``nonlocal`` reads that name while rebinding it: one defect, the
    block body being a wrapper function's body rather than a module. A helper that merely initializes
    a same-named local on some paths and reads it on others has a local bug, not a scope one."""
    match = _RUNNER_NAME_FAILURE_RE.search(failure_reason)
    if match is None:
        return None
    name_match = _QUOTED_NAME_RE.search(match.group("message"))
    if name_match is None:
        return None
    contract = code_block_available_contracts_by_label(workflow_yaml).get(block_label)
    if contract is None:
        return None
    facts = wrapper_scope_facts(contract.code, parameter_keys=contract.parameter_keys)
    if facts is None:
        return None
    name = name_match.group("name")
    line = int(match.group("line"))
    if name not in facts.bound_names:
        return None
    if match.group("cls") == "NameError":
        if any(name in hit.names and hit.helper.contains_line(line) for hit in facts.globals):
            return WRAPPER_SCOPE_FAILURE_CLASS
        return None
    helper = facts.innermost_helper_at(line)
    if helper is None:
        return None
    if name in helper.global_names or name in helper.nonlocal_names:
        return None
    if (name, line) not in helper.read_write_bindings:
        return None
    return WRAPPER_SCOPE_FAILURE_CLASS


def _origin_from_runtime_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return url_origin(value)


def _safe_runtime_page_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    redacted = redact_raw_secrets_for_prompt(value)
    try:
        parsed = urlsplit(redacted)
    except ValueError:
        return None
    netloc = parsed.netloc.rsplit("@", 1)[-1]
    safe_url = urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    return _bounded_runtime_text(safe_url, 160) or None


def _runtime_summary_entry(
    entry: Any,
    keys: tuple[str, ...],
    field_max_chars: int = 60,
    summary_max_chars: int = _RUNTIME_SUMMARY_MAX_CHARS,
) -> str:
    if not isinstance(entry, dict):
        return _bounded_runtime_text(entry)
    parts = [
        _bounded_runtime_text(entry.get(key), field_max_chars)
        if not isinstance(entry.get(key), bool)
        else ("disabled" if entry.get(key) is True else "enabled")
        for key in keys
    ]
    return _bounded_runtime_text(" ".join(part for part in parts if part), summary_max_chars)


def _runtime_summary_list(value: Any, keys: tuple[str, ...]) -> list[str]:
    if not isinstance(value, list):
        return []
    summaries: list[str] = []
    for entry in value[:_RUNTIME_SUMMARY_MAX_ITEMS]:
        summary = _runtime_summary_entry(entry, keys)
        if summary:
            summaries.append(summary)
    return summaries


def _observed_field_state(field: Any) -> tuple[str, bool]:
    """Returns the rendered state and whether the control actually observed something.

    An empty date or an unticked box still renders, so absence stays distinguishable from
    no observation at all, but it must not outrank a filled control for a summary slot.
    """
    if not isinstance(field, dict):
        return "", False
    field_type = _bounded_runtime_text(field.get("type"), 40).lower()
    identity = field.get("identity")
    real_tag = _bounded_runtime_text(identity.get("tag"), 40).lower() if isinstance(identity, dict) else ""
    if real_tag == "input" and field_type in OBSERVED_VALUE_FIELD_TYPES:
        if "observed_value" not in field:
            return "", False
        observed_value = _bounded_runtime_text(field.get("observed_value"), _OBSERVED_STATE_MAX_CHARS)
        return observed_value or "empty", bool(observed_value)
    if real_tag == "input" and field_type in OBSERVED_CHECKED_FIELD_TYPES:
        observed = field.get("observed_checked")
        if not isinstance(observed, bool):
            return "", False
        return ("checked", True) if observed else ("unchecked", False)
    if real_tag != "select":
        return "", False
    for option in field.get("options") or []:
        if isinstance(option, dict) and option.get("observed_selected") is True:
            text = _bounded_runtime_text(option.get("text"), _OBSERVED_STATE_MAX_CHARS)
            selected = text or _bounded_runtime_text(option.get("value"), _OBSERVED_STATE_MAX_CHARS)
            # A blank leading option is selected by default, so an empty one observed nothing.
            return selected, bool(selected)
    return "", False


def _runtime_form_summaries(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    observed: list[str] = []
    plain: list[str] = []
    for form in value:
        if not isinstance(form, dict):
            continue
        for field in form.get("fields") or []:
            summary = _runtime_summary_entry(field, ("label", "type"))
            if not summary:
                continue
            state, informative = _observed_field_state(field)
            entry = (
                _bounded_runtime_text(f"{summary} {state}", _RUNTIME_SUMMARY_MAX_CHARS + _OBSERVED_STATE_MAX_CHARS + 1)
                if state
                else summary
            )
            (observed if informative else plain).append(entry)
        for control in form.get("submit_controls") or []:
            summary = _runtime_summary_entry(control, ("text", "disabled"))
            if summary:
                plain.append(summary)
    # Fields that observed something lead so the item cap cannot drop them for earlier controls.
    return (observed + plain)[:_RUNTIME_SUMMARY_MAX_ITEMS]


def _textless_control_summary(control: dict[str, Any]) -> str:
    """Whole selector candidates in capture order, kept only while the summary fits the compaction cap,
    because a cut selector addresses nothing."""
    disabled = " disabled" if control.get("disabled") is True else ""
    reserved = len(disabled) + (len(" collapsed") if isinstance(control.get("expanded"), bool) else 0)
    label = ""
    candidates = control.get("selector_candidates")
    for candidate in candidates if isinstance(candidates, list) else []:
        if not isinstance(candidate, dict):
            continue
        selector = candidate.get("selector")
        if not isinstance(selector, str) or not selector.strip():
            continue
        selector = redact_raw_secrets_for_prompt(selector)
        joined = f"{label} | {selector}" if label else selector
        if len(joined) + reserved > _RUNTIME_SUMMARY_MAX_CHARS:
            break
        label = joined
    return f"{label}{disabled}" if label else ""


def _runtime_action_summaries(navigation_targets: Any, clickable_controls: Any) -> list[str]:
    navigation: list[str] = []
    if isinstance(navigation_targets, list):
        for target in navigation_targets:
            summary = _runtime_summary_entry(target, ("text", "disabled"))
            if summary:
                navigation.append(summary)
            if len(navigation) == _RUNTIME_SUMMARY_MAX_ITEMS:
                break
    controls: list[str] = []
    textless_controls: list[str] = []
    seen: set[str] = set()
    if isinstance(clickable_controls, list):
        for control in clickable_controls:
            textless = isinstance(control, dict) and not _bounded_runtime_text(control.get("text"))
            summary = (
                _textless_control_summary(control)
                if textless
                else _runtime_summary_entry(control, ("text", "disabled"))
            )
            if not summary or summary in seen:
                continue
            seen.add(summary)
            expanded = control.get("expanded") if isinstance(control, dict) else None
            if isinstance(expanded, bool) and textless:
                summary = f"{summary} {'expanded' if expanded else 'collapsed'}"
            elif isinstance(expanded, bool):
                summary = _bounded_runtime_text(
                    f"{summary} {'expanded' if expanded else 'collapsed'}",
                    _RUNTIME_SUMMARY_MAX_CHARS + _OBSERVED_STATE_MAX_CHARS + 1,
                )
            (textless_controls if textless else controls).append(summary)
    controls = (controls + textless_controls)[:_RUNTIME_SUMMARY_MAX_ITEMS]
    # Controls lead, text-labeled ones first, because packet compaction keeps only the first two summaries.
    # Navigation dedupes against the pre-disclosure control strings, so an element in both collections emits
    # exactly once.
    merged = controls + [target for target in navigation if target not in seen]
    return merged[:_RUNTIME_SUMMARY_MAX_ITEMS]


def _region_fair_summaries(regions: list[list[str]], max_items: int) -> list[str]:
    """Order rank by rank across regions so a long region cannot evict a later one, and every
    downstream prefix of this list stays as evenly spread as its length allows. The sibling
    `_balanced_by_region` walks the same way but returns document order whenever the input fits its
    cap, which would leave the narrower slices downstream taking a region-major prefix."""
    depth = max((len(region) for region in regions), default=0)
    ranked = [region[rank] for rank in range(depth) for region in regions if rank < len(region)]
    return ranked[:max_items]


def _runtime_result_summaries(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    regions: list[list[str]] = []
    for container in value:
        if not isinstance(container, dict):
            continue
        region: list[str] = []
        primary = _runtime_summary_entry(container, ("text_excerpt",))
        if primary:
            region.append(primary)
        for row in container.get("sample_rows") or []:
            summary = _bounded_runtime_text(row, 80)
            if summary:
                region.append(summary)
        if region:
            regions.append(region)
    return _region_fair_summaries(regions, _RUNTIME_RESULT_SUMMARY_MAX_ITEMS)


def _raw_obstruction_entries(evidence: dict[str, Any]) -> tuple[list[Any], list[str]]:
    if "page_obstructions" in evidence:
        page_obstructions = evidence.get("page_obstructions")
        if isinstance(page_obstructions, list):
            return page_obstructions, []
        return [], ["failure.page_state.obstructions omitted: canonical page_obstructions was malformed."]
    modal_overlays = evidence.get("modal_overlays")
    if not isinstance(modal_overlays, list):
        return [], []
    return (
        [
            {"visible_controls": overlay.get("dismiss_controls") or []}
            for overlay in modal_overlays
            if isinstance(overlay, dict)
        ],
        [],
    )


def _typed_runtime_page_obstructions(evidence: Any) -> tuple[list[PageObstruction], list[str]]:
    if not isinstance(evidence, dict):
        return [], []
    raw_entries, notices = _raw_obstruction_entries(evidence)
    obstructions: list[PageObstruction] = []
    malformed = 0
    for entry in raw_entries:
        if not isinstance(entry, dict):
            malformed += 1
            continue
        try:
            obstructions.append(PageObstruction.model_validate(model_visible_composition_evidence(entry)))
        except ValidationError:
            malformed += 1
    if malformed:
        notices.append(f"failure.page_state.obstructions omitted: {malformed} malformed item(s).")
    return obstructions, notices


def _has_page_obstruction(evidence: dict[str, Any]) -> bool:
    obstructions, _ = _typed_runtime_page_obstructions(evidence)
    return bool(obstructions)


def _has_rendered_value_excerpt(evidence: dict[str, Any]) -> bool:
    return bool(_bounded_runtime_text(evidence.get("visible_text_excerpt"), _RENDERED_VALUE_EXCERPT_MAX_CHARS))


def _runtime_page_value_bindings(evidence: Mapping[str, Any]) -> list[str]:
    """The page's own label/value pairs; the producer redacts and bounds them, and no selector crosses."""
    return [
        page_value_binding_text(label, value)
        for label, value in candidate_relations_from_packet(
            evidence,
            dismiss_texts=clearable_dismiss_texts(evidence),
            limit=_PAGE_VALUE_BINDING_MAX_ITEMS,
            max_chars=_PAGE_VALUE_BINDING_MAX_CHARS,
        )
    ]


def repair_page_evidence_is_admissible(evidence: dict[str, Any]) -> bool:
    """Admit only a bounded, scrubbed page fact that can ground a repair.

    A rendered value is a first-class fact even when a generic page schema did not classify it as a
    result container. It remains bounded and redacted; this does not turn page prose into a repair
    decision.
    """
    return (
        has_bounded_page_schema(evidence)
        or bool(_runtime_action_summaries(None, evidence.get("clickable_controls")))
        or _has_page_obstruction(evidence)
        or _has_rendered_value_excerpt(evidence)
    )


def build_test_page_state_from_evidence(
    evidence: Mapping[str, JsonValue], *, workflow_run_id: str, omission_notices: list[str]
) -> BuildTestPacketPageState | None:
    if (
        not workflow_run_id
        or evidence.get("workflow_run_id") != workflow_run_id
        or evidence.get("observed_after_workflow_run") is not True
    ):
        return None
    current_url = evidence.get("current_url") or evidence.get("inspected_url")
    page_title = evidence.get("page_title") or evidence.get("title")
    rendered_value_excerpt = _bounded_runtime_text(
        evidence.get("visible_text_excerpt"), _RENDERED_VALUE_EXCERPT_MAX_CHARS
    )
    obstructions, obstruction_notices = _typed_runtime_page_obstructions(evidence)
    for notice in obstruction_notices:
        append_omission_notice(omission_notices, notice)
    page_state = BuildTestPacketPageState(
        current_origin=_origin_from_runtime_url(current_url),
        current_url=_safe_runtime_page_url(current_url),
        title=_bounded_runtime_text(page_title, 160) or None,
        evidence_source=_bounded_runtime_text(evidence.get("source_tool"), 80) or None,
        observed_after_workflow_run=True,
        rendered_value_excerpt=rendered_value_excerpt or None,
        form_summaries=_runtime_form_summaries(evidence.get("forms")),
        value_bindings=_runtime_page_value_bindings(evidence),
        result_summaries=_runtime_result_summaries(evidence.get("result_containers")),
        action_summaries=_runtime_action_summaries(
            evidence.get("navigation_targets"), evidence.get("clickable_controls")
        ),
        challenge_summaries=_runtime_summary_list(evidence.get("challenge_controls"), ("text", "disabled")),
        obstruction_summaries=_runtime_obstruction_summaries(obstructions),
        obstructions=obstructions,
    )
    return (
        page_state
        if any(
            (
                page_state.current_origin,
                page_state.current_url,
                page_state.title,
                page_state.rendered_value_excerpt,
                page_state.form_summaries,
                page_state.value_bindings,
                page_state.result_summaries,
                page_state.action_summaries,
                page_state.challenge_summaries,
                page_state.obstruction_summaries,
                page_state.obstructions,
            )
        )
        else None
    )


def _joined_obstruction_summary(obstruction: str, control: str) -> str:
    """The control's selector is the repair-critical tail, so the obstruction prefix absorbs the
    whole shortfall instead of letting the shared cap clip the selector off the end."""
    if not obstruction:
        return control[:OBSTRUCTION_SUMMARY_MAX_CHARS]
    budget = OBSTRUCTION_SUMMARY_MAX_CHARS - len(control) - 1
    if budget < 0:
        return f"{obstruction} {control}"[:OBSTRUCTION_SUMMARY_MAX_CHARS]
    return f"{obstruction[:budget]} {control}".strip()


def _runtime_obstruction_summaries(obstructions: list[PageObstruction]) -> list[str]:
    summaries: list[str] = []
    for obstruction_entry in obstructions[:_RUNTIME_SUMMARY_MAX_ITEMS]:
        entry = obstruction_entry.model_dump(mode="json", exclude_none=True)
        obstruction = _runtime_summary_entry(
            entry, _OBSTRUCTION_KEYS, _OBSTRUCTION_FIELD_MAX_CHARS, OBSTRUCTION_SUMMARY_MAX_CHARS
        )
        visible_controls = entry.get("visible_controls")
        controls = (
            [control for control in visible_controls if isinstance(control, dict)]
            if isinstance(visible_controls, list)
            else []
        )
        control_summaries = [
            summary
            for summary in (
                _runtime_summary_entry(
                    control, _OBSTRUCTION_CONTROL_KEYS, _OBSTRUCTION_FIELD_MAX_CHARS, OBSTRUCTION_SUMMARY_MAX_CHARS
                )
                for control in controls
            )
            if summary
        ]
        summaries.append(
            _joined_obstruction_summary(obstruction, "; ".join(control_summaries) or _NO_DISMISS_CONTROL_SUMMARY)
        )
    return summaries


def post_run_inspection_cleanly_matches(evidence: Any, run_id: Any) -> bool:
    return (
        isinstance(evidence, dict)
        and evidence.get("source_tool") == _INSPECT_PAGE_SOURCE_TOOL
        and evidence.get("observed_after_workflow_run") is True
        and isinstance(run_id, str)
        and bool(run_id)
        and evidence.get("workflow_run_id") == run_id
        and repair_page_evidence_is_admissible(evidence)
    )


def same_run_typed_challenge_kind(evidence: dict[str, Any] | None, run_id: str | None) -> ChallengeKind | None:
    """The classifier kind only when the packet was observed after this very run, so a stale or
    foreign packet cannot name the wall a later run hit."""
    if not post_run_inspection_cleanly_matches(evidence, run_id):
        return None
    return typed_challenge_kind(evidence)


def run_challenge_is_runtime_clearable(ember_ctx: Any, run_id: str | None) -> bool:
    """True when this run's typed challenge is one this deployment resolved that it can clear."""
    evidence = getattr(ember_ctx, "composition_page_evidence", None)
    if not isinstance(evidence, dict):
        return False
    # A run-matched packet is the strongest reading, but only one authoring policy mints one, and the
    # stop this releases fires from the run envelope on every policy. Requiring the packet would leave
    # the release unreachable exactly where the stop still fires, so the packet's own typed kind
    # stands in when no run-matched one exists.
    challenge_kind = same_run_typed_challenge_kind(evidence, run_id) if run_id is not None else None
    if challenge_kind is None:
        challenge_kind = typed_challenge_kind(evidence)
    if challenge_kind not in RUNTIME_SOLVABLE_CHALLENGE_KINDS:
        return False
    if getattr(ember_ctx, "captcha_solver_available", None) is not True:
        return False
    # The gate behind the cached answer is a domain denylist, so the answer speaks only for the page
    # it was resolved against; a later page pairs with no answer and keeps its wall.
    resolved_for = getattr(ember_ctx, "captcha_solver_available_for_url", None)
    return bool(resolved_for) and resolved_for == (evidence.get("current_url") or evidence.get("inspected_url"))


def _post_run_terminal_page_evidence(evidence: dict[str, Any]) -> bool:
    if evidence.get("observed_after_workflow_run") is not True:
        return False
    challenge_state = evidence.get("challenge_state")
    if isinstance(challenge_state, dict):
        if challenge_state.get("gates_submit_controls") is True:
            return True
        if (
            challenge_state.get("detected") is True
            and challenge_state.get("requires_human_verification") is True
            and _runtime_summary_list(evidence.get("forms"), ("label", "selector"))
        ):
            return True
    indicators = evidence.get("anti_bot_indicators")
    has_indicators = isinstance(indicators, list) and any(isinstance(item, str) and item.strip() for item in indicators)
    controls = evidence.get("challenge_controls")
    has_interactive_controls = isinstance(controls, list) and bool(interactive_challenge_controls(controls))
    return has_indicators and has_interactive_controls


def record_pending_runtime_authoring_repair_context(
    ember_ctx: EmberContext, result: dict[str, Any], *, workflow_yaml: str | None = None
) -> None:
    """``workflow_yaml`` is the snapshot the run executed; the context's copy can already be a
    later draft by the time the result lands."""
    if bool(result.get("ok", False)) or outside_cancel_from_result(result) is not None:
        clear_runtime_authoring_repair_context(ember_ctx)
        return
    data = result.get("data")
    if not isinstance(data, dict):
        clear_runtime_authoring_repair_context(ember_ctx)
        return
    run_id = data.get("workflow_run_id")
    if not isinstance(run_id, str) or not run_id:
        clear_runtime_authoring_repair_context(ember_ctx)
        return
    blocks = data.get("blocks")
    block = newest_failed_block([row for row in blocks if isinstance(row, dict)] if isinstance(blocks, list) else [])
    if block is not None and undeclared_browser_stage_codes(block):
        clear_runtime_authoring_repair_context(ember_ctx)
        return
    failure_reason = ""
    block_label = _bounded_runtime_text(data.get("frontier_start_label"), 80)
    failed_block_status = _bounded_runtime_text(data.get("overall_status"), 40)
    if block is not None:
        block_label = _bounded_runtime_text(block.get("label"), 80) or block_label
        failed_block_status = _bounded_runtime_text(block.get("status"), 40) or failed_block_status
        failure_reason = _bounded_runtime_text(block.get("failure_reason"), RUNTIME_FAILURE_REASON_MAX_CHARS)
    failure_reason = failure_reason or _bounded_runtime_text(
        data.get("failure_reason"), RUNTIME_FAILURE_REASON_MAX_CHARS
    )
    failure_reason = failure_reason or _bounded_runtime_text(result.get("error"), RUNTIME_FAILURE_REASON_MAX_CHARS)
    if not block_label or not failure_reason:
        clear_runtime_authoring_repair_context(ember_ctx)
        return
    if is_runtime_authoring_repair_context(ember_ctx.last_code_authoring_repair_context):
        ember_ctx.last_code_authoring_repair_context = None
    if workflow_yaml is None:
        workflow_yaml = ember_ctx.workflow_yaml
    missing_output_context = _missing_output_dependency_context(
        workflow_yaml=workflow_yaml,
        block_label=block_label,
        failed_block_status=failed_block_status or None,
        failure_reason=failure_reason,
        run_id=run_id,
    )
    if missing_output_context is not None:
        ember_ctx.pending_code_authoring_runtime_repair_context = missing_output_context
        return
    failure_class = _wrapper_scope_failure_class(workflow_yaml, block_label, failure_reason)
    repair_instruction = (
        "adapt the next code block to the observed page state and do not re-emit the same failing selector "
        "or name path."
    )
    if failure_class == WRAPPER_SCOPE_FAILURE_CLASS:
        repair_instruction = WRAPPER_SCOPE_REPAIR_INSTRUCTION
    elif (output_key := _undeclared_prior_output_key(workflow_yaml, block_label, failure_reason)) is not None:
        failure_class = UNDECLARED_PRIOR_OUTPUT_FAILURE_CLASS
        repair_instruction = (
            f"a prior block's output reaches a code block only through parameter_keys: add `{output_key}` to "
            f"this block's parameter_keys and read it as the Python variable `{output_key}`."
        )
    ember_ctx.pending_code_authoring_runtime_repair_context = CodeAuthoringRepairContext(
        block_label=block_label,
        reason_code=_RUNTIME_AUTHORING_REASON_CODE,
        runtime_failure_reason=failure_reason,
        runtime_failure_class=failure_class,
        failed_block_status=failed_block_status or None,
        workflow_run_id=run_id,
        repair_instruction=repair_instruction,
    )


def _policy_allows_runtime_authoring_repair(ember_ctx: AgentContext | None) -> bool:
    # Probed rather than dereferenced: both callers are handed an untyped carrier, and the shared
    # resolver in tools.banned_blocks cannot be imported here — tools imports this module.
    capability = getattr(ember_ctx, "authoring_capability", None)
    return isinstance(capability, AuthoringCapability) and capability.code_blocks


def run_id_from_result_data(data: dict[str, Any]) -> str | None:
    run_id = data.get("workflow_run_id")
    return run_id if isinstance(run_id, str) and run_id.strip() else None


def _error_text_requires_stop(ember_ctx: Any, data: dict[str, Any], result: dict[str, Any] | None = None) -> bool:
    if getattr(ember_ctx, "last_test_non_retriable_nav_error", None):
        return True
    text_values = [data.get("failure_reason")]
    if result is not None:
        text_values.append(result.get("error"))
    # A failure in Skyvern's own egress is not a defect in the block, so authoring repair must not
    # rewrite working code to chase it. This is the precedence the terminal-nav condition used to
    # supply for these codes before that condition narrowed to target-owned failures.
    if getattr(ember_ctx, "last_test_proxy_owned_failure", False):
        return True
    text = " ".join(str(value).lower() for value in text_values if value)
    return (
        "browser session not found" in text
        or "no browser context" in text
        or ("session not found" in text and "browser" in text)
        or ("404" in text and "browser session" in text)
    )


def _error_text_requires_ask(data: dict[str, Any], result: dict[str, Any] | None = None) -> bool:
    text_values = [data.get("failure_reason"), data.get("failure_type")]
    if result is not None:
        text_values.append(result.get("error"))
    text = " ".join(str(value).lower() for value in text_values if value)
    return "credential inputs unbound" in text or "missing_credential_or_init" in text


def _pending_state_has_stop_or_ask_precedence(ember_ctx: Any, pending: CodeAuthoringRepairContext) -> bool:
    data = {
        "failure_reason": pending.runtime_failure_reason,
        "failure_type": pending.runtime_failure_class,
    }
    return _error_text_requires_stop(ember_ctx, data) or _error_text_requires_ask(data)


def _result_has_terminal_or_ask_precedence(ember_ctx: Any, data: dict[str, Any], result: dict[str, Any]) -> bool:
    if outside_cancel_from_result(result) is not None:
        return True
    if _error_text_requires_stop(ember_ctx, data, result):
        return True
    if _error_text_requires_ask(data, result):
        return True
    if data.get("failure_type") == "missing_credential_or_init":
        return True
    categories = data.get("failure_categories")
    if not isinstance(categories, list):
        return False
    # Only the challenge branches yield to a clearable challenge. An unreachable sandbox stops the
    # turn whatever else the page happened to be showing.
    challenge_clearable = run_challenge_is_runtime_clearable(ember_ctx, run_id_from_result_data(data))
    for entry in categories:
        if not isinstance(entry, dict):
            continue
        category = entry.get("category")
        if category == "UNRECOVERABLE_TOOL_ERROR" and is_carrier_backed_category_entry(entry):
            return True
        if challenge_clearable:
            continue
        if category == "ANTI_BOT_DETECTION" and is_carrier_backed_category_entry(entry):
            return True
        if trusted_terminal_challenge_category_name(entry):
            return True
    return False


def _matching_bounded_post_run_inspection(ember_ctx: Any, pending: CodeAuthoringRepairContext) -> dict[str, Any] | None:
    evidence = getattr(ember_ctx, "composition_page_evidence", None)
    if not isinstance(evidence, dict):
        return None
    if evidence.get("source_tool") != _INSPECT_PAGE_SOURCE_TOOL:
        clear_runtime_authoring_repair_context(ember_ctx)
        return None
    if evidence.get("observed_after_workflow_run") is not True:
        clear_runtime_authoring_repair_context(ember_ctx)
        return None
    run_id = evidence.get("workflow_run_id")
    if not isinstance(run_id, str) or run_id != pending.workflow_run_id:
        clear_runtime_authoring_repair_context(ember_ctx)
        return None
    if not repair_page_evidence_is_admissible(evidence):
        clear_runtime_authoring_repair_context(ember_ctx)
        return None
    if _post_run_terminal_page_evidence(evidence):
        clear_runtime_authoring_repair_context(ember_ctx)
        return None
    return evidence


def finalize_runtime_authoring_repair_context_from_page_observation(
    ember_ctx: Any,
) -> CodeAuthoringRepairContext | None:
    pending = getattr(ember_ctx, "pending_code_authoring_runtime_repair_context", None)
    if not is_runtime_authoring_repair_context(pending):
        return None
    if pending.reason_code != _RUNTIME_AUTHORING_REASON_CODE:
        return None
    if not _policy_allows_runtime_authoring_repair(ember_ctx) or _pending_state_has_stop_or_ask_precedence(
        ember_ctx, pending
    ):
        clear_runtime_authoring_repair_context(ember_ctx)
        return None
    evidence = _matching_bounded_post_run_inspection(ember_ctx, pending)
    if evidence is None:
        return None
    current_url = evidence.get("current_url") or evidence.get("inspected_url")
    page_title = evidence.get("page_title") or evidence.get("title")
    rendered_value_excerpt = _bounded_runtime_text(
        evidence.get("visible_text_excerpt"), _RENDERED_VALUE_EXCERPT_MAX_CHARS
    )
    page_form_summaries = _runtime_form_summaries(evidence.get("forms"))
    page_value_bindings = _runtime_page_value_bindings(evidence)
    page_result_summaries = _runtime_result_summaries(evidence.get("result_containers"))
    page_action_summaries = _runtime_action_summaries(
        evidence.get("navigation_targets"), evidence.get("clickable_controls")
    )
    page_challenge_summaries = _runtime_summary_list(evidence.get("challenge_controls"), ("text", "disabled"))
    page_obstructions, page_obstruction_omission_notices = _typed_runtime_page_obstructions(evidence)
    page_obstruction_summaries = _runtime_obstruction_summaries(page_obstructions)
    finalized = pending.model_copy(
        update={
            "current_origin": _origin_from_runtime_url(current_url),
            "current_url": _safe_runtime_page_url(current_url),
            "current_title": _bounded_runtime_text(page_title, 160) or None,
            "page_evidence_source": _bounded_runtime_text(evidence.get("source_tool"), 80) or None,
            "observed_after_workflow_run": bool(
                page_form_summaries
                or page_value_bindings
                or page_result_summaries
                or page_action_summaries
                or page_challenge_summaries
                or page_obstructions
                or rendered_value_excerpt
            ),
            "rendered_value_excerpt": rendered_value_excerpt or None,
            "page_form_summaries": page_form_summaries,
            "page_value_bindings": page_value_bindings,
            "page_result_summaries": page_result_summaries,
            "page_action_summaries": page_action_summaries,
            "page_challenge_summaries": page_challenge_summaries,
            "page_obstruction_summaries": page_obstruction_summaries,
            "page_obstructions": page_obstructions,
            "page_obstruction_omission_notices": page_obstruction_omission_notices,
        }
    )
    ember_ctx.last_code_authoring_repair_context = finalized
    ember_ctx.pending_code_authoring_runtime_repair_context = None
    return finalized


def inject_runtime_authoring_repair_context(ember_ctx: Any, result: dict[str, Any]) -> None:
    data = result.get("data")
    if not isinstance(data, dict):
        return
    if _result_has_terminal_or_ask_precedence(ember_ctx, data, result):
        clear_runtime_authoring_repair_context(ember_ctx)
        data.pop("authoring_repair_context", None)
        return
    pending = getattr(ember_ctx, "pending_code_authoring_runtime_repair_context", None)
    if isinstance(pending, CodeAuthoringRepairContext):
        # Only now is the page the run ended on known. A failure class is proven from the step's own code,
        # whatever the test started with.
        ember_ctx.pending_code_authoring_runtime_repair_context = pending.model_copy(
            update={
                "test_lacked_start": not result.get("ok")
                and pending.runtime_failure_class is None
                and lacked_start(data)
            }
        )
    repair_context = finalize_runtime_authoring_repair_context_from_page_observation(ember_ctx)
    if repair_context is None:
        pending = getattr(ember_ctx, "pending_code_authoring_runtime_repair_context", None)
        if not is_runtime_authoring_repair_context(pending):
            return
        if not _policy_allows_runtime_authoring_repair(ember_ctx) or _pending_state_has_stop_or_ask_precedence(
            ember_ctx, pending
        ):
            clear_runtime_authoring_repair_context(ember_ctx)
            data.pop("authoring_repair_context", None)
            return
        repair_context = pending
        ember_ctx.last_code_authoring_repair_context = repair_context
    LOG.info(
        "Injected runtime authoring repair context",
        observed_after_workflow_run=repair_context.observed_after_workflow_run,
        workflow_run_id=repair_context.workflow_run_id,
        page_form_summary_count=len(repair_context.page_form_summaries),
        page_value_binding_count=len(repair_context.page_value_bindings),
        page_result_summary_count=len(repair_context.page_result_summaries),
        page_action_summary_count=len(repair_context.page_action_summaries),
        page_obstruction_summary_count=len(repair_context.page_obstruction_summaries),
        page_obstruction_count=len(repair_context.page_obstructions),
    )
    data["authoring_repair_context"] = repair_context.model_dump(mode="json")
