"""The secret scrub applied to a run's data before it is stored.

Tiers: with the run's Mask Secrets on, every secret value of the run; with it off and
``ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS`` on, the run's long secret values. When the run's settings
cannot be read, the data is withheld rather than stored raw. Text artifacts then go through the scrubs of
``stored_copy_scrub``.
"""

import asyncio
import json
import re
import time
from collections import defaultdict
from collections.abc import Collection, Sequence
from typing import Any, NamedTuple, overload

import structlog
from cachetools import TTLCache
from pydantic.deprecated.json import pydantic_encoder

from skyvern.config import settings
from skyvern.constants import SCRUBBED_VALUE
from skyvern.exceptions import WorkflowRunContextNotInitialized
from skyvern.forge import app
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.artifact.storage.base import FILE_EXTENTSION_MAP
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.signing_secrets import SigningScope, stored_digests
from skyvern.forge.sdk.schemas.har_evidence import is_final_har_user_match_entry
from skyvern.forge.sdk.workflow.reached_download_target import (
    GENERATED_FILE_ARTIFACT_IDS_KEY,
    WITHDRAWN_FILE_ARTIFACT_IDS_KEY,
)
from skyvern.utils.redacted_input_values import (
    redacted_value_address_finder,
    redacted_value_finder,
    scrub_redacted_values_from_bytes,
    scrub_redacted_values_from_har,
    scrub_text_bytes,
    unique_json_keys,
)
from skyvern.utils.redacted_value_parts import with_value_parts
from skyvern.utils.secret_redaction import (
    MIN_UNANCHORED_SECRET_LENGTH,
    REDACTED_SECRET_PLACEHOLDER,
    REDACTION_FAILED_STUB,
    redact_credential_shapes_from_bytes,
    redact_every_match,
    redact_har_bytes,
    redact_multi_field_totp_artifact_bytes,
    redact_saved_values_from_json_bytes,
    redact_secrets_from_bytes,
    redact_secrets_from_json_bytes,
    saved_value_redactor,
)

LOG = structlog.get_logger(__name__)

REDACTABLE_TEXT_ARTIFACT_TYPES: frozenset[ArtifactType] = frozenset(
    {
        ArtifactType.HTML,
        ArtifactType.HTML_SCRAPE,
        ArtifactType.HTML_ACTION,
        ArtifactType.HTML_PRE_SUBMIT,
        ArtifactType.VISIBLE_ELEMENTS_TREE,
        ArtifactType.VISIBLE_ELEMENTS_TREE_TRIMMED,
        ArtifactType.VISIBLE_ELEMENTS_TREE_IN_PROMPT,
        ArtifactType.VISIBLE_ELEMENTS_ID_CSS_MAP,
        ArtifactType.VISIBLE_ELEMENTS_ID_FRAME_MAP,
        ArtifactType.VISIBLE_ELEMENTS_ID_XPATH_MAP,
        ArtifactType.LLM_PROMPT,
        ArtifactType.LLM_REQUEST,
        ArtifactType.LLM_RESPONSE,
        ArtifactType.LLM_RESPONSE_PARSED,
        ArtifactType.LLM_RESPONSE_RENDERED,
        ArtifactType.BROWSER_CONSOLE_LOG,
        ArtifactType.SKYVERN_LOG,
        ArtifactType.SKYVERN_LOG_RAW,
        ArtifactType.HASHED_HREF_MAP,
        ArtifactType.SEARCH_RESPONSE,
        ArtifactType.BLOCK_INPUTS,
    }
)


_HTML_ARTIFACT_TYPES: frozenset[ArtifactType] = frozenset(
    {ArtifactType.HTML, ArtifactType.HTML_SCRAPE, ArtifactType.HTML_ACTION, ArtifactType.HTML_PRE_SUBMIT}
)

_JSON_TEXT_ARTIFACT_TYPES: frozenset[ArtifactType] = frozenset(
    artifact_type
    for artifact_type in REDACTABLE_TEXT_ARTIFACT_TYPES
    if FILE_EXTENTSION_MAP.get(artifact_type) == "json"
)


# Script files are executed when loaded back, so they get only the multi-field OTP mask, never the full scrub.
# HARs take their own path through `_scrub_har`.
_MULTI_FIELD_TOTP_TEXT_ARTIFACT_TYPES = REDACTABLE_TEXT_ARTIFACT_TYPES | frozenset(
    {
        ArtifactType.EVAL_SCORE,
        ArtifactType.EVAL_TRAJECTORY,
        ArtifactType.EVAL_RUBRICS,
        ArtifactType.SCRIPT_FILE,
    }
)

_WITHHELD_VALUE: str = json.loads(REDACTION_FAILED_STUB)

# An optional UTF-8 byte order mark, any amount of leading whitespace, then the document's first byte.
_JSON_DOCUMENT_START_RE = re.compile(rb"(?:\xef\xbb\xbf)?\s*[\[{]")

_CREDENTIAL_SHAPE_SCRUB_THREAD_BYTES = 32 * 1024


class _WithholdData(Exception):
    pass


def _is_json_document(kind: ArtifactType | None, data: bytes) -> bool:
    # A JSON artifact's root can be a bare number or string (a scalar extraction result).
    return kind in _JSON_TEXT_ARTIFACT_TYPES or _JSON_DOCUMENT_START_RE.match(data) is not None


_RUNS_WARNED_MISSING_CONTEXT: TTLCache[str, bool] = TTLCache(maxsize=10_000, ttl=3600)


def _warn_if_run_context_missing(artifact_type: ArtifactType | None, workflow_run_id: str | None) -> None:
    # The run's Mask Secrets setting and secret values live only in its in-process context, so a write
    # after the context is gone (or from another process) is stored as if the run had opted out.
    # Warned once per run per process to bound log volume.
    if (
        not settings.ENABLE_SECRET_ARTIFACT_REDACTION
        or workflow_run_id is None
        or workflow_run_id in _RUNS_WARNED_MISSING_CONTEXT
    ):
        return
    try:
        if app.WORKFLOW_CONTEXT_MANAGER.redaction_inputs_for_run(workflow_run_id) is not None:
            return
    except Exception:
        return
    _RUNS_WARNED_MISSING_CONTEXT[workflow_run_id] = True
    LOG.warning(
        "No live run context; storing artifact without the run's secret scrub",
        artifact_type=artifact_type,
        workflow_run_id=workflow_run_id,
    )


def _all_runs_artifact_secret_values(artifact_type: ArtifactType | None, workflow_run_id: str | None) -> set[str]:
    # Shorter values match on word boundaries and would rewrite ordinary words such as a short username;
    # browser diagnostics keep the runtime-code floor they already had.
    values = app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(
        workflow_run_id, respect_artifact_redaction_flag=False
    )
    long_values = {value for value in values if len(value) >= MIN_UNANCHORED_SECRET_LENGTH}
    if artifact_type in (ArtifactType.HAR, ArtifactType.BROWSER_CONSOLE_LOG):
        long_values |= app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts(workflow_run_id)
    return long_values


def _resolve_redaction_workflow_run_id(workflow_run_id: str | None) -> str | None:
    if workflow_run_id:
        return workflow_run_id
    context = skyvern_context.current()
    return context.workflow_run_id if context else None


def _placeholder_ids_for_run(workflow_run_id: str | None) -> frozenset[str]:
    # The prompt/response artifacts are the record of what crossed the model boundary, which exempts
    # the run's placeholder ids; scrubbing one here would make the record disagree. Read separately
    # from the secret lookup: losing an exemption only widens the scrub, so it must not take the same
    # bail-out that stops redacting altogether.
    try:
        return app.WORKFLOW_CONTEXT_MANAGER.registered_placeholder_ids_for_run(workflow_run_id)
    except Exception:
        return frozenset()


class _HarRedactionInputs(NamedTuple):
    secret_values: set[str]
    saved_values: set[str] | None
    placeholder_ids: frozenset[str]
    value_parts: frozenset[str] = frozenset()


def _har_value_parts(workflow_run_id: str | None) -> frozenset[str]:
    """The redacted values with their parts, or nothing if none of them holds several. Only the stored recording loses
    the parts: what a run reports about its requests is read from it before, and there the whole value counts."""
    if not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
        return frozenset()
    values_by_run = app.WORKFLOW_CONTEXT_MANAGER.redacted_values_for_run_browsers(workflow_run_id)
    values = frozenset[str]().union(*values_by_run)
    with_parts = values.union(*map(with_value_parts, values_by_run))
    return with_parts if with_parts != values else frozenset()


def _har_redaction_inputs(workflow_run_id: str | None, data: bytes) -> _HarRedactionInputs | None:
    """What a HAR scrub needs from the run, or None when the HAR is stored as is."""
    if data == REDACTION_FAILED_STUB:
        return None
    started = time.thread_time()
    try:
        workflow_run_id = _resolve_redaction_workflow_run_id(workflow_run_id)
        if (
            settings.ENABLE_SECRET_ARTIFACT_REDACTION
            and workflow_run_id is not None
            and app.WORKFLOW_CONTEXT_MANAGER.redaction_inputs_for_run(workflow_run_id) is None
        ):
            raise WorkflowRunContextNotInitialized(workflow_run_id=workflow_run_id)
        if app.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled(workflow_run_id):
            secret_values = app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(
                workflow_run_id
            ) | app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts(workflow_run_id)
            saved_values = app.WORKFLOW_CONTEXT_MANAGER.saved_credential_values_for_run(
                workflow_run_id, whole_browser_except=secret_values
            )
        elif settings.ENABLE_SECRET_ARTIFACT_REDACTION and settings.ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS:
            secret_values = _all_runs_artifact_secret_values(ArtifactType.HAR, workflow_run_id)
            saved_values = app.WORKFLOW_CONTEXT_MANAGER.saved_credential_values_for_run(
                workflow_run_id, whole_browser_except=secret_values
            )
        else:
            secret_values = app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts(workflow_run_id)
            saved_values = set()
            if (
                not settings.ENABLE_SECRET_ARTIFACT_REDACTION
                and not secret_values
                and not skyvern_context.multi_field_totp_masking_task_ids()
            ):
                return None
        value_parts = _har_value_parts(workflow_run_id)
    except Exception:
        if not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
            return None
        _log_withheld(
            "Secret lookup failed; withholding artifact data",
            ArtifactType.HAR,
            data,
            started,
            workflow_run_id=workflow_run_id,
        )
        return _HarRedactionInputs(set(), None, frozenset())
    return _HarRedactionInputs(secret_values, saved_values, _placeholder_ids_for_run(workflow_run_id), value_parts)


def _scrub_har(data: bytes, inputs: _HarRedactionInputs | None) -> bytes:
    if skyvern_context.multi_field_totp_masking_task_ids():
        data = redact_har_bytes(data, set())
    if inputs is None:
        return data
    if inputs.saved_values is None:
        return REDACTION_FAILED_STUB
    started = time.thread_time()
    try:
        data = redact_har_bytes(
            data,
            inputs.secret_values,
            saved_values=inputs.saved_values,
            multi_field_totp=False,
            placeholder_ids=inputs.placeholder_ids,
        )
        return scrub_redacted_values_from_har(data, inputs.value_parts) if inputs.value_parts else data
    except Exception:
        # Redaction was required and did not complete, so the HAR is withheld rather than stored raw.
        _log_withheld("HAR scrub failed; withholding artifact data", ArtifactType.HAR, data, started)
        return REDACTION_FAILED_STUB


def _log_withheld(
    message: str, artifact_type: ArtifactType | None, data: bytes, started: float, **context: str | None
) -> None:
    LOG.warning(
        message,
        artifact_type=artifact_type,
        size_bytes=len(data),
        cpu_seconds=round(time.thread_time() - started, 3),
        exc_info=True,
        **context,
    )


def redacted_value_scrub_inputs(kind: ArtifactType | None, workflow_run_id: str | None) -> frozenset[str]:
    """The values of the run's inputs marked redacted, read apart from the secret lookups, which also hide values
    from the model. ``kind`` is None for a run text column."""
    if not settings.ENABLE_SECRET_ARTIFACT_REDACTION or (
        kind is not None and kind not in REDACTABLE_TEXT_ARTIFACT_TYPES
    ):
        return frozenset()
    try:
        return app.WORKFLOW_CONTEXT_MANAGER.redacted_values_for_run(_resolve_redaction_workflow_run_id(workflow_run_id))
    except Exception:
        LOG.warning("Redacted input lookup failed; storing without that scrub", artifact_type=kind, exc_info=True)
        return frozenset()


def _saved_value_scrub_inputs(workflow_run_id: str | None) -> frozenset[str]:
    """The saved credential values of the run and of the runs it started."""
    if not (
        settings.ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS
        or app.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled(workflow_run_id)
    ):
        return frozenset()
    return frozenset(app.WORKFLOW_CONTEXT_MANAGER.saved_credential_values_for_run(workflow_run_id))


def _redact_saved_values(data: bytes, values: frozenset[str], *, json_document: bool, html_document: bool) -> bytes:
    if json_document and (scrubbed := redact_saved_values_from_json_bytes(data, values)) is not None:
        return scrubbed
    return scrub_text_bytes(data, saved_value_redactor(values), html_document=html_document)


class StoredCopyScrub(NamedTuple):
    kind: ArtifactType
    redacted_values: frozenset[str]
    # None when they could not be read: the data is withheld.
    saved_values: frozenset[str] | None
    placeholder_ids: frozenset[str]


def stored_copy_scrub(kind: ArtifactType, workflow_run_id: str | None) -> StoredCopyScrub | None:
    """What the scrubs of the stored copy need from the run, or None when the data is stored as is."""
    if kind not in REDACTABLE_TEXT_ARTIFACT_TYPES or not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
        return None
    run_id = _resolve_redaction_workflow_run_id(workflow_run_id)
    saved_values: frozenset[str] | None = None
    try:
        saved_values = _saved_value_scrub_inputs(run_id)
    except Exception:
        LOG.warning("Saved credential lookup failed", artifact_type=kind, exc_info=True)
    # Not for a run text column: that is part of what the API returns, and there only the whole value counts.
    redacted_values = with_value_parts(redacted_value_scrub_inputs(kind, run_id))
    return StoredCopyScrub(kind, redacted_values, saved_values, _placeholder_ids_for_run(run_id))


def _scrub_stored_copy(data: bytes, scrub: StoredCopyScrub) -> bytes:
    if data == REDACTION_FAILED_STUB:
        return data
    json_document = _is_json_document(scrub.kind, data)
    html_document = scrub.kind in _HTML_ARTIFACT_TYPES
    started = time.thread_time()
    try:
        if scrub.saved_values is None:
            raise _WithholdData
        find = redacted_value_finder(scrub.redacted_values)
        # A redacted input or a saved value can be a part of a credential that nobody saved: replaced first, it would
        # hide the rest from the scan.
        if settings.ENABLE_ARTIFACT_CREDENTIAL_SHAPE_SCRUB:
            data = redact_credential_shapes_from_bytes(
                data,
                json_document=json_document,
                placeholder_ids=scrub.placeholder_ids,
                saved_values=scrub.saved_values,
                input_spans=find,
            )
        # Before the saved values: an address has to be whole to match, and a short saved number can be part of it.
        if scrub.redacted_values:
            data = scrub_redacted_values_from_bytes(
                data,
                scrub.redacted_values,
                json_document=json_document,
                html_document=html_document,
                saved_values=scrub.saved_values,
                find=find,
            )
        # The known-value scrub before this one has not seen those of the runs that this run started.
        if long_values := {value for value in scrub.saved_values if len(value) >= MIN_UNANCHORED_SECRET_LENGTH}:
            data = _redact_text_bytes(data, scrub.kind, (long_values, scrub.placeholder_ids))
        if scrub.saved_values:
            data = _redact_saved_values(
                data, scrub.saved_values, json_document=json_document, html_document=html_document
            )
        return data
    except Exception:
        _log_withheld("Stored-copy scrub failed; withholding artifact data", scrub.kind, data, started)
        return REDACTION_FAILED_STUB


def scrub_stored_copies_of_entries(entries: dict[str, bytes], pending: dict[str, StoredCopyScrub]) -> dict[str, bytes]:
    return {filename: _scrub_stored_copy(entries[filename], scrub) for filename, scrub in pending.items()}


def _text_redaction_inputs(
    artifact_type: ArtifactType | None, workflow_run_id: str | None
) -> tuple[set[str], frozenset[str]] | None:
    """The secret values and placeholder ids for a text scrub, or None when the data is stored as is.

    Raises `_WithholdData` when the run's settings could not be read and the data must not be stored raw; the caller
    logs it.
    """
    try:
        resolved_workflow_run_id = _resolve_redaction_workflow_run_id(workflow_run_id)
        if not app.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled(resolved_workflow_run_id):
            # A row write (no artifact type) can run before the run's context exists, as create_task_run does.
            if artifact_type is not None:
                _warn_if_run_context_missing(artifact_type, resolved_workflow_run_id)
            if settings.ENABLE_SECRET_ARTIFACT_REDACTION and settings.ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS:
                secret_values = _all_runs_artifact_secret_values(artifact_type, resolved_workflow_run_id)
            elif artifact_type == ArtifactType.BROWSER_CONSOLE_LOG:
                # Runtime-resolved secrets (e.g. verification codes) still redact from browser
                # diagnostics under the global switch alone, matching the workflow-finalization floor.
                secret_values = app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts(
                    resolved_workflow_run_id
                )
            else:
                return None
            if not secret_values and not skyvern_context.multi_field_totp_masking_task_ids():
                return None
        else:
            secret_values = app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(resolved_workflow_run_id)
    except Exception as error:
        if not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
            return None
        # Without the run's settings it is unknown whether this data holds secrets, so it is withheld.
        raise _WithholdData from error
    placeholder_ids = _placeholder_ids_for_run(resolved_workflow_run_id)
    if not secret_values and not skyvern_context.multi_field_totp_masking_task_ids():
        return None
    return secret_values, placeholder_ids


def _redact_text_bytes(
    data: bytes, artifact_type: ArtifactType | None, inputs: tuple[set[str], frozenset[str]]
) -> bytes:
    secret_values, placeholder_ids = inputs
    if secret_values and _is_json_document(artifact_type, data):
        scrubbed = redact_secrets_from_json_bytes(data, secret_values, placeholder_ids=placeholder_ids)
        if scrubbed is not None:
            return scrubbed
    return redact_secrets_from_bytes(data, secret_values, multi_field_totp=False, placeholder_ids=placeholder_ids)


def scrub_run_bytes_sync(
    kind: ArtifactType,
    data: bytes,
    workflow_run_id: str | None = None,
    *,
    defer_stored_copy_scrubs: bool = False,
) -> bytes:
    """Async callers use `scrub_run_bytes`, which moves the HAR and stored-copy scrubs off the event loop.

    With `defer_stored_copy_scrubs`, the caller runs the scrubs of `stored_copy_scrub` itself, later.
    """
    if kind == ArtifactType.HAR:
        return _scrub_har(data, _har_redaction_inputs(workflow_run_id, data))
    data = _redact_known_secret_values(kind, data, workflow_run_id)
    if defer_stored_copy_scrubs or (scrub := stored_copy_scrub(kind, workflow_run_id)) is None:
        return data
    return _scrub_stored_copy(data, scrub)


def _redact_known_secret_values(kind: ArtifactType, data: bytes, workflow_run_id: str | None) -> bytes:
    if kind in _MULTI_FIELD_TOTP_TEXT_ARTIFACT_TYPES:
        data = redact_multi_field_totp_artifact_bytes(data)
    if kind not in REDACTABLE_TEXT_ARTIFACT_TYPES:
        return data
    started = time.thread_time()
    try:
        inputs = _text_redaction_inputs(kind, workflow_run_id)
    except _WithholdData:
        _log_withheld("Secret lookup failed; withholding artifact data", kind, data, started)
        return REDACTION_FAILED_STUB
    if inputs is None:
        return data
    return _redact_text_bytes(data, kind, inputs)


async def scrub_run_bytes(kind: ArtifactType, data: bytes, workflow_run_id: str | None = None) -> bytes:
    # A HAR can be tens of MB and its scrub parses and re-serializes the whole JSON. The run's secret
    # sets are read on the event loop, which owns them; only the scrub runs in the thread.
    if kind == ArtifactType.HAR:
        return await asyncio.to_thread(_scrub_har, data, _har_redaction_inputs(workflow_run_id, data))
    data = _redact_known_secret_values(kind, data, workflow_run_id)
    scrub = stored_copy_scrub(kind, workflow_run_id)
    if scrub is None:
        return data
    # The scan holds the GIL inside each regex call, so the thread only lets the loop run between calls. Crafted input
    # under this size was measured at 2.2 to 2.9 s of CPU per MB worst case, so it holds the loop under 0.1 s, but the
    # patterns of a long saved value can take longer than that to compile.
    if scrub.saved_values or len(data) >= _CREDENTIAL_SHAPE_SCRUB_THREAD_BYTES:
        return await asyncio.to_thread(_scrub_stored_copy, data, scrub)
    return _scrub_stored_copy(data, scrub)


def scrub_shared_console_log(
    data: bytes,
    secret_values: set[str],
    inputs_by_run: Collection[frozenset[str]],
    placeholder_ids: frozenset[str],
) -> bytes:
    """For a log that all runs of a browser wrote into; the storing run's own scrub comes later. Each run's inputs get
    their own pattern, so a new run compiles only its own."""
    inputs_by_run = [with_value_parts(values) for values in inputs_by_run]
    text = redact_multi_field_totp_artifact_bytes(data).decode("utf-8", errors="replace")
    finders = filter(None, map(redacted_value_finder, inputs_by_run))
    inputs = (span for find in finders for span in find(text))
    kept_ids = placeholder_ids if settings.ENABLE_ARTIFACT_CREDENTIAL_SHAPE_SCRUB else None
    # The browser writes whole addresses into its log, and a page can split a value over the boxes of one.
    address_spans = redacted_value_address_finder(inputs_by_run) if any(inputs_by_run) else None
    return redact_every_match(text, secret_values, inputs, kept_ids, address_spans).encode()


# Run text the repositories scrub on write, as `table.column`. Columns read back as a later block's input
# stay raw and are listed with a reason in a separate write-exceptions list.
RUN_TEXT_COLUMNS: frozenset[str] = frozenset(
    {
        "actions.reasoning",
        "actions.response",
        "actions.input_or_select_context",
        "tasks.failure_reason",
        "tasks.failure_category",
        "tasks.errors",
        "workflow_runs.failure_reason",
        "workflow_runs.failure_category",
        "workflow_run_attempts.failure_reason",
        "workflow_run_attempts.failure_category",
        "observer_cruises.failure_category",
        "outlook_send_dispatches.block_label",
        "workflow_run_blocks.output",
        "workflow_run_blocks.capped_output",
        "workflow_run_blocks.failure_reason",
        "workflow_run_blocks.prompt",
        "workflow_run_blocks.loop_values",
        "workflow_run_blocks.current_value",
        "observer_thoughts.user_input",
        "observer_thoughts.observation",
        "observer_thoughts.thought",
        "observer_thoughts.answer",
        "observer_thoughts.output",
        "task_generations.llm_prompt",
        "task_generations.llm_response",
        "task_runs.searchable_text",
        "script_fallback_episodes.error_message",
        "employee_cases.title",
        "employee_cases.notes",
        "employee_cases.approved_sender",
        "employee_run_history.text",
        "employee_run_history.data",
    }
)

# Keys of `actions.action_json` scrubbed of secrets like their columns; a hydrated action takes them over the columns.
# Redacted input values stay in every key: script generation and the Task V2 answer read the stored action back.
ACTION_JSON_SCRUBBED_KEYS: tuple[str, ...] = ("reasoning", "response")


# Machine codes in a `tasks.errors` row: retry policy, the diagnostic dedupe and the rerun reset read them back.
_ERROR_ROW_MACHINE_KEYS: tuple[str, ...] = ("error_type", "error_code")

# Machine codes in a `failure_category` entry: reporting reads `[0].category`, and the engine reads the reason
# code and confidence. Its `reasoning` can quote the run's failure text.
_FAILURE_CATEGORY_MACHINE_KEYS: tuple[str, ...] = ("category", "confidence_float", "reason_code")

# Keys of a step's output that hold what the page showed and the model wrote; the others are codes, counts and times.
_STEP_OUTPUT_CONTENTS: frozenset[str] = frozenset({"action_results", "actions_and_results", "browser_metadata"})

# Block output keys read back by the engine: the terminal outcome copies failure_category onto the run, and the
# download count subtracts the generated and withdrawn file ids. A withheld output keeps them, less their free text.
_BLOCK_OUTPUT_WITHHELD_KEPT_KEYS: frozenset[str] = frozenset(
    {"failure_category", GENERATED_FILE_ARTIFACT_IDS_KEY, WITHDRAWN_FILE_ARTIFACT_IDS_KEY}
)


# Free text inside a kept subtree: classifier and user-error reasoning.
_WITHHELD_KEPT_FREE_TEXT_KEYS: frozenset[str] = frozenset({"reasoning"})


def _withheld_in_shape(value: Any, kept_keys: frozenset[str] = frozenset()) -> Any:
    if isinstance(value, str):
        return REDACTED_SECRET_PLACEHOLDER
    if isinstance(value, dict):
        # A key that is not an identifier can be run data (an email or account number keying a loop output); its
        # keyed digest keeps keys distinct. Identifier keys are the shape the engine reads.
        return {
            key if not isinstance(key, str) or key.isidentifier() else _withheld_text(key.encode()): (
                _kept_without_free_text(item) if key in kept_keys else _withheld_in_shape(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_withheld_in_shape(item) for item in value]
    return value


def _kept_without_free_text(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                REDACTED_SECRET_PLACEHOLDER
                if key in _WITHHELD_KEPT_FREE_TEXT_KEYS and isinstance(item, str)
                else _kept_without_free_text(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_kept_without_free_text(item) for item in value]
    return value


@overload
def scrub_run_text(text: str, workflow_run_id: str | None = None, *, redacted_inputs: bool = True) -> str: ...


@overload
def scrub_run_text(text: None, workflow_run_id: str | None = None, *, redacted_inputs: bool = True) -> None: ...


@overload
def scrub_run_text(
    text: str | None, workflow_run_id: str | None = None, *, redacted_inputs: bool = True
) -> str | None: ...


def scrub_run_text(text: str | None, workflow_run_id: str | None = None, *, redacted_inputs: bool = True) -> str | None:
    """Scrub display text with the text-artifact tiers; text whose run settings cannot be read is withheld.
    `redacted_inputs` is off for text the engine reads back as data."""
    if not text:
        return text
    original = text.encode("utf-8", errors="surrogatepass")
    data = redact_multi_field_totp_artifact_bytes(original)
    started = time.thread_time()
    try:
        inputs = _text_redaction_inputs(None, workflow_run_id)
    except _WithholdData:
        _log_withheld("Secret lookup failed; withholding run text", None, original, started)
        return _withheld_text(original)
    if inputs is not None:
        data = _redact_text_bytes(data, None, inputs)
    try:
        # Plain replacement keeps the bytes around a match, so one text still ends with another after both are scrubbed.
        if redacted_inputs:
            data = scrub_redacted_values_from_bytes(data, redacted_value_scrub_inputs(None, workflow_run_id))
    except Exception:
        _log_withheld("Redacted input scrub failed; withholding run text", None, original, started)
        return _withheld_text(original)
    return text if data == original else data.decode("utf-8", errors="replace")


def _withheld_text(original: bytes) -> str:
    return _withheld_texts(original)[0]


def _withheld_texts(original: bytes) -> tuple[str, ...]:
    # A keyed digest of the original lets its own writer recognize the row on a re-read; it reveals nothing without
    # the secret, and two different texts never share a withheld value.
    digests = stored_digests(SigningScope.shared, b"run-text-withheld-v1\0" + original)
    return tuple(f"{_WITHHELD_VALUE} ({digest[:16]})" for digest in digests)


def scrub_run_json(
    value: Any,
    workflow_run_id: str | None = None,
    *,
    withheld_kept_keys: frozenset[str] = frozenset(),
    redacted_inputs: bool = True,
    kept_values: Collection[str] = (),
) -> Any:
    """Scrub the strings inside a JSON column value; the value keeps its shape and is never replaced by a stub.

    When the run's settings cannot be read, every string inside is replaced by the placeholder, except under the
    top-level `withheld_kept_keys`. `kept_values` are secrets that this value is meant to show. `redacted_inputs` is
    off for a value whose stored copy is compared or read back as data: the loose match on redacted inputs can change
    a URL, a date or a label.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    try:
        original = json.dumps(value, default=pydantic_encoder).encode()
    except (TypeError, ValueError):
        LOG.warning("Run value is not JSON; storing it without the secret scrub", exc_info=True)
        return value
    data = redact_multi_field_totp_artifact_bytes(original)
    started = time.thread_time()
    try:
        inputs = _text_redaction_inputs(None, workflow_run_id)
    except _WithholdData:
        _log_withheld("Secret lookup failed; withholding run value", None, original, started)
        return _withheld_in_shape(json.loads(original), withheld_kept_keys)
    if inputs is not None:
        secret_values, placeholder_ids = inputs
        scrubbed = redact_secrets_from_json_bytes(
            data, secret_values.difference(kept_values), placeholder_ids=placeholder_ids
        )
        if scrubbed is None:
            return _withheld_in_shape(json.loads(original), withheld_kept_keys)
        data = scrubbed
    if redacted_inputs:
        try:
            data = scrub_redacted_values_from_bytes(
                data, redacted_value_scrub_inputs(None, workflow_run_id), json_document=True
            )
        except Exception:
            _log_withheld("Redacted input scrub failed; withholding run value", None, original, started)
            return _withheld_in_shape(json.loads(original), withheld_kept_keys)
    if data == original:
        return value
    try:
        # Two keys scrubbed to the same placeholder would drop an entry on load.
        return json.loads(data, object_pairs_hook=unique_json_keys)
    except ValueError:
        LOG.warning("Scrubbed run value is not JSON; withholding its strings", exc_info=True)
        return _withheld_in_shape(json.loads(original), withheld_kept_keys)


def _values_kept_in_block_output(workflow_run_id: str | None) -> set[str]:
    return {
        # The output is the only place where the customer can read a password that the run made.
        *skyvern_context.new_account_passwords().values(),
        *app.WORKFLOW_CONTEXT_MANAGER.readable_usernames_for_run(_resolve_redaction_workflow_run_id(workflow_run_id)),
    }


def scrub_block_output(output: Any, workflow_run_id: str | None = None) -> Any:
    # The script-run path and download-link renewal read the stored output back, and it is the workflow's result.
    return scrub_run_json(
        output,
        workflow_run_id,
        withheld_kept_keys=_BLOCK_OUTPUT_WITHHELD_KEPT_KEYS,
        redacted_inputs=False,
        kept_values=_values_kept_in_block_output(workflow_run_id),
    )


async def log_if_scrub_changes_output(output: Any, workflow_run_id: str, block_type: str) -> None:
    """Count the outputs that a run stores as they are and that `scrub_block_output` would change. The line names no
    value, only what type each one is."""
    try:
        inputs = _text_redaction_inputs(None, workflow_run_id)
        if inputs is None:
            return
        secret_values, placeholder_ids = inputs
        run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
        types_by_value = run_context.types_by_secret_value(
            app.WORKFLOW_CONTEXT_MANAGER.get_one_time_codes_for_run(workflow_run_id)
        )
        values_by_type: defaultdict[str, set[str]] = defaultdict(set)
        for value in secret_values - _values_kept_in_block_output(workflow_run_id):
            length = "under_8" if len(value) < MIN_UNANCHORED_SECRET_LENGTH else "8_or_more"
            # Only a sign-in link and its token are neither among the run's secrets nor a code.
            for value_type in types_by_value.get(value, {"sign_in_link"}):
                values_by_type[f"{value_type}:{length}"].add(value)
        # An output can be tens of MB, so only the run's secrets are read on the event loop.
        value_types = await asyncio.to_thread(_value_types_in_output, output, values_by_type, placeholder_ids)
        if value_types:
            LOG.info(
                "Stored run output differs from its masked copy",
                organization_id=run_context.organization_id,
                workflow_permanent_id=run_context.workflow_permanent_id,
                block_type=block_type,
                mask_secrets=run_context.mask_secrets,
                value_types=value_types,
            )
    except Exception as error:
        LOG.warning("Could not compare a run output with its masked copy", error_type=type(error).__name__)


def _value_types_in_output(
    output: Any, values_by_type: dict[str, set[str]], placeholder_ids: frozenset[str]
) -> list[str]:
    data = json.dumps(output, default=pydantic_encoder).encode()
    value_types = {
        value_type
        for value_type, values in values_by_type.items()
        if redact_secrets_from_json_bytes(data, values, placeholder_ids=placeholder_ids) != data
    }
    # A code typed digit by digit is not among the run's secret values.
    if redact_multi_field_totp_artifact_bytes(data) != data:
        value_types.add("login_code:under_8")
    return sorted(value_types)


def _scrub_rows_keeping(
    rows: list[Any], workflow_run_id: str | None, machine_keys: tuple[str, ...], *, redacted_inputs: bool = True
) -> list[Any]:
    scrubbed = scrub_run_json(rows, workflow_run_id, redacted_inputs=redacted_inputs)
    return [
        {**row, **{key: original[key] for key in machine_keys if key in original}}
        if isinstance(row, dict) and isinstance(original, dict)
        else row
        for row, original in zip(scrubbed, rows)
    ]


def scrub_run_errors(errors: Sequence[dict[str, Any]], workflow_run_id: str | None = None) -> list[dict[str, Any]]:
    """`scrub_run_json` over `tasks.errors` rows; each row keeps its `error_type` and `error_code` as given."""
    # Redacted inputs stay: the agent matches a new error against the stored rows, and the rows are returned as data.
    return _scrub_rows_keeping(list(errors), workflow_run_id, _ERROR_ROW_MACHINE_KEYS, redacted_inputs=False)


@overload
def scrub_failure_category(categories: None, workflow_run_id: str | None = None) -> None: ...


@overload
def scrub_failure_category(
    categories: list[dict[str, Any]], workflow_run_id: str | None = None
) -> list[dict[str, Any]]: ...


def scrub_failure_category(
    categories: list[dict[str, Any]] | None, workflow_run_id: str | None = None
) -> list[dict[str, Any]] | None:
    """`scrub_run_json` over `failure_category` entries; each keeps its category, reason code and confidence."""
    if not categories:
        return categories
    rows = list(categories)
    scrubbed = _scrub_rows_keeping(rows, workflow_run_id, _FAILURE_CATEGORY_MACHINE_KEYS)
    if not any(is_final_har_user_match_entry(row) for row in rows):
        return scrubbed
    # The final match's claim is compared for equality after this round trip and is never shown.
    claims = _scrub_rows_keeping(rows, workflow_run_id, _FAILURE_CATEGORY_MACHINE_KEYS, redacted_inputs=False)
    return [claim if is_final_har_user_match_entry(row) else entry for row, entry, claim in zip(rows, scrubbed, claims)]


def stored_text_matches(stored: str | None, original: str | None, workflow_run_id: str | None = None) -> bool:
    """Whether a re-read column holds `original` as a scrubbed run text writer stores it: raw, scrubbed or withheld."""
    if stored == original:
        return True
    if not stored or not original:
        return False
    if stored in _withheld_texts(original.encode("utf-8", errors="surrogatepass")):
        return True
    return stored == scrub_run_text(original, workflow_run_id)


def stored_run_copy(value: Any, *, organization_id: str | None) -> Any:
    """`value` as its row holds it: for an organization whose runs are not recorded, a fixed text or nothing."""
    if not value or app.AGENT_FUNCTION.may_record_runs(organization_id):
        return value
    return SCRUBBED_VALUE if isinstance(value, str) else None


def stored_step_output(output: dict[str, Any], *, organization_id: str | None) -> dict[str, Any]:
    """A step's output as its row holds it: for such an organization, without the page's and the model's texts."""
    if app.AGENT_FUNCTION.may_record_runs(organization_id):
        return output
    kept = {key: value for key, value in output.items() if key not in _STEP_OUTPUT_CONTENTS}
    kept["errors"] = [{**error, "reasoning": SCRUBBED_VALUE} for error in output.get("errors", [])]
    if still_loading := output.get("page_still_loading"):
        kept["page_still_loading"] = {**still_loading, "requests": []}
    return kept


def only_decision(answer: Any) -> Any:
    """What stays of a model's answer on conditions: the number and the result of each, and nothing else it wrote."""
    if isinstance(answer, list):
        return [only_decision(entry) for entry in answer]
    if not isinstance(answer, dict):
        return answer if isinstance(answer, bool) else None
    if "evaluations" in answer:
        return {"evaluations": only_decision(answer["evaluations"])}
    kept = {"condition_index": int, "result": bool}
    return {key: answer[key] for key, kind in kept.items() if type(answer.get(key)) is kind}


def scrub_run_value(obj: Any, workflow_run_id: str | None = None, *, redacted_inputs: bool = True) -> Any:
    """`scrub_run_text` for a str, `scrub_run_json` for a dict or list; other values pass through."""
    if isinstance(obj, str):
        return scrub_run_text(obj, workflow_run_id, redacted_inputs=redacted_inputs)
    if isinstance(obj, (dict, list)):
        return scrub_run_json(obj, workflow_run_id, redacted_inputs=redacted_inputs)
    return obj
