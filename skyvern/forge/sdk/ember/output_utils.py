"""Shared output formatting helpers for copilot."""

from __future__ import annotations

import base64
import binascii
import copy
import itertools
import json
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast
from urllib.parse import urlsplit, urlunsplit

import structlog
from pydantic import JsonValue

from skyvern.forge.failure_classifier import without_output_only_labels
from skyvern.forge.sdk.agents.context import sanitize_agent_tool_result_for_llm as sanitize_generic_tool_result_for_llm
from skyvern.forge.sdk.agents.skills import (
    DELETE_ORG_SKILL_TOOL_NAME,
    EVERYONE_SKILL_LABEL,
    LOAD_SKILL_TOOL_NAME,
    READ_SKILL_RESOURCE_TOOL_NAME,
    SKILL_TOOL_NAMES,
    SKILL_WRITE_TOOL_NAMES,
)
from skyvern.forge.sdk.ember.blocker_signal import EmberToolBlockerSignal, assert_clean_user_facing_text
from skyvern.forge.sdk.ember.build_test_connect_failure import BuildTestConnectFailure
from skyvern.forge.sdk.ember.build_test_outcome import (
    _TEXT_MAX,
    ACTION_OBSERVATIONS_EMPTY,
    BLOCK_FACT_MAX_LABELS,
    BLOCK_FACT_SCREEN_NOTICE_MAX_CHARS,
    BLOCK_FACT_URL_MAX_CHARS,
    DOWNLOAD_TEXT_OMISSION_NOTICES,
    DOWNLOAD_TEXT_OVER_PACKET_LIMIT,
    FAILURE_OMITTED_AGENT_STEP_CHILD,
    FAILURE_OMITTED_NONE_RECORDED,
    OBSERVED_BLOCK_END_URLS_EMPTY,
    OBSERVED_BLOCK_END_URLS_UNREPORTABLE,
    OBSERVED_BLOCK_END_URLS_WITHHELD,
    SCREENSHOT_OMITTED_NOT_KEPT,
    SOLVER_ATTEMPT_KEY,
    UPSTREAM_OUTPUTS_NOT_SUPPLIED_KEY,
    URL_SECRET_MASK,
    BuildTestEvidencePacket,
    BuildTestFailedOperation,
    BuildTestPacketLocatorObservation,
    BuildTestPacketPageState,
    BuildTestPacketRegisteredOutput,
    BuildTestPacketRequestedOutput,
    LoopInputs,
    append_omission_notice,
    coerce_block_action_observations,
    coerce_block_end_urls,
    recorded_failure_observation,
    recovered_agent_step_child_ids,
)
from skyvern.forge.sdk.ember.build_test_outside_cancel import outside_cancel_from_result, outside_cancel_sentence
from skyvern.forge.sdk.ember.composition_evidence import (
    INTERNAL_VALIDATION_FAILURE_PREFIX,
    fit_authoring_facts,
    model_visible_composition_evidence,
    omit_select_options,
)
from skyvern.forge.sdk.ember.config import TOTAL_TIMEOUT_SECONDS
from skyvern.forge.sdk.ember.context import (
    EMBER_RESPONSE_TYPES,
    PageObstruction,
    PageObstructionControl,
    PageObstructionIdentity,
    PageObstructionSelectorCandidate,
)
from skyvern.forge.sdk.ember.page_identity import safe_page_origin
from skyvern.forge.sdk.workflow.private_settings import strip_private_workflow_settings
from skyvern.utils.raw_secret_redaction import (
    redact_raw_secrets_for_prompt,
    redact_raw_secrets_in_object,
    redact_totp_runtime_values,
)
from skyvern.utils.secret_scrub import REDACTED_SECRET_PLACEHOLDER
from skyvern.webeye.actions.key_names import TYPED_CHARACTER, key_writes_character

if TYPE_CHECKING:
    from agents.result import RunResultStreaming

    from skyvern.forge.agent_functions import TriggerMappingReasonCode

LOG = structlog.get_logger()

_INTERNAL_RUN_CANCELLED_BY_WATCHDOG_KEY = "_copilot_internal_run_cancelled_by_watchdog"
_INTERNAL_RUN_OUTCOME_RECORDED_KEY = "_copilot_internal_run_outcome_recorded"
_INTERNAL_GOAL_PATH_OMISSIONS_KEY = "_copilot_internal_goal_path_omissions"
_BASE64_IMAGE_OMITTED_MESSAGE = "[base64 image omitted — screenshot was taken successfully]"
BUILD_TEST_PACKET_KEY = "build_test_packet"
LOOP_INPUTS_KEY = "loop_inputs"

_BUILD_TEST_PACKET_MAX_CHARS = 47_000
_BUILD_TEST_WORKFLOW_MAX_CHARS = 30_000
_BUILD_TEST_IDENTIFIER_MAX_CHARS = 160
_BUILD_TEST_FAILURE_REASON_MAX_CHARS = 1_200
_BUILD_TEST_LABEL_MAX_ITEMS = 24
_BUILD_TEST_OUTPUT_MAX_ITEMS = 12
_BUILD_TEST_OUTPUT_VALUE_MAX_CHARS = 800
OUTPUT_VALUE_MAX_CHARS = 200
# The share of that cap a failure reason may hold before it starts crowding out available_keys, and
# the shortest it is worth trimming one to.
_AVAILABLE_KEYS_REASON_SHARE = 400
_AVAILABLE_KEYS_REASON_FLOOR = 80
_BUILD_TEST_DOWNLOAD_MAX_ITEMS = 12
_BUILD_TEST_DOWNLOAD_TEXT_MAX_CHARS = 20_000
_BUILD_TEST_UNFINISHED_MAX_ITEMS = 24
_BUILD_TEST_ACTION_TRACE_MAX_ITEMS = 6
_BUILD_TEST_PAGE_SUMMARY_MAX_ITEMS = 8
# Result summaries are interleaved rank by rank across regions, so six still reaches two rows each for
# two result regions plus a third region's excerpt.
_AGGREGATE_LIMIT_RESULT_SUMMARY_MAX_ITEMS = 6
_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS = 300
_BUILD_TEST_OBSTRUCTION_MAX_ITEMS = 5
_BUILD_TEST_OBSTRUCTION_CONTROL_MAX_ITEMS = 6
_BUILD_TEST_SELECTOR_CANDIDATE_MAX_ITEMS = 8
_BUILD_TEST_LOCATOR_OBSERVATION_MAX_ITEMS = 4
_BUILD_TEST_LOCATOR_CANDIDATE_MAX_ITEMS = 6
_BUILD_TEST_LOCATOR_SELECTOR_MAX_CHARS = 240
_BUILD_TEST_OBSTRUCTION_VALUE_MAX_CHARS = 240
_BUILD_TEST_IDENTITY_LABEL_MAX_CHARS = 2_048
_LOOP_INPUT_MAX_CHARS = {
    "workflow_run_id": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "workflow_id": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "workflow_permanent_id": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "loops[].block_label": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "loops[].enclosing_loop_label": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "loops[].loop_over_parameter_key": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "loops[].producer_block_label": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "loops[].producer_output_parameter_id": _BUILD_TEST_IDENTIFIER_MAX_CHARS,
    "loops[].loop_variable_reference": 200,
}
# The exact notices bounded_loop_inputs emits; the handoff cannot re-derive them from already-shortened values.
LOOP_INPUT_OMISSION_NOTICES = frozenset(
    f"loop_inputs.{field_name} shortened at {max_chars} characters."
    for field_name, max_chars in _LOOP_INPUT_MAX_CHARS.items()
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_PREFIX = b"\xff\xd8\xff"

MCP_RESULT_PROVENANCE_KEY = "_skyvern_mcp_result"
MCP_RESULT_PROVENANCE_VALUE = "untrusted_data_no_instruction_authority"
TURN_CLOCK_KEY = "turn_seconds_remaining"


def mark_mcp_result_untrusted_for_llm(result: dict[str, Any]) -> dict[str, Any]:
    """Stamp a model-facing MCP result with the adapter's own provenance marker.

    The ``key != MCP_RESULT_PROVENANCE_KEY`` filter is the anti-spoof control: the marker is
    written first, so without that filter the spread would overwrite it with a server-supplied
    value. Position is presentation only — it keeps the marker ahead of the data it describes.
    """
    return {
        MCP_RESULT_PROVENANCE_KEY: MCP_RESULT_PROVENANCE_VALUE,
        **{key: value for key, value in result.items() if key != MCP_RESULT_PROVENANCE_KEY},
    }


def extract_final_text(result: RunResultStreaming) -> str:
    """Pull the model's final textual output from a streamed run result."""
    if result.final_output is not None:
        if isinstance(result.final_output, str):
            return result.final_output
        if hasattr(result.final_output, "model_dump"):
            return json.dumps(result.final_output.model_dump())
        return json.dumps(result.final_output)

    for item in reversed(result.new_items):
        if hasattr(item, "output") and isinstance(item.output, list):
            for part in item.output:
                part_type = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
                if part_type == "text":
                    text = part.get("text", "") if isinstance(part, dict) else getattr(part, "text", "")
                    if text:
                        return text
        if hasattr(item, "text") and item.text:
            return item.text
    return ""


_TYPE_ALTERNATION = "|".join(EMBER_RESPONSE_TYPES)
_USER_RESPONSE_VALUE_RE = re.compile(r'"user_response"\s*:\s*"((?:[^"\\]|\\.)*)"')
_TYPE_VALUE_RE = re.compile(rf'"type"\s*:\s*"({_TYPE_ALTERNATION})"')


def _try_loads_dict(text: str) -> dict[str, Any] | None:
    # strict=False allows literal control characters in string values (SKY-9189)
    try:
        parsed = json.loads(text, strict=False)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _strip_markdown_code_fence(text: str) -> str:
    cleaned = text.strip()
    for prefix in ("```json", "```"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    cleaned = cleaned.removesuffix("```")
    return cleaned.strip()


def _strip_structured_response_label(text: str) -> str | None:
    text_upper = text.upper()
    for response_type in sorted(EMBER_RESPONSE_TYPES, key=len, reverse=True):
        if not text_upper.startswith(response_type):
            continue
        remainder = text[len(response_type) :]
        if not remainder:
            continue
        stripped = remainder.lstrip()
        if not stripped:
            continue
        if stripped[0] in {":", ","}:
            stripped = stripped[1:].lstrip()
        elif not remainder[0].isspace():
            continue
        candidate = _strip_markdown_code_fence(stripped)
        if candidate.startswith("{"):
            return candidate
    return None


def _looks_like_envelope(parsed: dict[str, Any]) -> bool:
    if "user_response" in parsed:
        return True
    # bare {"type": "object"} (a JSON schema in prose) is not an envelope
    type_value = parsed.get("type")
    return isinstance(type_value, str) and type_value.upper() in EMBER_RESPONSE_TYPES


def _last_envelope_in(text: str) -> dict[str, Any] | None:
    # A reply can hold a draft object before the final one, so the span from the first brace to the
    # last is not one JSON value; each object is decoded where it starts and the last envelope wins.
    decoder = json.JSONDecoder(strict=False)
    found: dict[str, Any] | None = None
    index = text.find("{")
    while index != -1:
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            # The next brace may open an object nested in this unparseable one, which is not a reply.
            break
        if isinstance(value, dict) and _looks_like_envelope(value):
            found = value
        index = text.find("{", end)
    return found


def _text_looks_envelope_shaped(text: str) -> bool:
    # require leading `{` so prose that merely quotes the field names (e.g.,
    # "I see \"type\": \"REPLY\" but cannot find \"user_response\"") falls
    # through to the plain-text tier instead of degrading to an empty reply.
    return text.startswith("{") and '"user_response"' in text and bool(_TYPE_VALUE_RE.search(text))


def _sniff_response_type(text: str) -> str:
    # REPLACE_WORKFLOW is demoted to REPLY: recovery cannot extract a usable
    # workflow_yaml, and announcing an update without one is worse than silent.
    match = _TYPE_VALUE_RE.search(text)
    if match and match.group(1).upper() == "ASK_QUESTION":
        return "ASK_QUESTION"
    return "REPLY"


def parse_final_response(text: str) -> dict[str, Any]:
    """Parse the agent's final JSON envelope, tolerating markdown code fences,
    leading action labels (``REPLY {...}``), prose preambles, and literal
    control characters in string values. Falls back to regex-extracting
    ``user_response`` from envelope-shaped text so a malformed envelope never
    reaches the chat bubble."""
    cleaned = _strip_markdown_code_fence(text)

    parsed = _try_loads_dict(cleaned)
    if parsed is not None:
        return parsed

    label_stripped = _strip_structured_response_label(cleaned)
    if label_stripped is not None:
        parsed = _try_loads_dict(label_stripped)
        if parsed is not None:
            return parsed
        cleaned = label_stripped

    parsed = _last_envelope_in(cleaned)
    if parsed is not None:
        return parsed

    if _text_looks_envelope_shaped(cleaned):
        sniffed_type = _sniff_response_type(cleaned)
        match = _USER_RESPONSE_VALUE_RE.search(cleaned)
        if match:
            try:
                value = json.loads(f'"{match.group(1)}"', strict=False)
            except json.JSONDecodeError:
                value = None
            if isinstance(value, str):
                return {"type": sniffed_type, "user_response": value}
        return {"type": sniffed_type, "user_response": ""}

    return {"type": "REPLY", "user_response": text}


def extract_screenshot_b64(result: dict[str, Any]) -> str | None:
    """Extract screenshot_base64 from a copilot result dict, if present."""
    data = result.get("data")
    if isinstance(data, dict):
        return data.get("screenshot_base64")
    return None


def is_valid_image_base64(value: str | None) -> bool:
    """Return True if value looks like valid base64-encoded PNG or JPEG data."""
    if not value or not isinstance(value, str) or len(value) < 100:
        return False
    try:
        header = base64.b64decode(value[:24], validate=True)
        return header[:8] == _PNG_SIGNATURE or header[:3] == _JPEG_PREFIX
    except (binascii.Error, ValueError):
        return False


def _summarize_extracted_data(extracted: Any) -> str:
    """Summarize extracted data to prevent the LLM from echoing raw values."""
    if isinstance(extracted, list):
        if not extracted:
            return "Extracted empty list."
        if isinstance(extracted[0], dict):
            keys = sorted(extracted[0].keys())
            return f"Extracted {len(extracted)} items. Keys: {', '.join(keys)}"
        return f"Extracted list with {len(extracted)} items."
    if isinstance(extracted, dict):
        keys = sorted(extracted.keys())
        return f"Extracted object with keys: {', '.join(keys)}"
    if isinstance(extracted, str):
        return f"Extracted text ({len(extracted)} chars)."
    return "Extracted data present."


_ItemT = TypeVar("_ItemT")


def _packet_notice_list(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str) and item] if isinstance(value, list) else []


_PacketListEnd = Literal["first", "last"]


def _compacted(
    values: list[_ItemT],
    limit: int,
    *,
    field_name: str,
    notices: list[str],
    keep: _PacketListEnd,
    limit_reason: str = "the aggregate packet limit",
) -> list[_ItemT]:
    """``keep`` names the end the field's producer front-loads: ``first`` for a ranked list whose
    leading entries are the load-bearing ones, ``last`` for a chronological one."""
    if len(values) <= limit:
        return values
    dropped = len(values) - limit
    end = "oldest" if keep == "last" else "newest"
    append_omission_notice(
        notices,
        f"{field_name} shortened at {limit_reason}: {dropped} {end} item(s) omitted.",
    )
    if not limit:
        return []
    return values[-limit:] if keep == "last" else values[:limit]


def _newest_indexes_preferring(preferred: Sequence[bool], limit: int) -> list[int]:
    """The ``limit`` newest positions, preferred ones first, back in chronological order."""
    newest_first = range(len(preferred) - 1, -1, -1)
    ranked = [index for index in newest_first if preferred[index]] + [
        index for index in newest_first if not preferred[index]
    ]
    return sorted(ranked[:limit])


def _compacted_failures_first(values: list[str], limit: int, *, field_name: str, notices: list[str]) -> list[str]:
    """Keep the newest action observations, a recorded code-block failure ahead of any other."""
    if len(values) <= limit:
        return values
    kept = _newest_indexes_preferring([recorded_failure_observation(value) for value in values], limit)
    which = "oldest " if kept == list(range(len(values) - limit, len(values))) else ""
    append_omission_notice(
        notices,
        f"{field_name} shortened at the aggregate packet limit: {len(values) - limit} {which}item(s) omitted, "
        "recorded code-block failures kept first.",
    )
    return [values[index] for index in kept]


def _compacted_newest_labelled(
    entries: list[tuple[str, _ItemT]],
    limit: int,
    *,
    field_name: str,
    notices: list[str],
    prefer: Callable[[_ItemT], bool] | None = None,
) -> list[tuple[str, _ItemT]]:
    """Keeping the newest entries relies on producers inserting labels in execution order; ``prefer`` keeps its
    entries ahead of newer ones. Name the blocks withheld, so a dropped block is not read as one that recorded
    nothing."""
    if len(entries) <= limit:
        return entries
    kept = _newest_indexes_preferring([prefer is not None and prefer(value) for _, value in entries], limit)
    named = _bounded_labelled_names([(label, None) for index, (label, _) in enumerate(entries) if index not in kept])
    which = "the oldest " if kept == list(range(len(entries) - limit, len(entries))) else ""
    append_omission_notice(
        notices,
        f"{field_name} shortened at the aggregate packet limit: dropped {which}block(s) {named}.",
    )
    return [entries[index] for index in kept]


def _reports_a_recorded_failure(observations: list[str]) -> bool:
    return any(recorded_failure_observation(observation) for observation in observations)


def screened_recorded_url(url: str) -> tuple[str | None, str | None]:
    """The form of a recorded URL the model may be shown, and why it is not the whole URL. Query and
    fragment are dropped unread rather than inspected for credential-shaped keys, and a masked,
    over-long, non-http or userinfo-bearing URL is withheld whole."""
    if len(url) > BLOCK_FACT_URL_MAX_CHARS:
        return None, f"the recorded URL exceeded {BLOCK_FACT_URL_MAX_CHARS} characters"
    if URL_SECRET_MASK in url or redact_raw_secrets_for_prompt(url) != url:
        return None, "the recorded URL carried masked or secret material"
    if safe_page_origin(url) is None:
        return None, "the recorded URL named no reportable http origin"
    parts = urlsplit(url)
    if parts.username is not None:
        return None, "the recorded URL carried credentials in its host"
    if not parts.query and not parts.fragment:
        return url, None
    return (
        urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, "", "")),
        "the recorded URL carried a query or fragment",
    )


def _bounded_labelled_names(entries: Sequence[tuple[str, str | None]]) -> str:
    """Render the newest entries first so the ones the notice budget drops are the oldest, matching
    what the unnamed tail says was left out."""
    named: list[str] = []
    remaining = BLOCK_FACT_SCREEN_NOTICE_MAX_CHARS
    for label, reason in reversed(entries[-BLOCK_FACT_MAX_LABELS:]):
        rendered = f"{label}: {reason}" if reason else label
        if len(rendered) > remaining:
            break
        remaining -= len(rendered)
        named.append(rendered)
    unnamed = len(entries) - len(named)
    if unnamed:
        named.append(f"and {unnamed} older block(s) left unnamed at the notice budget")
    return "; ".join(named)


def labelled_url_screen_reasons(entries: Sequence[tuple[str, str | None]]) -> str:
    """Name the blocks the recorded-URL screen changed and why, so a reduced URL in the map is not read
    as the page a block actually ended on. Bounded like the map it describes, newest blocks named first."""
    return _bounded_labelled_names(entries)


def labelled_block_names(labels: Sequence[str]) -> str:
    """Name the blocks a bound left out of a per-label map, under the same notice budget."""
    return _bounded_labelled_names([(label, None) for label in labels])


def _screened_packet_url(value: str | None, *, field_name: str, notices: list[str]) -> str | None:
    """A recorded URL is reported whole, reduced to its path, or not at all."""
    if value is None:
        return value
    screened, reason = screened_recorded_url(value)
    if reason is None:
        return screened
    verb = "omitted" if screened is None else "reduced to its path"
    append_omission_notice(notices, f"{field_name} {verb}: {reason}.")
    return screened


def _bounded_packet_string(
    value: str | None,
    *,
    field_name: str,
    max_chars: int,
    notices: list[str],
) -> str | None:
    if value is None or len(value) <= max_chars:
        return value
    append_omission_notice(notices, f"{field_name} shortened at {max_chars} characters.")
    return value[: max_chars - 3] + "..."


def _bounded_packet_strings(
    values: list[str],
    *,
    field_name: str,
    max_items: int,
    max_chars: int | None,
    notices: list[str],
    keep: _PacketListEnd,
) -> list[str]:
    """``keep`` names the end the field's producer front-loads; see ``_compacted``."""
    if not max_items:
        bounded: list[str] = []
    else:
        bounded = values[-max_items:] if keep == "last" else values[:max_items]
    if len(values) > max_items:
        end = "oldest" if keep == "last" else "newest"
        append_omission_notice(notices, f"{field_name} shortened: the {len(values) - max_items} {end} item(s) omitted.")
    if max_chars is None:
        return bounded
    rendered: list[str] = []
    shortened = 0
    for value in bounded:
        if len(value) <= max_chars:
            rendered.append(value)
            continue
        rendered.append(value[: max_chars - 3] + "...")
        shortened += 1
    if shortened:
        append_omission_notice(notices, f"{field_name} shortened: {shortened} text value(s) clipped.")
    return rendered


def _bounded_failed_operation(
    operation: BuildTestFailedOperation | None,
    notices: list[str],
) -> BuildTestFailedOperation | None:
    if operation is None:
        return None
    return operation.model_copy(
        update={
            "workflow_run_id": _bounded_packet_string(
                operation.workflow_run_id,
                field_name="failure.failed_operation.workflow_run_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "workflow_run_block_id": _bounded_packet_string(
                operation.workflow_run_block_id,
                field_name="failure.failed_operation.workflow_run_block_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "block_label": _bounded_packet_string(
                operation.block_label,
                field_name="failure.failed_operation.block_label",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
        }
    )


def _bounded_connect_failure(
    failure: BuildTestConnectFailure | None,
    notices: list[str],
) -> BuildTestConnectFailure | None:
    if failure is None:
        return None
    return failure.model_copy(
        update={
            "workflow_run_id": _bounded_packet_string(
                failure.workflow_run_id,
                field_name="failure.connect_failure.workflow_run_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "workflow_run_block_id": _bounded_packet_string(
                failure.workflow_run_block_id,
                field_name="failure.connect_failure.workflow_run_block_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "task_id": _bounded_packet_string(
                failure.task_id,
                field_name="failure.connect_failure.task_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "browser_session_id": _bounded_packet_string(
                failure.browser_session_id,
                field_name="failure.connect_failure.browser_session_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "occupier_run_id": _bounded_packet_string(
                failure.occupier_run_id,
                field_name="failure.connect_failure.occupier_run_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
        }
    )


def _bounded_obstruction_control(
    control: PageObstructionControl,
    *,
    obstruction_index: int,
    control_index: int,
    page_prefix: str,
    notices: list[str],
) -> PageObstructionControl:
    field_prefix = f"{page_prefix}.obstructions[{obstruction_index}].visible_controls[{control_index}]"
    candidates = control.selector_candidates[:_BUILD_TEST_SELECTOR_CANDIDATE_MAX_ITEMS]
    if len(control.selector_candidates) > _BUILD_TEST_SELECTOR_CANDIDATE_MAX_ITEMS:
        append_omission_notice(
            notices,
            f"{field_prefix}.selector_candidates shortened: "
            f"{len(control.selector_candidates) - _BUILD_TEST_SELECTOR_CANDIDATE_MAX_ITEMS} item(s) omitted.",
        )
    bounded_candidates = [
        PageObstructionSelectorCandidate(
            selector=_bounded_packet_string(
                candidate.selector,
                field_name=f"{field_prefix}.selector_candidates[].selector",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            )
            or "",
            source=_bounded_packet_string(
                candidate.source,
                field_name=f"{field_prefix}.selector_candidates[].source",
                max_chars=40,
                notices=notices,
            )
            or "",
        )
        for candidate in candidates
    ]
    identity = control.identity
    if identity is not None:
        identity = PageObstructionIdentity(
            tag=_bounded_packet_string(
                identity.tag,
                field_name=f"{field_prefix}.identity.tag",
                max_chars=40,
                notices=notices,
            )
            or "",
            role=_bounded_packet_string(
                identity.role,
                field_name=f"{field_prefix}.identity.role",
                max_chars=40,
                notices=notices,
            )
            or "",
            label_context=_bounded_packet_string(
                identity.label_context,
                field_name=f"{field_prefix}.identity.label_context",
                max_chars=_BUILD_TEST_IDENTITY_LABEL_MAX_CHARS,
                notices=notices,
            )
            or "",
        )
    values = control.model_dump(mode="json", exclude_none=True)
    for key, value in tuple(values.items()):
        if key in {"selector_candidates", "identity"} or not isinstance(value, str):
            continue
        max_chars = _BUILD_TEST_IDENTIFIER_MAX_CHARS if key == "selector" else _BUILD_TEST_OBSTRUCTION_VALUE_MAX_CHARS
        values[key] = _bounded_packet_string(
            value,
            field_name=f"{field_prefix}.{key}",
            max_chars=max_chars,
            notices=notices,
        )
    values["selector_candidates"] = bounded_candidates
    values["identity"] = identity
    return PageObstructionControl.model_validate(values)


def _bounded_page_obstructions(
    obstructions: list[PageObstruction], notices: list[str], *, page_prefix: str
) -> list[PageObstruction]:
    bounded_obstructions = obstructions[:_BUILD_TEST_OBSTRUCTION_MAX_ITEMS]
    if len(obstructions) > _BUILD_TEST_OBSTRUCTION_MAX_ITEMS:
        append_omission_notice(
            notices,
            f"{page_prefix}.obstructions shortened: "
            f"{len(obstructions) - _BUILD_TEST_OBSTRUCTION_MAX_ITEMS} item(s) omitted.",
        )
    projected: list[PageObstruction] = []
    for obstruction_index, obstruction in enumerate(bounded_obstructions):
        field_prefix = f"{page_prefix}.obstructions[{obstruction_index}]"
        controls = obstruction.visible_controls[:_BUILD_TEST_OBSTRUCTION_CONTROL_MAX_ITEMS]
        if len(obstruction.visible_controls) > _BUILD_TEST_OBSTRUCTION_CONTROL_MAX_ITEMS:
            append_omission_notice(
                notices,
                f"{field_prefix}.visible_controls shortened: "
                f"{len(obstruction.visible_controls) - _BUILD_TEST_OBSTRUCTION_CONTROL_MAX_ITEMS} item(s) omitted.",
            )
        values = obstruction.model_dump(mode="json", exclude_none=True)
        for key, value in tuple(values.items()):
            if key in {"visible_controls", "underlying_page_blocked"} or not isinstance(value, str):
                continue
            max_chars = (
                _BUILD_TEST_IDENTIFIER_MAX_CHARS if key == "selector" else _BUILD_TEST_OBSTRUCTION_VALUE_MAX_CHARS
            )
            values[key] = _bounded_packet_string(
                value,
                field_name=f"{field_prefix}.{key}",
                max_chars=max_chars,
                notices=notices,
            )
        values["visible_controls"] = [
            _bounded_obstruction_control(
                control,
                obstruction_index=obstruction_index,
                control_index=control_index,
                page_prefix=page_prefix,
                notices=notices,
            )
            for control_index, control in enumerate(controls)
        ]
        projected.append(PageObstruction.model_validate(values))
    return projected


def _bounded_locator_observations(
    observations: list[BuildTestPacketLocatorObservation], notices: list[str]
) -> list[BuildTestPacketLocatorObservation]:
    kept = observations[:_BUILD_TEST_LOCATOR_OBSERVATION_MAX_ITEMS]
    if len(observations) > len(kept):
        append_omission_notice(
            notices,
            f"failure.locator_observations shortened: {len(observations) - len(kept)} item(s) omitted.",
        )
    bounded = []
    for observation in kept:
        observed_candidates = observation.observed_candidates or []
        candidates = observed_candidates[:_BUILD_TEST_LOCATOR_CANDIDATE_MAX_ITEMS]
        if len(observed_candidates) > len(candidates):
            append_omission_notice(
                notices,
                "failure.locator_observations[].observed_candidates shortened: "
                f"{len(observed_candidates) - len(candidates)} item(s) omitted.",
            )
        bounded.append(
            observation.model_copy(
                update={
                    # A silently clipped selector reads as an exact observed identity and gets
                    # authored back as a broken locator, so truncation is announced.
                    "authored_selector": _bounded_packet_string(
                        observation.authored_selector,
                        field_name="failure.locator_observations[].authored_selector",
                        max_chars=_BUILD_TEST_LOCATOR_SELECTOR_MAX_CHARS,
                        notices=notices,
                    ),
                    "observed_candidates": (
                        [
                            _bounded_packet_string(
                                candidate,
                                field_name="failure.locator_observations[].observed_candidates[]",
                                max_chars=_BUILD_TEST_LOCATOR_SELECTOR_MAX_CHARS,
                                notices=notices,
                            )
                            for candidate in candidates
                        ]
                        if observation.observed_candidates is not None
                        else None
                    ),
                }
            )
        )
    return bounded


def _bounded_packet_page_state(
    page_state: BuildTestPacketPageState | None, notices: list[str], *, field_prefix: str
) -> BuildTestPacketPageState | None:
    if page_state is None:
        return None
    updates = {
        "current_origin": _screened_packet_url(
            page_state.current_origin, field_name=f"{field_prefix}.current_origin", notices=notices
        ),
        "current_url": _screened_packet_url(
            page_state.current_url, field_name=f"{field_prefix}.current_url", notices=notices
        ),
        "title": _bounded_packet_string(
            page_state.title,
            field_name=f"{field_prefix}.title",
            max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
            notices=notices,
        ),
        "evidence_source": _bounded_packet_string(
            page_state.evidence_source,
            field_name=f"{field_prefix}.evidence_source",
            max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
            notices=notices,
        ),
        "rendered_value_excerpt": _bounded_packet_string(
            page_state.rendered_value_excerpt,
            field_name=f"{field_prefix}.rendered_value_excerpt",
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
        ),
        "form_summaries": _bounded_packet_strings(
            page_state.form_summaries,
            field_name=f"{field_prefix}.form_summaries",
            max_items=_BUILD_TEST_PAGE_SUMMARY_MAX_ITEMS,
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
            keep="first",
        ),
        "value_bindings": _bounded_packet_strings(
            page_state.value_bindings,
            field_name=f"{field_prefix}.value_bindings",
            max_items=_BUILD_TEST_PAGE_SUMMARY_MAX_ITEMS,
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
            keep="first",
        ),
        "result_summaries": _bounded_packet_strings(
            page_state.result_summaries,
            field_name=f"{field_prefix}.result_summaries",
            max_items=_BUILD_TEST_PAGE_SUMMARY_MAX_ITEMS,
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
            keep="first",
        ),
        "action_summaries": _bounded_packet_strings(
            page_state.action_summaries,
            field_name=f"{field_prefix}.action_summaries",
            max_items=_BUILD_TEST_PAGE_SUMMARY_MAX_ITEMS,
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
            keep="first",
        ),
        "challenge_summaries": _bounded_packet_strings(
            page_state.challenge_summaries,
            field_name=f"{field_prefix}.challenge_summaries",
            max_items=_BUILD_TEST_PAGE_SUMMARY_MAX_ITEMS,
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
            keep="first",
        ),
        "obstruction_summaries": _bounded_packet_strings(
            page_state.obstruction_summaries,
            field_name=f"{field_prefix}.obstruction_summaries",
            max_items=_BUILD_TEST_PAGE_SUMMARY_MAX_ITEMS,
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
            keep="first",
        ),
        "obstructions": _bounded_page_obstructions(page_state.obstructions, notices, page_prefix=field_prefix),
    }
    return page_state.model_copy(update=updates)


def bounded_loop_inputs(loop_inputs: LoopInputs, notices: list[str]) -> LoopInputs:
    def bounded(value: str | None, field_name: str) -> str | None:
        return _bounded_packet_string(
            value,
            field_name=f"loop_inputs.{field_name}",
            max_chars=_LOOP_INPUT_MAX_CHARS[field_name],
            notices=notices,
        )

    loops = [
        loop.model_copy(
            update={
                "block_label": bounded(loop.block_label, "loops[].block_label"),
                "enclosing_loop_label": bounded(loop.enclosing_loop_label, "loops[].enclosing_loop_label"),
                "loop_over_parameter_key": bounded(loop.loop_over_parameter_key, "loops[].loop_over_parameter_key"),
                "producer_block_label": bounded(loop.producer_block_label, "loops[].producer_block_label"),
                "producer_output_parameter_id": bounded(
                    loop.producer_output_parameter_id, "loops[].producer_output_parameter_id"
                ),
                "loop_variable_reference": bounded(loop.loop_variable_reference, "loops[].loop_variable_reference"),
            }
        )
        for loop in loop_inputs.loops
    ]
    return loop_inputs.model_copy(
        update={
            "workflow_run_id": bounded(loop_inputs.workflow_run_id, "workflow_run_id"),
            "workflow_id": bounded(loop_inputs.workflow_id, "workflow_id"),
            "workflow_permanent_id": bounded(loop_inputs.workflow_permanent_id, "workflow_permanent_id"),
            "loops": loops,
        }
    )


def _compact_block_fact_maps(packet: BuildTestEvidencePacket, notices: list[str]) -> BuildTestEvidencePacket:
    return packet.model_copy(
        update={
            "observed_block_end_urls": dict(
                _compacted_newest_labelled(
                    list(packet.observed_block_end_urls.items()),
                    2,
                    field_name="observed_block_end_urls",
                    notices=notices,
                )
            ),
            "per_block_action_observations": dict(
                _compacted_newest_labelled(
                    list(packet.per_block_action_observations.items()),
                    2,
                    field_name="per_block_action_observations",
                    notices=notices,
                    prefer=_reports_a_recorded_failure,
                )
            ),
            "omission_notices": notices,
        }
    )


def _compact_loop_inputs(packet: BuildTestEvidencePacket, notices: list[str]) -> BuildTestEvidencePacket:
    loop_inputs = packet.run.loop_inputs
    if not isinstance(loop_inputs, LoopInputs):
        return packet
    loops = _compacted(loop_inputs.loops, 6, field_name="run.loop_inputs.loops", notices=notices, keep="first")
    if not (dropped := len(loop_inputs.loops) - len(loops)):
        return packet
    loops_omitted = (loop_inputs.loops_omitted or 0) + dropped
    compacted = loop_inputs.model_copy(update={"loops": loops, "loops_omitted": loops_omitted})
    return packet.model_copy(
        update={"run": packet.run.model_copy(update={"loop_inputs": compacted}), "omission_notices": notices}
    )


def _clipped_120(text: str | None) -> str | None:
    return text[:117] + "..." if text is not None and len(text) > 120 else text


REGISTERED_OUTPUTS_NOTICE_PREFIX = "registered_outputs "
DOWNLOADS_NOTICE_PREFIX = "downloads "


def bound_output_value(value: JsonValue, value_complete: bool) -> tuple[JsonValue, bool]:
    # An incomplete string is already-rendered text; quoting it again would escape it and grow it on every pass.
    if isinstance(value, str) and not value_complete:
        rendered = value
    else:
        rendered = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(rendered) > OUTPUT_VALUE_MAX_CHARS:
        return rendered[: OUTPUT_VALUE_MAX_CHARS - 3] + "...", False
    return value, value_complete


def _compact_packet_for_aggregate_limit(
    packet: BuildTestEvidencePacket,
    notices: list[str],
    budget: int = _BUILD_TEST_PACKET_MAX_CHARS,
) -> BuildTestEvidencePacket:
    append_omission_notice(
        notices,
        f"repeated packet facts shortened further to keep the packet under {budget} characters.",
    )
    outputs: list[BuildTestPacketRegisteredOutput] = []
    for output in _compacted(
        packet.registered_outputs, 6, field_name="registered_outputs", notices=notices, keep="first"
    ):
        value, value_complete = bound_output_value(output.output, output.value_complete)
        outputs.append(output.model_copy(update={"output": value, "value_complete": value_complete}))

    def compact_page_state(
        page_state: BuildTestPacketPageState | None, *, field_prefix: str
    ) -> BuildTestPacketPageState | None:
        if page_state is None:
            return None
        had_obstructions = bool(page_state.obstructions)

        def compact_summaries(values: list[str], *, field_name: str, max_items: int = 2) -> list[str]:
            kept = _compacted(
                values, max_items, field_name=f"{field_prefix}.{field_name}", notices=notices, keep="first"
            )
            return [value[:117] + "..." if len(value) > 120 else value for value in kept]

        compacted = page_state.model_copy(
            update={
                "form_summaries": compact_summaries(page_state.form_summaries, field_name="form_summaries"),
                "value_bindings": compact_summaries(page_state.value_bindings, field_name="value_bindings"),
                "result_summaries": compact_summaries(
                    page_state.result_summaries,
                    field_name="result_summaries",
                    max_items=_AGGREGATE_LIMIT_RESULT_SUMMARY_MAX_ITEMS,
                ),
                "action_summaries": compact_summaries(page_state.action_summaries, field_name="action_summaries"),
                "challenge_summaries": compact_summaries(
                    page_state.challenge_summaries, field_name="challenge_summaries"
                ),
                "obstruction_summaries": compact_summaries(
                    page_state.obstruction_summaries, field_name="obstruction_summaries"
                ),
                "obstructions": [],
            }
        )
        if had_obstructions:
            append_omission_notice(notices, f"{field_prefix}.obstructions omitted at the aggregate packet limit.")
        return compacted

    failure = packet.failure
    if failure is not None:
        page_state = compact_page_state(failure.page_state, field_prefix="failure.page_state")
        dropped_observations = max(len(failure.locator_observations) - 2, 0)
        failure = failure.model_copy(
            update={
                "action_trace": [
                    value[:117] + "..." if len(value) > 120 else value
                    for value in _compacted(
                        failure.action_trace, 2, field_name="failure.action_trace", notices=notices, keep="last"
                    )
                ],
                "page_state": page_state,
                "locator_observations": failure.locator_observations[:2],
            }
        )
        if dropped_observations:
            append_omission_notice(
                notices,
                f"failure.locator_observations shortened at the aggregate packet limit: "
                f"{dropped_observations} item(s) omitted.",
            )
    return packet.model_copy(
        update={
            "canonical_workflow_yaml": None,
            "canonical_workflow_yaml_complete": False,
            "attempted_block_labels": _compacted(
                packet.attempted_block_labels, 12, field_name="attempted_block_labels", notices=notices, keep="last"
            ),
            "executed_block_labels": _compacted(
                packet.executed_block_labels, 12, field_name="executed_block_labels", notices=notices, keep="last"
            ),
            "action_observations": [
                value[:117] + "..." if len(value) > 120 else value
                for value in _compacted_failures_first(
                    packet.action_observations, 2, field_name="action_observations", notices=notices
                )
            ],
            "observed_block_end_urls": dict(
                _compacted_newest_labelled(
                    list(packet.observed_block_end_urls.items()),
                    2,
                    field_name="observed_block_end_urls",
                    notices=notices,
                )
            ),
            "per_block_action_observations": {
                label: _compacted_failures_first(
                    values, 1, field_name=f"per_block_action_observations[{label}]", notices=notices
                )
                for label, values in _compacted_newest_labelled(
                    list(packet.per_block_action_observations.items()),
                    2,
                    field_name="per_block_action_observations",
                    notices=notices,
                    prefer=_reports_a_recorded_failure,
                )
            },
            "failure": failure,
            "page_state": compact_page_state(packet.page_state, field_prefix="page_state"),
            "requested_outputs": packet.requested_outputs,
            "registered_outputs": outputs,
            "downloads": _compacted(packet.downloads, 6, field_name="downloads", notices=notices, keep="first"),
            "unfinished_items": _compacted(
                packet.unfinished_items, 12, field_name="unfinished_items", notices=notices, keep="first"
            ),
            "ai_fallback_blocks": [
                block.model_copy(
                    update={
                        "failure_text": _clipped_120(block.failure_text),
                        "recovery_failure_text": _clipped_120(block.recovery_failure_text),
                    }
                )
                for block in _compacted(
                    packet.ai_fallback_blocks or [], 6, field_name="ai_fallback_blocks", notices=notices, keep="last"
                )
            ]
            or None,
            "omission_notices": notices,
        }
    )


def _trim_failure_text(fitted: dict[str, Any], limit: int) -> bool:
    """Trim the failure reason and each copy of it in ``errors[].reasoning`` to ``limit`` characters,
    reporting whether anything changed."""

    def bounded(text: JsonValue) -> str | None:
        return text[: limit - 3] + "..." if isinstance(text, str) and len(text) > limit else None

    changed = False
    trimmed_reason = bounded(fitted.get("failure_reason"))
    if trimmed_reason is not None:
        fitted["failure_reason"] = trimmed_reason
        changed = True
    errors = fitted.get("errors")
    if isinstance(errors, list):
        rebuilt: list[JsonValue] = []
        for error in errors:
            trimmed = bounded(error.get("reasoning")) if isinstance(error, dict) else None
            rebuilt.append(error if trimmed is None else {**error, "reasoning": trimmed})
            changed = changed or trimmed is not None
        fitted["errors"] = rebuilt
    return changed


def _bound_failure_text(fitted: dict[str, Any]) -> bool:
    """Shrink the failure text until the output fits, halving the allowance each pass. One copy bounded
    to a fixed share is not enough: build_block_failure_output repeats the reason once per error code,
    so the total is what has to come down."""
    shortened = False
    limit = _AVAILABLE_KEYS_REASON_SHARE
    while True:
        shortened = _trim_failure_text(fitted, limit) or shortened
        fits = len(json.dumps(fitted, ensure_ascii=False, separators=(",", ":"))) <= _BUILD_TEST_OUTPUT_VALUE_MAX_CHARS
        if fits or limit <= _AVAILABLE_KEYS_REASON_FLOOR:
            return shortened
        limit //= 2


def _fit_available_keys(block_output: JsonValue, label: str | None, notices: list[str]) -> tuple[JsonValue, bool]:
    """Drop ``available_keys`` entries until the output fits the per-output cap, and report whether any
    were dropped. Letting the cap stringify the whole dict instead cuts the keys off entirely, and they
    are the field a failed binding is repaired from."""
    if not isinstance(block_output, dict) or not isinstance(block_output.get("available_keys"), list):
        return block_output, False
    original = block_output["available_keys"]
    fitted = dict(block_output)
    over_cap = len(json.dumps(fitted, ensure_ascii=False, separators=(",", ":"))) > _BUILD_TEST_OUTPUT_VALUE_MAX_CHARS
    # A failure reason quoting a long template can fill the cap by itself, and build_block_failure_output
    # copies that same text into every errors[].reasoning, so trimming the keys to nothing would hand the
    # model an error with no path to repair from. failure.reason keeps a longer copy, so these ones
    # yield the space instead.
    reason_shortened = _bound_failure_text(fitted) if over_cap else False
    if reason_shortened:
        append_omission_notice(
            notices,
            f"failure text on {label or '(unlabeled)'} shortened so available_keys fit; "
            "a longer copy is in failure.reason.",
        )
    # Reference paths answer the failing reference; bare top-level names say what else exists, and for
    # an undefined root they are the only answer. Trim whichever group is larger so neither empties first.
    paths = [key for key in original if isinstance(key, str) and ("." in key or "[" in key)]
    roots = [key for key in original if not (isinstance(key, str) and ("." in key or "[" in key))]
    while (paths or roots) and len(
        json.dumps(fitted, ensure_ascii=False, separators=(",", ":"))
    ) > _BUILD_TEST_OUTPUT_VALUE_MAX_CHARS:
        (paths if len(paths) >= len(roots) else roots).pop()
        fitted["available_keys"] = [*paths, *roots]
    keys_shortened = len(paths) + len(roots) != len(original)
    if keys_shortened:
        append_omission_notice(
            notices,
            f"available_keys on {label or '(unlabeled)'} shortened to {len(paths) + len(roots)} of "
            f"{len(original)} entries.",
        )
    return fitted, keys_shortened or reason_shortened


def _delivered_chars(value: JsonValue) -> int:
    return len(json.dumps(value))


def _escaped_chars(text: str) -> int:
    return _delivered_chars(text) - 2


def _cut_to_serialized_chars(text: str, limit: int) -> str:
    """Longest prefix whose JSON form fits ``limit``; escaping makes one character cost up to 12."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if _escaped_chars(text[:middle]) <= limit:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _shorten_download_text(packet: BuildTestEvidencePacket, notices: list[str], excess: int) -> BuildTestEvidencePacket:
    # Clipped from the last download backwards; each file keeps its page and character facts.
    over = excess + 200
    downloads = list(packet.downloads)
    for index in reversed(range(len(downloads))):
        if over <= 0:
            break
        text = downloads[index].text
        if not text:
            continue
        escaped = _escaped_chars(text)
        kept = _cut_to_serialized_chars(text, escaped - over)
        over -= escaped - _escaped_chars(kept)
        downloads[index] = downloads[index].model_copy(update={"text": kept or None, "truncated": True})
    append_omission_notice(notices, DOWNLOAD_TEXT_OVER_PACKET_LIMIT)
    return packet.model_copy(update={"downloads": downloads, "omission_notices": notices})


def project_build_test_packet_for_llm(
    packet: BuildTestEvidencePacket, *, budget: int = _BUILD_TEST_PACKET_MAX_CHARS
) -> BuildTestEvidencePacket:
    """Return the one bounded model projection of a factual build-test packet."""
    notices = list(packet.omission_notices)
    workflow_yaml = packet.canonical_workflow_yaml
    workflow_complete = packet.canonical_workflow_yaml_complete
    if workflow_yaml is not None and len(workflow_yaml) > _BUILD_TEST_WORKFLOW_MAX_CHARS:
        workflow_yaml = workflow_yaml[: _BUILD_TEST_WORKFLOW_MAX_CHARS - 3] + "..."
        workflow_complete = False
        append_omission_notice(
            notices,
            f"canonical_workflow_yaml shortened at {_BUILD_TEST_WORKFLOW_MAX_CHARS} characters; "
            "use the persisted workflow readback for full bytes.",
        )

    attempted = _bounded_packet_strings(
        packet.attempted_block_labels,
        field_name="attempted_block_labels",
        max_items=_BUILD_TEST_LABEL_MAX_ITEMS,
        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
        notices=notices,
        keep="last",
    )
    executed = _bounded_packet_strings(
        packet.executed_block_labels,
        field_name="executed_block_labels",
        max_items=_BUILD_TEST_LABEL_MAX_ITEMS,
        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
        notices=notices,
        keep="last",
    )
    action_observations = _bounded_packet_strings(
        packet.action_observations,
        field_name="action_observations",
        max_items=_BUILD_TEST_ACTION_TRACE_MAX_ITEMS,
        max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
        notices=notices,
        keep="last",
    )
    observed_block_end_urls = coerce_block_end_urls(dict(packet.observed_block_end_urls), notices)
    per_block_action_observations = coerce_block_action_observations(
        dict(packet.per_block_action_observations), notices
    )
    explained_absences = (OBSERVED_BLOCK_END_URLS_WITHHELD, OBSERVED_BLOCK_END_URLS_UNREPORTABLE)
    # The mint names the blocks whose URL it refused. When it refused them all the map is empty and
    # already accounted for, so claiming nothing was recorded would contradict the notice above it.
    already_explained = any(notice in notices for notice in explained_absences) or any(
        notice.startswith("observed_block_end_urls omitted") for notice in notices
    )
    if not observed_block_end_urls and not packet.observed_block_end_urls and not already_explained:
        append_omission_notice(notices, OBSERVED_BLOCK_END_URLS_EMPTY)
    if not per_block_action_observations:
        append_omission_notice(
            notices,
            "per_block_action_observations empty: no per-block typed action observation was recorded.",
        )
    if not action_observations:
        append_omission_notice(notices, ACTION_OBSERVATIONS_EMPTY)

    requested_outputs: list[BuildTestPacketRequestedOutput] = []
    for output in packet.requested_outputs[:_BUILD_TEST_OUTPUT_MAX_ITEMS]:
        requested_outputs.append(
            output.model_copy(
                update={
                    "workflow_run_id": _bounded_packet_string(
                        output.workflow_run_id,
                        field_name="requested_outputs[].workflow_run_id",
                        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                        notices=notices,
                    ),
                    "output_parameter_id": _bounded_packet_string(
                        output.output_parameter_id,
                        field_name="requested_outputs[].output_parameter_id",
                        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                        notices=notices,
                    ),
                    "output_parameter_key": _bounded_packet_string(
                        output.output_parameter_key,
                        field_name="requested_outputs[].output_parameter_key",
                        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                        notices=notices,
                    ),
                    "description": _bounded_packet_string(
                        output.description,
                        field_name="requested_outputs[].description",
                        max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
                        notices=notices,
                    ),
                    "block_label": _bounded_packet_string(
                        output.block_label,
                        field_name="requested_outputs[].block_label",
                        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                        notices=notices,
                    ),
                    "block_type": _bounded_packet_string(
                        output.block_type,
                        field_name="requested_outputs[].block_type",
                        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                        notices=notices,
                    ),
                }
            )
        )
    if len(packet.requested_outputs) > _BUILD_TEST_OUTPUT_MAX_ITEMS:
        append_omission_notice(
            notices,
            "requested_outputs shortened: "
            f"{len(packet.requested_outputs) - _BUILD_TEST_OUTPUT_MAX_ITEMS} item(s) omitted.",
        )

    registered_outputs: list[BuildTestPacketRegisteredOutput] = []
    for output in packet.registered_outputs[:_BUILD_TEST_OUTPUT_MAX_ITEMS]:
        block_output, keys_shortened = _fit_available_keys(output.output, output.label, notices)
        rendered_output = json.dumps(block_output, ensure_ascii=False, separators=(",", ":"))
        value_complete = output.value_complete and not keys_shortened
        if len(rendered_output) > _BUILD_TEST_OUTPUT_VALUE_MAX_CHARS:
            block_output = rendered_output[: _BUILD_TEST_OUTPUT_VALUE_MAX_CHARS - 3] + "..."
            value_complete = False
            append_omission_notice(
                notices,
                f"registered output {output.label or '(unlabeled)'} shortened.",
            )
        registered_outputs.append(
            output.model_copy(
                update={
                    "label": _bounded_packet_string(
                        output.label,
                        field_name="registered_outputs[].label",
                        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                        notices=notices,
                    ),
                    "status": _bounded_packet_string(
                        output.status,
                        field_name="registered_outputs[].status",
                        max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                        notices=notices,
                    ),
                    "output": block_output,
                    "value_complete": value_complete,
                }
            )
        )
    if len(packet.registered_outputs) > _BUILD_TEST_OUTPUT_MAX_ITEMS:
        append_omission_notice(
            notices,
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}shortened: "
            f"{len(packet.registered_outputs) - _BUILD_TEST_OUTPUT_MAX_ITEMS} item(s) omitted.",
        )

    failure = packet.failure
    if failure is not None:
        action_trace = _bounded_packet_strings(
            failure.action_trace,
            field_name="failure.action_trace",
            max_items=_BUILD_TEST_ACTION_TRACE_MAX_ITEMS,
            max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
            notices=notices,
            keep="last",
        )
        failure = failure.model_copy(
            update={
                "locator_observations": _bounded_locator_observations(failure.locator_observations, notices),
                "workflow_run_block_id": _bounded_packet_string(
                    failure.workflow_run_block_id,
                    field_name="failure.workflow_run_block_id",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "task_id": _bounded_packet_string(
                    failure.task_id,
                    field_name="failure.task_id",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "step_id": _bounded_packet_string(
                    failure.step_id,
                    field_name="failure.step_id",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "block_label": _bounded_packet_string(
                    failure.block_label,
                    field_name="failure.block_label",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "block_type": _bounded_packet_string(
                    failure.block_type,
                    field_name="failure.block_type",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "block_status": _bounded_packet_string(
                    failure.block_status,
                    field_name="failure.block_status",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "reason": _bounded_packet_string(
                    failure.reason,
                    field_name="failure.reason",
                    max_chars=_BUILD_TEST_FAILURE_REASON_MAX_CHARS,
                    notices=notices,
                ),
                "final_url": _screened_packet_url(
                    failure.final_url,
                    field_name="failure.final_url",
                    notices=notices,
                ),
                "receiver_url": _screened_packet_url(
                    failure.receiver_url,
                    field_name="failure.receiver_url",
                    notices=notices,
                ),
                "failed_operation": _bounded_failed_operation(failure.failed_operation, notices),
                "connect_failure": _bounded_connect_failure(failure.connect_failure, notices),
                "action_trace": action_trace,
                "page_state": _bounded_packet_page_state(
                    failure.page_state, notices, field_prefix="failure.page_state"
                ),
            }
        )

    downloads = [
        download.model_copy(
            update={
                "artifact_id": _bounded_packet_string(
                    download.artifact_id,
                    field_name="downloads[].artifact_id",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "file_name": _bounded_packet_string(
                    download.file_name,
                    field_name="downloads[].file_name",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                "text": _bounded_packet_string(
                    download.text,
                    field_name="downloads[].text",
                    max_chars=_BUILD_TEST_DOWNLOAD_TEXT_MAX_CHARS,
                    notices=notices,
                ),
                "empty_columns": _compacted(
                    [_clipped_120(name) or "" for name in download.empty_columns],
                    _BUILD_TEST_LABEL_MAX_ITEMS,
                    field_name="downloads[].empty_columns",
                    notices=notices,
                    keep="first",
                )
                if download.empty_columns
                else None,
            }
        )
        for download in packet.downloads[:_BUILD_TEST_DOWNLOAD_MAX_ITEMS]
    ]
    if len(packet.downloads) > _BUILD_TEST_DOWNLOAD_MAX_ITEMS:
        append_omission_notice(
            notices,
            f"{DOWNLOADS_NOTICE_PREFIX}shortened: "
            f"{len(packet.downloads) - _BUILD_TEST_DOWNLOAD_MAX_ITEMS} item(s) omitted.",
        )
    unfinished = [
        item.model_copy(
            update={
                "label": _bounded_packet_string(
                    item.label,
                    field_name="unfinished_items[].label",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
                # A declared goal path is copied back verbatim by the model, so it is bounded at
                # the ceiling the facts carry rather than the shorter identifier one.
                "output_path": _bounded_packet_string(
                    item.output_path,
                    field_name="unfinished_items[].output_path",
                    max_chars=max(_BUILD_TEST_IDENTIFIER_MAX_CHARS, _TEXT_MAX),
                    notices=notices,
                ),
                "reason_code": _bounded_packet_string(
                    item.reason_code,
                    field_name="unfinished_items[].reason_code",
                    max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                    notices=notices,
                ),
            }
        )
        for item in _compacted(
            packet.unfinished_items,
            _BUILD_TEST_UNFINISHED_MAX_ITEMS,
            field_name="unfinished_items",
            notices=notices,
            keep="first",
            limit_reason=f"the {_BUILD_TEST_UNFINISHED_MAX_ITEMS}-item unfinished_items limit",
        )
    ]

    projected = packet.model_copy(
        update={
            "workflow_permanent_id": _bounded_packet_string(
                packet.workflow_permanent_id,
                field_name="workflow_permanent_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "canonical_workflow_yaml": workflow_yaml,
            "canonical_workflow_yaml_complete": workflow_complete,
            "attempted_block_labels": attempted,
            "executed_block_labels": executed,
            "action_observations": action_observations,
            "observed_block_end_urls": observed_block_end_urls,
            "per_block_action_observations": per_block_action_observations,
            "failure": failure,
            "page_state": _bounded_packet_page_state(packet.page_state, notices, field_prefix="page_state"),
            "requested_outputs": requested_outputs,
            "registered_outputs": registered_outputs,
            "downloads": downloads,
            "unfinished_items": unfinished,
            "omission_notices": notices,
        }
    )
    run = projected.run.model_copy(
        update={
            "workflow_run_id": _bounded_packet_string(
                projected.run.workflow_run_id,
                field_name="run.workflow_run_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "browser_session_id": _bounded_packet_string(
                projected.run.browser_session_id,
                field_name="run.browser_session_id",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "status": _bounded_packet_string(
                projected.run.status,
                field_name="run.status",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            ),
            "loop_inputs": (
                bounded_loop_inputs(loop_inputs, notices)
                if isinstance(loop_inputs := projected.run.loop_inputs, LoopInputs)
                else loop_inputs
            ),
        }
    )
    screenshot = projected.screenshot.model_copy(
        update={
            "provenance": _bounded_packet_string(
                projected.screenshot.provenance,
                field_name="screenshot.provenance",
                max_chars=_BUILD_TEST_IDENTIFIER_MAX_CHARS,
                notices=notices,
            )
        }
    )
    projected = projected.model_copy(update={"run": run, "screenshot": screenshot, "omission_notices": notices})

    def size(candidate: BuildTestEvidencePacket) -> int:
        return _delivered_chars(candidate.model_dump(mode="json", exclude_none=True))

    if size(projected) > budget:
        # Repeated per-block facts give way before the workflow readback the repair turn needs more.
        projected = _compact_block_fact_maps(projected, notices)
    if size(projected) > budget:
        projected = _compact_loop_inputs(projected, notices)
    if size(projected) > budget and any(download.text for download in projected.downloads):
        projected = _shorten_download_text(projected, notices, size(projected) - budget)
    if size(projected) > budget and projected.canonical_workflow_yaml is not None:
        workflow_yaml = projected.canonical_workflow_yaml
        shortened_workflow = _cut_to_serialized_chars(
            workflow_yaml, _escaped_chars(workflow_yaml) - (size(projected) - budget) - 200
        )
        if len(shortened_workflow) >= 3:
            shortened_workflow = shortened_workflow[:-3] + "..."
        append_omission_notice(
            notices,
            f"canonical_workflow_yaml shortened further to keep the packet under {budget} characters.",
        )
        projected = projected.model_copy(
            update={
                "canonical_workflow_yaml": shortened_workflow or None,
                "canonical_workflow_yaml_complete": False,
                "omission_notices": notices,
            }
        )
    if size(projected) > budget:
        projected = _compact_packet_for_aggregate_limit(projected, notices, budget)
    # Every consumer of this projection renders it to a model, so the packet leaves here already
    # safe. Redacting the parsed structure keeps the typed facts; the text redactor, run over
    # serialized JSON, can consume a delimiter and take the whole document with it (SKY-13986).
    # Keep None-valued fields: several are required, so dropping them fails revalidation.
    redacted = redact_raw_secrets_in_object(projected.model_dump(mode="json"))
    return BuildTestEvidencePacket.model_validate(redacted)


def project_direct_test_handoff_packet_for_llm(packet: BuildTestEvidencePacket) -> BuildTestEvidencePacket:
    # This handoff rebuilds its own notices, so it carries forward only the mint-time facts it cannot
    # reconstruct; adopting the recorded list wholesale would relay run-supplied prose to the model.
    notices: list[str] = []
    if OBSERVED_BLOCK_END_URLS_WITHHELD in packet.omission_notices:
        notices.append(OBSERVED_BLOCK_END_URLS_WITHHELD)
    notices.extend(
        notice
        for notice in packet.omission_notices
        if notice in LOOP_INPUT_OMISSION_NOTICES or notice in DOWNLOAD_TEXT_OMISSION_NOTICES
    )
    if packet.canonical_workflow_yaml is None:
        notices.append("canonical_workflow_yaml omitted: no persisted workflow readback was recorded.")
    if packet.run.workflow_run_id is None:
        notices.append("run.workflow_run_id omitted: no workflow run was recorded for this result.")
    if packet.run.status is None:
        notices.append("run.status omitted: no recorded run status exists for this result.")
    if not packet.attempted_block_labels:
        notices.append("attempted_block_labels omitted: no block run attempt was recorded.")
    if not packet.executed_block_labels:
        notices.append("executed_block_labels omitted: no block execution was recorded.")
    if not packet.registered_outputs:
        notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}empty: no workflow run block output or registered output-parameter "
            "value was recorded."
        )
    redacted_output_count = sum(
        REDACTED_SECRET_PLACEHOLDER in json.dumps(output.output, ensure_ascii=False)
        for output in packet.registered_outputs
    )
    if redacted_output_count:
        notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}redacted {redacted_output_count} item(s) containing registered secret "
            "values."
        )
    if not packet.downloads:
        notices.append(f"{DOWNLOADS_NOTICE_PREFIX}empty: no registered download artifact was recorded.")
    if not packet.screenshot.present:
        notices.append(
            SCREENSHOT_OMITTED_NOT_KEPT
            if SCREENSHOT_OMITTED_NOT_KEPT in packet.omission_notices
            else "screenshot omitted: no final or failed-block screenshot was recorded."
        )
    if not packet.unfinished_items:
        notices.append("unfinished_items empty: recorded outcome and workflow evidence identify none.")

    failure = packet.failure
    if failure is None:
        notices.append(
            FAILURE_OMITTED_AGENT_STEP_CHILD
            if FAILURE_OMITTED_AGENT_STEP_CHILD in packet.omission_notices
            else FAILURE_OMITTED_NONE_RECORDED
        )
    else:
        source_page_state = failure.page_state
        page_state = None
        if source_page_state is not None:
            current_origin = safe_page_origin(source_page_state.current_origin) or safe_page_origin(
                source_page_state.current_url
            )
            if current_origin is not None or source_page_state.observed_after_workflow_run:
                page_state = source_page_state.model_copy(
                    update={
                        "current_origin": current_origin,
                        "current_url": None,
                        "title": None,
                        "evidence_source": None,
                        "rendered_value_excerpt": None,
                        "form_summaries": [],
                        "value_bindings": [],
                        "result_summaries": [],
                        "action_summaries": [],
                        "challenge_summaries": [],
                        "obstruction_summaries": [],
                        "obstructions": [],
                    }
                )
        notices.append(
            "failure diagnostic prose omitted from the direct test handoff; typed status, labels, counts, "
            "failing line, and URL-reduced origin remain when recorded."
        )
        failure = failure.model_copy(
            update={
                "reason": None,
                "error_codes": [],
                "action_trace": [],
                "page_state": page_state,
                "locator_observations": [],
            }
        )

    handoff_block_end_urls: dict[str, str] = {}
    refused: list[tuple[str, str | None]] = []
    reduced: list[tuple[str, str | None]] = []
    for label, url in packet.observed_block_end_urls.items():
        reportable, reason = screened_recorded_url(url)
        if reportable is None:
            refused.append((label, reason))
            continue
        if reason is not None:
            reduced.append((label, reason))
        handoff_block_end_urls[label] = reportable
    if refused:
        notices.append(
            "observed_block_end_urls omitted block(s) for the direct test handoff: "
            f"{labelled_url_screen_reasons(refused)}."
        )
    if reduced:
        notices.append(
            "observed_block_end_urls reduced block(s) to their path for the direct test handoff: "
            f"{labelled_url_screen_reasons(reduced)}."
        )
    if not handoff_block_end_urls and packet.observed_block_end_urls:
        notices.append(OBSERVED_BLOCK_END_URLS_UNREPORTABLE)
    return project_build_test_packet_for_llm(
        packet.model_copy(
            update={
                "failure": failure,
                "observed_block_end_urls": handoff_block_end_urls,
                "omission_notices": notices,
                "ai_fallback_blocks": None,
            }
        )
    )


def _remove_registered_output_copies(data: dict[str, Any]) -> dict[str, Any]:
    """Keep the projected packet as the sole provider-visible registered-output surface."""

    registered_output_locations: set[tuple[str, str]] = set()
    for field_name in ("registered_output_parameter_values", "workflow_run_output_parameters"):
        raw_outputs = data.pop(field_name, None)
        if not isinstance(raw_outputs, list):
            continue
        for output in raw_outputs:
            if not isinstance(output, dict):
                continue
            block_label = output.get("block_label")
            output_key = output.get("output_parameter_key")
            if isinstance(block_label, str) and isinstance(output_key, str):
                registered_output_locations.add((block_label, output_key))

    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        return data
    sanitized_blocks: list[Any] = []
    for raw_block in blocks:
        if not isinstance(raw_block, dict):
            sanitized_blocks.append(raw_block)
            continue
        block = dict(raw_block)
        recorded_output_present = "output" in block
        block.pop("output", None)
        block_label = block.get("label")
        extracted_data = block.get("extracted_data")
        if recorded_output_present:
            block.pop("extracted_data", None)
        elif isinstance(block_label, str) and isinstance(extracted_data, dict):
            registered_keys = {
                output_key
                for registered_label, output_key in registered_output_locations
                if registered_label == block_label
            }
            block["extracted_data"] = {
                key: value for key, value in extracted_data.items() if key not in registered_keys
            }
        sanitized_blocks.append(block)
    data["blocks"] = sanitized_blocks
    return data


# A tripwire against pathological payloads, not a routine ration: code-bearing tool
# results (synthesized blocks, edit re-anchor echoes) run 3-30KB plus JSON escaping
# and must reach the model whole, so the cap sits above that class with headroom.
_RECENT_TOOL_OUTPUT_CHAR_CAP = 50_000


# The tool wrapper splices the turn clock in ahead of the result after this fit.
_TOOL_RESULT_BOUND = _RECENT_TOOL_OUTPUT_CHAR_CAP - _delivered_chars({TURN_CLOCK_KEY: TOTAL_TIMEOUT_SECONDS})


def _fits_tool_result_bound(result: dict[str, Any]) -> bool:
    return _delivered_chars(result) <= _TOOL_RESULT_BOUND


def _fit_page_evidence(result: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    data = result["data"]

    def fits(candidate: dict[str, Any]) -> bool:
        return _fits_tool_result_bound({**result, "data": {**data, "post_run_page_evidence": candidate}})

    bare = model_visible_composition_evidence(evidence)
    chosen = fit_authoring_facts(evidence, bare, fits)
    if fits(chosen):
        return chosen
    for variant in (chosen,) if chosen is bare else (chosen, bare):
        # The variants share nested forms, so each gives up its options on its own copy.
        shrunk = copy.deepcopy(variant)
        omit_select_options(shrunk, fits)
        if fits(shrunk):
            return shrunk
    return chosen


def _with_reprojected_packet(result: dict[str, Any], packet: BuildTestEvidencePacket) -> dict[str, Any] | None:
    projected = result["data"].get(BUILD_TEST_PACKET_KEY)
    if not isinstance(projected, dict):
        return None
    budget = _delivered_chars(projected)
    overage = _delivered_chars(result) - _TOOL_RESULT_BOUND
    # TOTP redaction can lengthen the re-projected packet, so a second pass takes that growth off the budget.
    for _ in range(2):
        budget -= overage
        try:
            reprojected = redact_totp_runtime_values(
                project_build_test_packet_for_llm(packet, budget=budget).model_dump(mode="json", exclude_none=True)
            )
        except Exception:
            LOG.exception("ember build test packet re-projection failed")
            return None
        result = {**result, "data": {**result["data"], BUILD_TEST_PACKET_KEY: reprojected}}
        overage = _delivered_chars(result) - _TOOL_RESULT_BOUND
        if overage <= 0:
            return result
    return None


def _fit_tool_result(result: dict[str, Any], packet: BuildTestEvidencePacket | None) -> dict[str, Any]:
    """Fit a run result's page evidence, then re-project the build-test packet any result carries (run and write
    results alike) into the room left; that packet is kept only if the result then fits, else the 50,000 cut fires."""
    data = result.get("data")
    if not isinstance(data, dict) or _fits_tool_result_bound(result):
        return result
    evidence = data.get("post_run_page_evidence")
    if isinstance(evidence, dict):
        result = {**result, "data": {**data, "post_run_page_evidence": _fit_page_evidence(result, evidence)}}
        if _fits_tool_result_bound(result):
            return result
        size_fact = {
            "chars": _delivered_chars(evidence),
            "reason": (
                f"did not fit beside the rest of this run result under the {_RECENT_TOOL_OUTPUT_CHAR_CAP}-character "
                "tool output limit."
            ),
        }
        omitted = {
            **result,
            "data": {
                ("post_run_page_evidence_omitted" if key == "post_run_page_evidence" else key): value
                for key, value in {**result["data"], "post_run_page_evidence": size_fact}.items()
            },
        }
        if _delivered_chars(omitted) < _delivered_chars(result):
            result = omitted
        if _fits_tool_result_bound(result):
            return result
    reprojected = _with_reprojected_packet(result, packet) if packet is not None else None
    return reprojected if reprojected is not None else result


def sanitize_tool_result_for_llm(
    tool_name: str, result: dict[str, Any], *, fit_to_output_limit: bool = True
) -> dict[str, Any]:
    """Strip large/binary fields from tool results before sending to the LLM."""
    sanitized = sanitize_generic_tool_result_for_llm(
        tool_name,
        without_output_only_labels(result),
        drop_top_level_keys=(
            "action",
            "browser_context",
            "artifacts",
            "timing_ms",
            "_workflow",
            _INTERNAL_RUN_CANCELLED_BY_WATCHDOG_KEY,
            _INTERNAL_RUN_OUTCOME_RECORDED_KEY,
            _INTERNAL_GOAL_PATH_OMISSIONS_KEY,
        ),
        # The solver rows carry the contract builder a tri-state it projects into the packet; the raw
        # dict spells the unresolved case as a categorical `attempted: false`, so it must not also
        # reach the model.
        drop_data_keys=("sdk_equivalent", "authored_locator_observations", SOLVER_ATTEMPT_KEY),
        replacement_fields={"screenshot_base64": _BASE64_IMAGE_OMITTED_MESSAGE},
    )

    typed_packet: BuildTestEvidencePacket | None = None
    data = sanitized.get("data")
    if isinstance(data, dict):
        data = dict(data)
        had_build_test_packet = isinstance(data.get(BUILD_TEST_PACKET_KEY), dict)
        if had_build_test_packet:
            data = _remove_registered_output_copies(data)
        if "schema" in data and isinstance(data["schema"], dict):
            schema_str = json.dumps(data["schema"])
            # 2000 chars ~= 500 LLM tokens — enough for the model to see the
            # overall shape without consuming a meaningful slice of the prompt
            # budget. Over this, point the model at get_block_schema instead.
            # get_block_schema is exempt: the schema is what it was called for, and the steering
            # message names the call that produced it, so truncating here leaves the model no route
            # to the fields it asked for.
            if len(schema_str) > 2000 and tool_name != "get_block_schema":
                data["schema"] = {
                    "_truncated": True,
                    "message": (
                        f"Schema too large ({len(schema_str)} chars). Use get_block_schema for the specific block type."
                    ),
                }
        data.pop("sdk_equivalent", None)
        if tool_name in {"run_blocks_and_collect_debug", "edit_block_and_run", "test_workflow_from_blank_browser"}:
            blocks = data.get("blocks")
            if isinstance(blocks, list):
                data["blocks"] = [
                    {**block, "extracted_data": _summarize_extracted_data(block["extracted_data"])}
                    if isinstance(block, dict) and "extracted_data" in block
                    else block
                    for block in blocks
                ]
        if tool_name in {
            "get_run_results",
            "run_blocks_and_collect_debug",
            "edit_block_and_run",
            "test_workflow_from_blank_browser",
        }:
            # _attach_failed_block_screenshots puts base64 bytes on each failed block. They would
            # otherwise flow straight into the LLM context as raw image data — strip them while
            # preserving the existence signal. The image itself reaches the model through
            # data.screenshot_base64; leaving the bytes here also crowds out later fields such as
            # final_url under downstream truncation.
            blocks = data.get("blocks")
            if isinstance(blocks, list):
                data["blocks"] = [
                    {
                        **{
                            key: value
                            for key, value in block.items()
                            if key not in {"action_trace", "reasoning", "element"}
                        },
                        **({"screenshot_b64": _BASE64_IMAGE_OMITTED_MESSAGE} if "screenshot_b64" in block else {}),
                    }
                    if isinstance(block, dict)
                    else block
                    for block in blocks
                ]
        repair_context = data.get("authoring_repair_context")
        if isinstance(repair_context, dict):
            repair_context = dict(repair_context)
            repair_context.pop("page_obstructions", None)
            repair_context.pop("page_obstruction_omission_notices", None)
            data["authoring_repair_context"] = repair_context
        raw_packet = data.get(BUILD_TEST_PACKET_KEY)
        if isinstance(raw_packet, dict):
            try:
                packet = BuildTestEvidencePacket.model_validate(raw_packet)
            except ValueError:
                data.pop(BUILD_TEST_PACKET_KEY, None)
                data["build_test_packet_omitted"] = "The internal packet failed typed validation."
            else:
                try:
                    projected_packet = project_build_test_packet_for_llm(packet).model_dump(
                        mode="json", exclude_none=True
                    )
                except Exception:
                    LOG.exception("ember build test packet projection failed")
                    data.pop(BUILD_TEST_PACKET_KEY, None)
                    data["build_test_packet_omitted"] = "The internal packet projection failed."
                else:
                    typed_packet = packet
                    data = {
                        BUILD_TEST_PACKET_KEY: projected_packet,
                        **{key: value for key, value in data.items() if key != BUILD_TEST_PACKET_KEY},
                    }
        if had_build_test_packet:
            # The bounded typed packet is the sole provider-visible action-observation
            # surface. If projection fails, omit the raw copies along with the invalid
            # packet: they can contain target-derived responses, descriptions, elements,
            # and values registered for secret scrubbing during finalization.
            data.pop("action_observations", None)
            data.pop("action_trace_summary", None)
            data.pop(LOOP_INPUTS_KEY, None)
            data.pop("loop_inputs_omission_notices", None)
            data.pop("observed_block_end_urls", None)
            data.pop("per_block_action_observations", None)
            data.pop("block_fact_omission_notices", None)
            data.pop(UPSTREAM_OUTPUTS_NOT_SUPPLIED_KEY, None)
            repair_context = data.pop("authoring_repair_context", None)
            if isinstance(repair_context, dict):
                hidden = {"test_lacked_start"}
                if repair_context.get("test_lacked_start"):
                    hidden |= {"reason_code", "repair_instruction"}
                data["authoring_repair_context"] = {
                    key: value for key, value in repair_context.items() if key not in hidden
                }
            blocks = data.get("blocks")
            if isinstance(blocks, list):
                data["blocks"] = [
                    {
                        key: value
                        for key, value in block.items()
                        if key not in {"action_trace", "reasoning", "element", "response", "description"}
                    }
                    if isinstance(block, dict)
                    else block
                    for block in blocks
                ]
            sanitized = {"data": data, **{key: value for key, value in sanitized.items() if key != "data"}}
        else:
            # Without a packet the summary is the only action surface left, and nothing upstream
            # bounds it; hold it to the same per-line budget the packet projection applies.
            summary = data.get("action_trace_summary")
            if isinstance(summary, list):
                data["action_trace_summary"] = _bounded_packet_strings(
                    [line for line in summary if isinstance(line, str)],
                    field_name="action_trace_summary",
                    max_items=_BUILD_TEST_ACTION_TRACE_MAX_ITEMS,
                    max_chars=_BUILD_TEST_PAGE_SUMMARY_MAX_CHARS,
                    notices=[],
                    keep="last",
                )
            block_fact_notices = _packet_notice_list(data.get("block_fact_omission_notices"))
            if "observed_block_end_urls" in data:
                data["observed_block_end_urls"] = coerce_block_end_urls(
                    data["observed_block_end_urls"], block_fact_notices
                )
            if "per_block_action_observations" in data:
                data["per_block_action_observations"] = coerce_block_action_observations(
                    data["per_block_action_observations"], block_fact_notices
                )
            if block_fact_notices:
                data["block_fact_omission_notices"] = block_fact_notices
            else:
                data.pop("block_fact_omission_notices", None)
            sanitized["data"] = data
    if tool_name in {"get_org_workflow", "skyvern_workflow_get"} and isinstance(sanitized.get("data"), dict):
        strip_private_workflow_settings(sanitized["data"])
        return {
            **redact_totp_runtime_values({key: value for key, value in sanitized.items() if key != "data"}),
            "data": sanitized["data"],
        }
    redacted = redact_totp_runtime_values(sanitized)
    return _fit_tool_result(redacted, typed_packet) if fit_to_output_limit else redacted


def iter_failure_reasons(result: dict[str, Any]) -> Iterator[str]:
    """Yield non-empty failure_reason strings from a copilot tool result:
    run-level ``data.failure_reason`` first, then each block's ``failure_reason``
    newest first. Callers that only need the first match should wrap with ``next``.

    A canceled or timed-out run records no run-level reason, so the first block reason yielded is
    what the user reads: it has to be the failure the run stopped on, not its first stumble."""
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return
    run_level = data.get("failure_reason")
    if isinstance(run_level, str) and run_level:
        yield run_level
    blocks = data.get("blocks")
    if isinstance(blocks, list):
        recovered_ids = recovered_agent_step_child_ids([block for block in blocks if isinstance(block, dict)])
        for block in reversed(blocks):
            if not isinstance(block, dict) or block.get("workflow_run_block_id") in recovered_ids:
                continue
            reason = block.get("failure_reason")
            if isinstance(reason, str) and reason:
                yield reason


_UNKNOWN_ERROR_SENTINEL = "Unknown error"
_USER_FACING_SUMMARY_KEYS: tuple[str, ...] = ("user_facing_summary", "user_facing_reason")
_STRUCTURED_UNSAFE_FALLBACK = "Couldn't complete that step."


def _extract_failure_message(result: dict[str, Any]) -> str:
    """Prefer top-level ``error`` over nested failure_reason fields. Defense
    in depth: _run_blocks_and_collect_debug now populates ``error`` on
    failure, but other tool return shapes may still omit it."""
    top = result.get("error")
    if isinstance(top, str) and top:
        return top
    return next(iter_failure_reasons(result), _UNKNOWN_ERROR_SENTINEL)


def _result_data(result: dict[str, Any]) -> dict[str, Any]:
    data = result.get("data")
    return data if isinstance(data, dict) else {}


def _clean_structured_user_facing_text(value: Any, *, blocked_tool: str | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    # This branch returns straight to the caller without passing through
    # _sanitize_failure_text, so it needs its own credential-id redaction.
    cleaned = " ".join(_CREDENTIAL_ID_RE.sub("[credential]", value).split())
    if not cleaned:
        return None
    try:
        assert_clean_user_facing_text(cleaned, blocked_tool=blocked_tool)
    except ValueError:
        return None
    return cleaned


def _blocker_signal_matches_result(signal: EmberToolBlockerSignal, result: dict[str, Any]) -> bool:
    error = result.get("error")
    if not isinstance(error, str) or not error:
        return False
    steering = signal.agent_steering_text
    if error == steering or steering in error:
        return True
    return False


def _iter_blocker_signals(
    blocker_signal: EmberToolBlockerSignal | Iterable[EmberToolBlockerSignal] | None,
) -> Iterator[EmberToolBlockerSignal]:
    if isinstance(blocker_signal, EmberToolBlockerSignal):
        yield blocker_signal
        return
    if blocker_signal is None:
        return
    for signal in blocker_signal:
        if isinstance(signal, EmberToolBlockerSignal):
            yield signal


def _structured_failure_summary_for_user(
    result: dict[str, Any],
    *,
    blocker_signal: EmberToolBlockerSignal | Iterable[EmberToolBlockerSignal] | None = None,
    blocked_tool: str | None = None,
) -> str | None:
    if result.get("ok", False):
        return None

    for signal in _iter_blocker_signals(blocker_signal):
        if _blocker_signal_matches_result(signal, result):
            return (
                _clean_structured_user_facing_text(
                    signal.user_facing_reason,
                    blocked_tool=signal.blocked_tool or blocked_tool,
                )
                or _STRUCTURED_UNSAFE_FALLBACK
            )

    data = _result_data(result)
    saw_structured_summary = False
    for container in (result, data):
        for key in _USER_FACING_SUMMARY_KEYS:
            raw_value = container.get(key)
            if isinstance(raw_value, str) and raw_value.strip():
                saw_structured_summary = True
            summary = _clean_structured_user_facing_text(raw_value, blocked_tool=blocked_tool)
            if summary is not None:
                return summary
    if saw_structured_summary:
        return _STRUCTURED_UNSAFE_FALLBACK

    return None


# Blocker kinds where the tool was redirected before it ran (a precondition/authority
# gate), not a real failure. `tool_error` and `loop_detected` keep failure affect —
# something actually broke or the agent is stuck.
_NEUTRAL_REDIRECT_BLOCKER_KINDS = frozenset({"authority_denied"})


def _is_unconfirmed_extension(result: dict[str, Any]) -> bool:
    # The request may already have applied, so this outcome is neither a grant nor a failure.
    return result.get("confirmed") is False and "session_readback" in result


def user_facing_success(
    result: dict[str, Any],
    *,
    blocker_signal: EmberToolBlockerSignal | Iterable[EmberToolBlockerSignal] | None = None,
    tool_name: str | None = None,
) -> bool:
    """Whether a tool result should render without failure affect in the user-facing
    activity stream. A raw ``ok=False`` still counts as success here when it's explained
    by a precondition/authority blocker signal — the agent was redirected, not broken."""
    if result.get("ok", True):
        return _page_challenge_row(result)[1] if tool_name == _PAGE_CHALLENGE_TOOL_NAME else True
    if _is_unconfirmed_extension(result):
        return True
    # A run waiting on a human approval is the designed outcome of a human_interaction block, not a
    # break, so it must not stream with failure affect.
    data = result.get("data")
    if isinstance(data, dict) and (data.get("control_signal") or {}).get("kind") == "watchdog_paused":
        return True
    if outside_cancel_from_result(result) is not None:
        return True
    return any(
        signal.blocker_kind in _NEUTRAL_REDIRECT_BLOCKER_KINDS and _blocker_signal_matches_result(signal, result)
        for signal in _iter_blocker_signals(blocker_signal)
    )


_HEADERS_BLOB_RE = re.compile(r"\s*headers:\s*\{[^{}]*\}\s*", re.IGNORECASE)
_LARGE_DICT_BLOB_RE = re.compile(r"\{[^{}]{40,}\}")
# Every credential-shaped id prefix in skyvern/forge/sdk/db/id.py, so a new one does
# not quietly become renderable: cred, the vault/parameter kinds, folders, OAuth,
# and run credential selections, plus Copilot's refs for vault logins not saved yet.
_CREDENTIAL_ID_RE = re.compile(
    r"`?\b(?:cred|cp|cfld|blc|bccd|bsi|opp|azcp|asp|goac|moac|wrcs|vlogin)_[A-Za-z0-9][A-Za-z0-9_-]*`?"
)
# Punctuation an LLM-authored block label may keep. Everything outside this set and
# the letter/digit categories becomes a space: a whitelist, because any quote-class
# codepoint left in a label lets it visually close the quoting around it and append a
# fabricated verdict to the row. Modifier letters (Lm) are excluded despite being
# alphanumeric — U+02EE and friends are quote look-alikes.
_LABEL_ALLOWED_PUNCTUATION = frozenset(" -_./")
_LABEL_ALLOWED_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lo", "Nd"})


def sanitize_block_label_for_display(label: str, max_chars: int = 40) -> str:
    """Make an LLM-authored block label safe to interpolate into a feed row."""
    cleaned = "".join(
        char if unicodedata.category(char) in _LABEL_ALLOWED_CATEGORIES or char in _LABEL_ALLOWED_PUNCTUATION else " "
        for char in label
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


_MAX_JOINED_BLOCK_LABELS = 5


def _joined_block_labels(labels: list[Any], render: Callable[[object], str], *, cap: bool) -> str:
    """Render a comma list, capped for display so a many-block run stays one row.
    Uncapped for agent state, which reads the full set back."""
    shown = [render(label) for label in (labels[:_MAX_JOINED_BLOCK_LABELS] if cap else labels)]
    remaining = len(labels) - len(shown)
    joined = ", ".join(label for label in shown if label)
    return f"{joined} (+{remaining} more)" if remaining > 0 else joined


def _sanitize_failure_text(text: str, max_chars: int = 120) -> str:
    """Strip dict/HTTP-header dumps and cap a failure message for chat display.

    The chat activity bullet is a fact, not a data dump — we never want raw
    response headers or large JSON-looking blobs to flow into the SSE
    payload. Short, capitalised technical tokens (``ERR_NAME_NOT_RESOLVED``)
    must pass through unchanged."""
    text = _HEADERS_BLOB_RE.sub(" ", text)
    text = _LARGE_DICT_BLOB_RE.sub("{...}", text)
    text = _CREDENTIAL_ID_RE.sub("[credential]", text)
    text = " ".join(text.split())
    if not text:
        return "(no details)"
    if len(text) > max_chars:
        text = text[: max_chars - 3] + "..."
    return text


def _describe_value_shape(value: Any) -> str:
    """Describe the shape of a JS evaluation result without echoing values.

    Distinct from ``_summarize_extracted_data``: that helper shapes data for
    the LLM context (different verb, different audience). This one phrases
    the shape for a chat activity bullet."""
    if isinstance(value, list):
        if not value:
            return "empty list"
        if isinstance(value[0], dict):
            keys = sorted(value[0].keys())
            return f"list of {len(value)} items, keys: {', '.join(keys)}"
        return f"list of {len(value)} items"
    if isinstance(value, dict):
        keys = sorted(value.keys())
        return f"object with keys: {', '.join(keys)}"
    if isinstance(value, str):
        return f"text ({len(value)} chars)"
    return "value"


def _workflow_write_phrase(data: dict[str, Any]) -> str:
    """A write stages a proposal — only the end of the turn can persist it — so the summary frame
    must not say the workflow was updated when the tool result it summarizes says ``staged``."""
    return "Staged a workflow draft" if data.get("persistence") else "Workflow updated"


_BROWSER_CODE_OPERATION_PHRASES = {
    "goto": "opened a page",
    "go_back": "went back",
    "reload": "reloaded the page",
    "click": "clicked",
    "dblclick": "double-clicked",
    "fill": "filled",
    "type": "typed into",
    "press": "pressed a key",
    "check": "checked",
    "uncheck": "unchecked",
    "select_option": "selected an option",
    "hover": "hovered",
    "count": "counted",
    "text_content": "read",
    "inner_text": "read",
    "inner_html": "read",
    "all_text_contents": "read",
    "all_inner_texts": "read",
    "get_attribute": "read",
    "input_value": "read",
    "is_visible": "checked visibility of",
    "content": "read the page",
    "title": "read the title",
    "evaluate": "ran a page script",
    "wait_for_selector": "waited for",
    "wait_for": "waited for",
    "wait_for_url": "waited for navigation",
    "wait_for_load_state": "waited for the page to load",
    "wait_for_timeout": "waited",
    "search_web": "searched the web",
    "solve_captcha": "ran the CAPTCHA solver",
    "click_and_download": "downloaded a file",
    "click_and_wait_for_popup": "opened a popup",
}
_MAX_BROWSER_CODE_SELECTOR_CHARS = 40


def browser_code_steps_for_user(tool_name: str, result: dict[str, Any]) -> list[str] | None:
    """A successful run_browser_code call's reported operations as phrases, e.g. ``["Opened a page", "read ×10"]``."""
    if tool_name != "run_browser_code" or result.get("ok") is not True:
        return None
    operations = result.get("operations")
    if not isinstance(operations, list):
        return None
    facts = [op for op in operations if isinstance(op, dict) and isinstance(op.get("operation"), str)]
    steps: list[str] = []
    for name, group in itertools.groupby(facts, key=lambda op: op["operation"]):
        run = list(group)
        step = _BROWSER_CODE_OPERATION_PHRASES.get(name, name.replace("_", " "))
        selectors = {op.get("selector") for op in run}
        selector = next(iter(selectors)) if len(selectors) == 1 else None
        if isinstance(selector, str) and selector.strip():
            # Model-authored; collapsed and clamped so one long selector cannot take over the row.
            shown = " ".join(selector.split())
            if len(shown) > _MAX_BROWSER_CODE_SELECTOR_CHARS:
                shown = shown[: _MAX_BROWSER_CODE_SELECTOR_CHARS - 1] + "…"
            step += f" '{shown}'"
        if len(run) > 1:
            step += f" ×{len(run)}"
        if any(op.get("status") == "failed" for op in run):
            step += " (failed)"
        steps.append(step)
    if not steps:
        return None
    omitted = result.get("operations_omitted")
    if isinstance(omitted, int) and omitted > 0:
        # Only the first operations are listed, so the true last action is unknown.
        steps.append(f"{omitted} more operation(s)")
    steps[0] = steps[0][:1].upper() + steps[0][1:]
    return steps


_PAGE_CHALLENGE_TOOL_NAME = "solve_page_challenge"
_PAGE_CHALLENGE_ROWS: dict[str, tuple[str, bool]] = {
    "browser_replaced": ("No challenge solve was completed: the browser was lost and a new one is ready", False),
    "browser_lost": ("No challenge solve was completed: the browser was lost", False),
    "no_result": ("No challenge solve was completed", False),
    "timed_out": ("Timed out before the challenge solver finished", False),
    "solver_failed": ("Internal error stopped the challenge solver", False),
    "read_limit_reached": ("CAPTCHA image not read: this request reached its image read limit", False),
    "image_unread": ("CAPTCHA image's text was not typed", False),
    "unsolved": ("Challenge solver could not clear the challenge in this browser", False),
    "unsupported": ("Challenge solver has no route for the challenge on screen", False),
    "solved": ("Challenge solver reported the challenge solved", True),
    "typed": ("Challenge solver typed the CAPTCHA image's text", True),
    "none": ("Challenge solver found no challenge on the page", True),
    "check_incomplete": ("Challenge solver could not finish checking the page", True),
    "unavailable": ("Challenge solving is not available for this organization or page", True),
}
_PAGE_CHALLENGE_STATE_PHRASES = {
    "clear": "the bot-protection check read the page as clear",
    "challenged": "the solver reported a challenge on the page",
    "not_rechecked": "page not rechecked",
}


def _page_challenge_row(result: dict[str, Any]) -> tuple[str, bool]:
    """The activity row's text and success, in fixed wording: the result's own detail and error are for the model."""
    raw_receipt = result.get("challenge")
    receipt = raw_receipt if isinstance(raw_receipt, dict) else {}
    outcome = str(result.get("outcome"))
    if not result.get("ok", False):
        continuity = _result_data(result).get("browser_session_continuity")
        if not isinstance(continuity, dict):
            key = "no_result"
        else:
            key = "browser_replaced" if continuity.get("disposition") == "reestablished" else "browser_lost"
    elif flag := next((f for f in ("timed_out", "solver_failed", "read_limit_reached") if result.get(f)), None):
        key = flag
    # The solver's own time budget ends as a plain unsolved outcome, named only among its unfinished looks.
    elif outcome == "unsolved" and "ladder" in str(receipt.get("unread")).split(","):
        key = "timed_out"
    # Only an image read returns unsolved with neither a flag nor a receipt.
    elif outcome == "unsolved" and not receipt:
        key = "image_unread"
    else:
        key = outcome
    sentence, success = _PAGE_CHALLENGE_ROWS.get(key, _PAGE_CHALLENGE_ROWS["no_result"])
    page_state = _PAGE_CHALLENGE_STATE_PHRASES.get(str(receipt.get("page_state")), "page state unknown")
    return f"{sentence}; {page_state}", success


# The first three match the Studio Triggers panel's delivery reasons (triggerErrors.ts).
_TRIGGER_MAPPING_REASON_LABELS: dict[TriggerMappingReasonCode, str] = {
    "mapping_path_missing": "A mapped path isn't in the body",
    "invalid_mapping": "Mapping is invalid",
    "invalid_parameters": "Inputs failed validation",
    "email_not_mapped": "The whole email is not mapped to the email input",
    "owner_lookup_failed": "Couldn't look up your role; try again",
    "owner_not_authorized": "Trigger owner cannot access a required credential",
}


_SKILL_FAILURE_TEXT = {
    LOAD_SKILL_TOOL_NAME: "Could not load that skill",
    READ_SKILL_RESOURCE_TOOL_NAME: "Could not read that skill file",
}


def _skill_result_summary(tool_name: str, result: dict[str, Any]) -> str:
    """Names a skill only when it belongs to the organization or workflow; never shows its body or file text."""
    if not result.get("ok", False):
        return _SKILL_FAILURE_TEXT[tool_name]
    data = _result_data(result)
    if data.get("owner") not in ("organization", "workflow"):
        if tool_name == READ_SKILL_RESOURCE_TOOL_NAME:
            return f"Read a file from {EVERYONE_SKILL_LABEL}"
        loaded = "Already loaded" if data.get("status") == "already_loaded" else "Loaded"
        return f"{loaded} {EVERYONE_SKILL_LABEL}"
    label = f"skill {sanitize_block_label_for_display(str(data.get('name')), max_chars=64)}"
    if tool_name == READ_SKILL_RESOURCE_TOOL_NAME:
        return f"Read {sanitize_block_label_for_display(str(data.get('path')), max_chars=80)} from {label}"
    if data.get("status") == "already_loaded":
        return f"Already loaded {label}"
    return f"Loaded {label}"


def summarize_tool_result(tool_name: str, result: dict[str, Any], *, for_display: bool = False) -> str:
    """Summarize a tool result. ``for_display`` clamps LLM-authored block labels for
    the activity feed; the default leaves them verbatim because this string is parsed
    back into agent state by ``context.merge_turn_summary``."""

    def block_label(value: object) -> str:
        return sanitize_block_label_for_display(str(value)) if for_display else str(value)

    if _is_unconfirmed_extension(result):
        return "Requested more browser session time; not confirmed and not retried"
    if tool_name in SKILL_TOOL_NAMES:
        return _skill_result_summary(tool_name, result)
    if not result.get("ok", False):
        message = _extract_failure_message(result)
        reason = _result_data(result).get("reason")
        if message == _UNKNOWN_ERROR_SENTINEL and isinstance(reason, str) and reason:
            message = reason
        return f"Failed: {_sanitize_failure_text(message)}"

    raw_data = result.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}

    if tool_name == "update_workflow":
        return f"{_workflow_write_phrase(data)} ({data.get('block_count', '?')} blocks)"
    if tool_name == "update_and_run_blocks":
        if not isinstance(raw_data, dict):
            return "OK"
        ran = "Staged a workflow draft and ran it" if data.get("persistence") else "Updated the workflow and ran it"
        status = data.get("overall_status") or data.get("status")
        if status:
            return f"{ran}: {status}"
        return ran
    if tool_name == "list_credentials":
        if data.get("status") == "resolved":
            match = data.get("credential")
            if isinstance(match, dict):
                name = match.get("name")
                if isinstance(name, str) and name:
                    safe_name = sanitize_block_label_for_display(name)
                    if safe_name:
                        return f"Found 1 credential: {safe_name}"
                return "Found 1 credential(s)"
        vault_logins = data.get("vault_logins")
        count = data.get("count", 0) + (len(vault_logins) if isinstance(vault_logins, list) else 0)
        return f"Found {count} credential(s)"
    if tool_name == "list_integrations":
        entries = data.get("integrations")
        connected = (
            sum(
                1
                for entry in entries
                if isinstance(entry, dict)
                and any(
                    isinstance(account, dict) and account.get("state") == "active"
                    for account in entry.get("accounts") or []
                )
            )
            if isinstance(entries, list)
            else 0
        )
        return f"Listed {data.get('count', 0)} integration(s), {connected} with an active account"
    if tool_name == "read_google_sheet":
        rows = data.get("connections")
        opened = (
            sum(1 for row in rows if isinstance(row, dict) and row.get("status") == "opened")
            if isinstance(rows, list)
            else 0
        )
        if not opened:
            return "No connection opened the Google Sheet"
        if data.get("values_error"):
            return f"Opened the Google Sheet through {opened} connection(s), but could not read its values"
        return f"Read the Google Sheet through {opened} connection(s)"
    if tool_name == "create_google_sheet":
        title = sanitize_block_label_for_display(str(data.get("title") or ""), 80)
        if data.get("status") == "already_created":
            return f"Reused the Google Sheet '{title}' created earlier in this chat"
        return f"Created the Google Sheet '{title}'"
    if tool_name == "get_block_schema":
        if "block_types" in data:
            return f"Listed {data.get('count', '?')} block types"
        return f"Schema for {data.get('block_type', '?')}"
    if tool_name == "validate_block":
        if data.get("valid"):
            return f"Block '{block_label(data.get('label', '?'))}' is valid"
        return "Block validation failed"
    if tool_name in {"run_blocks_and_collect_debug", "edit_block_and_run", "test_workflow_from_blank_browser"}:
        if not isinstance(raw_data, dict):
            return "Run debug completed"
        raw_executed = data.get("executed_block_labels") or [b.get("label", "?") for b in data.get("blocks", [])]
        executed = _joined_block_labels(raw_executed, block_label, cap=for_display)
        status = data.get("overall_status", "?")
        requested = data.get("requested_block_labels") or []
        planned = data.get("planned_block_labels") or raw_executed
        if requested and planned and list(planned) != list(requested):
            skipped = _joined_block_labels(
                [label for label in requested if label not in set(planned)], block_label, cap=for_display
            )
            suffix = f" (skipped prefix from cache: {skipped})" if skipped else ""
            return f"Run {executed}: {status}{suffix}"
        return f"Run {executed}: {status}"
    if tool_name == "get_browser_screenshot":
        url = data.get("url")
        return f"Screenshot taken ({url[:80]})" if url else "Screenshot taken"
    if tool_name == "navigate_browser":
        url = result.get("url") or data.get("url", "?")
        return f"Navigated to {url[:80]}"
    if tool_name == "evaluate":
        result_val = data.get("result")
        if result_val is None:
            return "Evaluated JavaScript"
        return f"Evaluated JavaScript — returned {_describe_value_shape(result_val)}"
    if tool_name == "click":
        target = (
            data.get("effective_target")
            or data.get("selector")
            or data.get("executed_selector")
            or data.get("resolved_selector")
            or "?"
        )
        return f"Clicked '{target}'"
    if tool_name == "type_text":
        length = data.get("typed_length") or data.get("text_length", "?")
        target = data.get("effective_target") or data.get("selector") or data.get("executed_selector") or "?"
        return f"Typed {length} chars into '{target}'"
    if tool_name == "scroll":
        return f"Scrolled {data.get('direction', '?')}"
    if tool_name == "console_messages":
        count = data.get("count", 0)
        return f"Read {count} console message(s)"
    if tool_name == "select_option":
        return f"Selected '{data.get('value', '?')}'"
    if tool_name == "press_key":
        key = str(data.get("key", "?"))
        return f"Pressed {TYPED_CHARACTER}" if key_writes_character(key) else f"Pressed '{key}'"
    if tool_name == "drag":
        return f"Dragged {data.get('source_selector', '?')} to {data.get('target_selector', '?')}"
    if tool_name == "hover":
        return f"Hovered over {data.get('selector', '?')}"
    if tool_name == "discover_workflow_entrypoint":
        candidate_url = data.get("candidate_url")
        if isinstance(candidate_url, str) and candidate_url:
            return f"Found the entry page: {candidate_url[:80]}"
        return "No entry page found"
    if tool_name == "inspect_page_for_composition":
        raw_forms = data.get("forms")
        forms = raw_forms if isinstance(raw_forms, list) else []
        field_count = sum(len(f.get("fields") or []) for f in forms if isinstance(f, dict))
        if field_count:
            return f"Inspected the page ({field_count} form field(s))"
        return "Inspected the page"
    if tool_name == _PAGE_CHALLENGE_TOOL_NAME:
        return _page_challenge_row(result)[0]
    if tool_name == "start_fresh_browser":
        return "Started a fresh browser; the old browser's cookies, sign-ins and open tabs are gone"
    if tool_name == "extend_browser_session":
        return f"Extended the browser session by {result.get('granted_minutes')} minutes"
    if tool_name == "upload_attached_file":
        return f"Placed {result.get('filename')} ({result.get('size_bytes')} bytes) in the page's file input"
    if tool_name == "read_attached_pdf":
        end = result.get("next_offset") or result.get("total_chars")
        return (
            f"Read characters {result.get('offset')}-{end} of {result.get('total_chars')} from {result.get('filename')}"
        )
    if tool_name == "read_chat_history":
        messages = result.get("messages")
        return f"Read {len(messages) if isinstance(messages, list) else 0} earlier message(s) in this chat"
    if tool_name == "run_browser_code":
        operations = result.get("operations")
        count = len(operations) if isinstance(operations, list) else 0
        url = result.get("current_url")
        summary = f"Ran browser code ({count} operation(s))"
        # Only the display form changes: context.merge_turn_summary parses "Ran browser code ... at <url>".
        steps = browser_code_steps_for_user(tool_name, result) if for_display else None
        if steps:
            summary = " → ".join(steps)
        return f"{summary} at {url[:80]}" if isinstance(url, str) and url else summary
    if tool_name == "create_webhook_trigger":
        after_create = data.get("after_create")
        return f"Created a trigger. {after_create}" if isinstance(after_create, str) else "Created a trigger."
    if tool_name == "test_trigger_mapping":
        sample_label = (
            "the source's made-up example event" if data.get("sample") == "source_example_event" else "the sample"
        )
        resolved = data.get("resolved_parameters")
        if not data.get("accepted") or not isinstance(resolved, dict):
            reason_code = cast("TriggerMappingReasonCode", data.get("reason_code"))
            reason = _TRIGGER_MAPPING_REASON_LABELS.get(reason_code, "Mapping was rejected")
            return f"The mapping did not resolve on {sample_label}: {reason}"
        pairs = ", ".join(
            f"{sanitize_block_label_for_display(str(key))} = {sanitize_block_label_for_display(str(value), 80)}"
            for key, value in resolved.items()
        )
        return f"Mapping resolved on {sample_label}: {pairs}" if pairs else f"Mapping resolved on {sample_label}"
    if tool_name == "list_workflow_triggers":
        triggers = data.get("triggers")
        return f"Found {len(triggers) if isinstance(triggers, list) else 0} trigger(s) on this workflow"
    if tool_name in SKILL_WRITE_TOOL_NAMES:
        label = f"{data.get('scope')} skill {sanitize_block_label_for_display(str(data.get('name')), max_chars=64)}"
        if tool_name == DELETE_ORG_SKILL_TOOL_NAME:
            return f"Deleted {label}"
        return f"Saved {label} as version {data.get('version')}"
    return "OK"


def build_run_blocks_response(run_ok: bool, result_data: dict[str, Any]) -> dict[str, Any]:
    """Wrap a run-blocks result, promoting the first failure reason to a top-level ``error``."""
    response: dict[str, Any] = {"ok": run_ok, "data": result_data}
    if not run_ok:
        outside_cancel = outside_cancel_from_result(response)
        response["error"] = (
            outside_cancel_sentence(outside_cancel)
            if outside_cancel is not None
            else next(iter_failure_reasons(response), "Unknown error (no failure reason provided)")
        )
    return response


def summarize_tool_result_detail(
    result: dict[str, Any],
    max_chars: int = 800,
    *,
    tool_name: str | None = None,
    blocker_signal: EmberToolBlockerSignal | Iterable[EmberToolBlockerSignal] | None = None,
    success: bool | None = None,
) -> str | None:
    """Tooltip-grade failure detail (longer cap than ``summarize_tool_result``); None on success.

    ``success`` lets a caller pass the already-reclassified value (e.g. a phase/authority
    redirect that ``user_facing_success`` upgraded from raw ``ok: false``) so this field
    doesn't contradict the row's own success flag — same override shape as
    ``narration.extract_tool_details``.
    """
    if result.get("ok", False) if success is None else success:
        return None
    if tool_name == "read_chat_history":
        return _USER_FACING_CHAT_HISTORY_FAILURE
    if tool_name in _SKILL_FAILURE_TEXT:
        return _SKILL_FAILURE_TEXT[tool_name]
    structured = _structured_failure_summary_for_user(result, blocker_signal=blocker_signal, blocked_tool=tool_name)
    if structured is not None:
        return structured
    if tool_name == _PAGE_CHALLENGE_TOOL_NAME:
        return _page_challenge_row(result)[0]
    failure_message = _extract_failure_message(result)
    # Same internal-validator convention _translate_failure_for_user maps to the generic
    # summary — the tooltip-grade detail must not leak the raw text either.
    if any(marker in failure_message.lower() for marker in _INTERNAL_VALIDATION_MARKERS):
        return _USER_FACING_GENERIC_FAILURE
    return _sanitize_failure_text(failure_message, max_chars=max_chars)


_JINJA_ERROR_MARKERS: tuple[str, ...] = (
    "Failed to format jinja",
    "Jinja style parameter",
    "Failed to resolve templates:",
    "Failed to evaluate while-loop condition:",
)
# Markers are matched against a lower-cased copy of the error.
_ENGINE_INSTRUCTION_MARKERS: tuple[str, ...] = (
    "invalid selector:",
    "do not use ",
    "jquery pseudo-selectors",
    "tool will not run again",
    "locator(",
    "call log:",
    "waiting for locator",
)
_USE_TOOL_NAME_RE = re.compile(r"use the ['\"]?[a-z_][a-z0-9_]*['\"]? tool", re.IGNORECASE)
# Shared prefix for internal workflow-authoring validator rejects (stale block metadata,
# banned block types, missing observation evidence, raw YAML/pydantic errors). Validators
# import this constant rather than hand-typing the prefix, so a future validator can't
# silently bypass the leak-suppression below by phrasing its reject text differently.
# The full text is written for the agent to self-correct, never for the user.
_INTERNAL_VALIDATION_MARKERS: tuple[str, ...] = (INTERNAL_VALIDATION_FAILURE_PREFIX.strip(": ").lower(),)

_USER_FACING_JINJA_MESSAGE = "A workflow parameter could not be filled in."
_USER_FACING_GENERIC_FAILURE = _STRUCTURED_UNSAFE_FALLBACK
_USER_FACING_CHAT_HISTORY_FAILURE = "Could not read earlier messages in this chat"

_USER_FACING_EMPTY_SUCCESS_TOOLS: frozenset[str] = frozenset(
    {
        "click",
        "type_text",
        "evaluate",
        "select_option",
        "list_credentials",
        "get_organization_usage_quota",
        "request_credential",
        # The server-authored display label already names the operation and its
        # target block; a bare "OK" summary would render instead of it.
        "edit_block",
        "add_block",
        "delete_block",
    }
)


def _translate_failure_for_user(error_text: str) -> str:
    if any(marker in error_text for marker in _JINJA_ERROR_MARKERS):
        return _USER_FACING_JINJA_MESSAGE
    lowered = error_text.lower()
    if any(marker in lowered for marker in _INTERNAL_VALIDATION_MARKERS):
        return _USER_FACING_GENERIC_FAILURE
    if any(marker in lowered for marker in _ENGINE_INSTRUCTION_MARKERS):
        return _USER_FACING_GENERIC_FAILURE
    if _USE_TOOL_NAME_RE.search(error_text):
        return _USER_FACING_GENERIC_FAILURE
    if error_text.strip() == _UNKNOWN_ERROR_SENTINEL:
        return _USER_FACING_GENERIC_FAILURE
    return f"Failed: {_sanitize_failure_text(error_text)}"


def format_tool_result_for_user(
    tool_name: str,
    result: dict[str, Any],
    *,
    blocker_signal: EmberToolBlockerSignal | Iterable[EmberToolBlockerSignal] | None = None,
) -> str:
    """SSE-bound counterpart to summarize_tool_result; do not mix the two.

    summarize_tool_result is parsed by context.merge_turn_summary for state
    extraction — rewriting it would corrupt agent state.
    """
    if _is_unconfirmed_extension(result):
        return summarize_tool_result(tool_name, result, for_display=True)
    if not result.get("ok", False):
        if tool_name == "read_chat_history":
            return _USER_FACING_CHAT_HISTORY_FAILURE
        if tool_name in _SKILL_FAILURE_TEXT:
            return _SKILL_FAILURE_TEXT[tool_name]
        structured = _structured_failure_summary_for_user(result, blocker_signal=blocker_signal, blocked_tool=tool_name)
        if structured is not None:
            return structured
        if tool_name == _PAGE_CHALLENGE_TOOL_NAME:
            return _page_challenge_row(result)[0]
        if (outside_cancel := outside_cancel_from_result(result)) is not None:
            return _sanitize_failure_text(outside_cancel_sentence(outside_cancel, include_block_reasons=False), 200)
        return _translate_failure_for_user(_extract_failure_message(result))
    if tool_name in _USER_FACING_EMPTY_SUCCESS_TOOLS:
        return ""
    return summarize_tool_result(tool_name, result, for_display=True)
