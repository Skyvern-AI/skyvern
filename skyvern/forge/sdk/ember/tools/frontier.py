"""Copilot agent tools — native handlers, hooks, and registration."""

from __future__ import annotations

import ast
import json
import pickle
import re
import textwrap
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, replace
from hashlib import sha256
from pathlib import PurePosixPath
from threading import Lock
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlparse
from uuid import uuid4

import structlog
from cachetools import LRUCache, cached

try:
    from bs4 import BeautifulSoup  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover — bs4 is a transitive dep but discovery degrades gracefully without it.
    BeautifulSoup = None  # type: ignore[assignment, misc]
from jinja2 import TemplateError
from jinja2 import nodes as jinja_nodes
from jinja2.sandbox import SandboxedEnvironment
from pydantic import JsonValue

from skyvern.constants import SCRUBBED_VALUE
from skyvern.forge import app
from skyvern.forge.sdk.ember.agent_context import FrontierStartProvenance
from skyvern.forge.sdk.ember.build_test_outcome import RecordedBuildTestOutcome, UpstreamOutputNotSupplied
from skyvern.forge.sdk.ember.code_block_synthesis import code_contains_credential_fill
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.ember.failure_tracking import (
    _blocks_by_label,
    _canonical_block_config,
    _execution_block_config,
    block_shape_hashes_by_label,
)
from skyvern.forge.sdk.ember.frontier_provenance_dump import (
    definition_payload,
    frontier_dump_root,
    trust_snapshot,
    write_packet,
)
from skyvern.forge.sdk.ember.input_references import jinja_roots, keys_named_in, root_parameter_key
from skyvern.forge.sdk.ember.output_contracts import declared_workflow_parameter_keys
from skyvern.forge.sdk.ember.output_utils import INTERNAL_VALIDATION_FAILURE_PREFIX
from skyvern.forge.sdk.ember.repair_origin_run import (
    CompletedOutputSource,
    OriginBlockOutput,
    OriginExecutionSettings,
    OriginInputValue,
    OriginOutputRefusal,
    OriginOutputRefusalDetail,
    OriginOutputSnapshot,
    OutputSourceKind,
    RefusedOutputSource,
    RunOutputCarrier,
    SelectedOutputSource,
    current_named_output_source,
    origin_snapshot,
    without_named_output_source,
)
from skyvern.forge.sdk.ember.runtime import AgentContext, resolve_browser_state_for_context
from skyvern.forge.sdk.ember.turn_origin import TurnOrigin
from skyvern.forge.sdk.ember.workflow_block_traversal import workflow_block_locations
from skyvern.forge.sdk.ember.workflow_yaml import _process_workflow_yaml, ember_round_trip_definition
from skyvern.forge.sdk.workflow.block_goal_wrapping import wrap_workflow_block_goals
from skyvern.forge.sdk.workflow.block_notes import definition_step_notes
from skyvern.forge.sdk.workflow.code_block_steps import bind_referenced_parameters_in_yaml
from skyvern.forge.sdk.workflow.models.block import (
    _CODE_BLOCK_BROWSER_GLOBALS,
    Block,
    BlockTypeVar,
    CodeBlock,
    ConditionalBlock,
    ForLoopBlock,
    HttpRequestBlock,
    WhileLoopBlock,
    WorkflowTriggerBlock,
    _names_a_loop,
    extract_file_url_from_block_output,
    get_all_blocks,
    jinja_sandbox_env,
)
from skyvern.forge.sdk.workflow.models.integration_action_block import runnable_blocks
from skyvern.forge.sdk.workflow.models.parameter import (
    RESERVED_PARAMETER_KEYS,
    ContextParameter,
    OutputParameter,
    Parameter,
    WorkflowParameter,
)
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.utils.yaml_loader import safe_load_no_dates

from ._shared import (
    _block_type_name,
    _executable_workflow_block_labels,
    _fallback_page_info,
    _valid_runtime_anchor_url,
    _workflow_definition_block_labels,
    _workflow_yaml_blocks_by_label,
)

LOG = structlog.get_logger()


OutputReferenceKind = Literal["template", "parameter_keys", "loop_over"]
# The (producer, run) pairs one call already refused, with why; a verified output with no receipt has no run id.
RejectedOutputSources = dict[tuple[str, str | None], OriginOutputRefusalDetail]
UnanchoredPlan = tuple[list[str], dict[str, Any], str | None]
FrontierPlan = tuple[list[str], dict[str, Any], str | None, FrontierStartProvenance]


@dataclass(frozen=True, slots=True)
class FrontierRequest:
    requested_labels: list[str]
    old_definition: WorkflowDefinition | None
    new_definition: WorkflowDefinition | None
    runtime_page_url: str | None

    def plan(self, ctx: AgentContext) -> FrontierPlan:
        return _plan_frontier(
            ctx, list(self.requested_labels), self.old_definition, self.new_definition, self.runtime_page_url
        )


_BLOCK_TYPES_STATE_ESTABLISHER = frozenset({"navigation", "login", "goto_url"})

_BLOCK_TYPES_SIGN_IN = frozenset({"login"})

# Calls that say nothing about the page that is open, so code can make them before it opens its own.
_PAGE_SETUP_BEFORE_OPENING = frozenset(
    {"set_default_timeout", "set_default_navigation_timeout", "set_viewport_size", "on", "once", "route"}
    | {"set_extra_http_headers", "add_init_script", "expect_download", "context"}
    | {"expect_response", "expect_request", "expect_navigation", "expect_event", "wait_for_timeout"}
)

_BLOCK_TYPES_ON_THE_PAGE = frozenset(
    {
        BlockType.TASK,
        BlockType.TaskV2,
        BlockType.VALIDATION,
        BlockType.ACTION,
        BlockType.NAVIGATION,
        BlockType.EXTRACTION,
        BlockType.LOGIN,
        BlockType.FILE_DOWNLOAD,
        BlockType.PRINT_PAGE,
        BlockType.AGENT_STEP,
    }
)

# A step of any other type counts as one that uses the browser.
_BLOCK_TYPES_WITHOUT_BROWSER_OR_FILES = frozenset(
    {
        BlockType.TEXT_PROMPT,
        BlockType.WAIT,
        BlockType.WEB_SEARCH,
        BlockType.GOOGLE_SHEETS_READ,
        BlockType.GOOGLE_SHEETS_WRITE,
        BlockType.POWERBI_QUERY,
        BlockType.TERMINATE,
    }
)
_BLOCK_TYPES_ON_FILES_ONLY = frozenset(
    {
        BlockType.DOWNLOAD_TO_S3,
        BlockType.UPLOAD_TO_S3,
        BlockType.FILE_UPLOAD,
        BlockType.SEND_EMAIL,
        BlockType.FILE_URL_PARSER,
        BlockType.PDF_PARSER,
        BlockType.PDF_FILL,
        BlockType.SPLIT_PDF,
        BlockType.EMAIL_INBOX,
        BlockType.DATA_EXPORT,
    }
)
# `globals`, `locals` and `vars` can reach the page without naming it.
_CODE_NAMES_ON_RUN_STATE = _CODE_BLOCK_BROWSER_GLOBALS | {"globals", "locals", "vars"}
_CODE_NAMES_ON_FILES_ONLY = frozenset({"read_document_text", "read_run_file", "publish_file"})

# A person can open one in a human interaction step. An integration action has this type only when the block it runs
# as is not known before the run.
_BLOCK_TYPES_THAT_OPEN_A_PAGE = (
    BlockType.GOTO_URL,
    BlockType.TaskV2,
    BlockType.AGENT_STEP,
    BlockType.HUMAN_INTERACTION,
    BlockType.INTEGRATION_ACTION,
)

# What code does with `page` that leaves an empty browser empty. Any other use of it could open a page.
_PAGE_USES_THAT_OPEN_NOTHING = (_PAGE_SETUP_BEFORE_OPENING - {"context"}) | frozenset(
    {"locator", "frame_locator", "get_by_role", "get_by_text", "get_by_label", "get_by_placeholder", "get_by_test_id"}
    | {"get_by_title", "get_by_alt_text", "query_selector", "query_selector_all", "wait_for_selector"}
    | {"wait_for_load_state", "click", "dblclick", "fill", "type", "press", "check", "uncheck", "select_option"}
    | {"set_input_files", "hover", "focus", "tap", "keyboard", "mouse", "title", "url", "content", "inner_text"}
    | {"inner_html", "text_content", "get_attribute", "input_value", "is_visible", "is_enabled", "is_checked"}
    | {"screenshot"}
)

# Bounds the walk into nested blocks; workflows nest a few levels, not hundreds.
_MAX_BLOCK_NESTING_DEPTH = 10

_JINJA_RUNTIME_GLOBAL_ROOTS = frozenset(SandboxedEnvironment().globals)
_JINJA_LITERAL_ROOTS = frozenset({"none", "true", "false"})
_JINJA_SPECIAL_CONTEXT_ROOTS = frozenset({"loop", "self", "varargs", "kwargs"})
_SKYVERN_TEMPLATE_CONTEXT_ROOTS = frozenset(RESERVED_PARAMETER_KEYS) | frozenset(
    {
        "parameters",
        "browser_session_id",
        "organization_id",
        # Conditional / branch evaluation roots — see BranchEvaluationContext.build_template_data.
        "params",
        "outputs",
        "environment",
        "env",
        "llm",
    }
)
_TEMPLATE_BUILTIN_ROOTS = (
    _JINJA_RUNTIME_GLOBAL_ROOTS | _JINJA_LITERAL_ROOTS | _JINJA_SPECIAL_CONTEXT_ROOTS | _SKYVERN_TEMPLATE_CONTEXT_ROOTS
)

# Keep this to grammatical glue only. Workflow/action words are intentionally
# not filtered; the two-token stale threshold is the conservative guardrail.
_BLOCK_METADATA_STOPWORDS = frozenset({"and", "for", "the", "with"})


# Minimum length to apply the trailing-``s`` plural strip; below this we
# leave the token alone so words like ``is``/``us``/``has`` aren't mangled.
_MIN_STEMMABLE_TOKEN_LEN = 5


def _metadata_token(token: str) -> str:
    token = token.lower()
    if len(token) >= _MIN_STEMMABLE_TOKEN_LEN and token.endswith("s"):
        token = token[:-1]
    return token


def _metadata_tokens(value: Any) -> set[str]:
    if not isinstance(value, str):
        return set()
    tokens: set[str] = set()
    for token in re.findall(r"[A-Za-z0-9]+", value):
        normalized = _metadata_token(token)
        if len(normalized) <= 2 or normalized in _BLOCK_METADATA_STOPWORDS:
            continue
        tokens.add(normalized)
    return tokens


def _semantic_tokens_from_yaml(value: Any, *, exclude_keys: frozenset[str]) -> set[str]:
    tokens: set[str] = set()
    if isinstance(value, str):
        return _metadata_tokens(value)
    if isinstance(value, list):
        for item in value:
            tokens.update(_semantic_tokens_from_yaml(item, exclude_keys=exclude_keys))
        return tokens
    if isinstance(value, dict):
        for key, item in value.items():
            if key in exclude_keys:
                continue
            tokens.update(_semantic_tokens_from_yaml(item, exclude_keys=exclude_keys))
    return tokens


def _stale_metadata_reason(
    *,
    field_name: str,
    field_value: Any,
    prior_block: dict[str, Any],
    submitted_block: dict[str, Any],
    current_exclude_keys: frozenset[str],
) -> str | None:
    tokens = _metadata_tokens(field_value)
    if len(tokens) < 2:
        return None

    prior_tokens = _semantic_tokens_from_yaml(prior_block, exclude_keys=current_exclude_keys)
    current_tokens = _semantic_tokens_from_yaml(submitted_block, exclude_keys=current_exclude_keys)
    removed_tokens = prior_tokens - current_tokens
    if len(tokens & removed_tokens) < 2:
        return None

    return f"{field_name} {field_value!r} appears stale"


def _prior_blocks_by_unique_title(prior_by_label: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    titled = [(b["title"], b) for b in prior_by_label.values() if isinstance(b.get("title"), str) and b["title"]]
    counts = Counter(title for title, _ in titled)
    return {title: block for title, block in titled if counts[title] == 1}


_STALE_BASE_EXCLUDE = frozenset({"label", "next_block_label"})
_STALE_TITLE_EXCLUDE = frozenset({"label", "title", "next_block_label"})


def _stale_for_renamed_label(
    label: str,
    submitted_block: dict[str, Any],
    prior_by_unique_title: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    submitted_title = submitted_block.get("title")
    # Title-less blocks intentionally skip the renamed-label path: with no
    # title there is no cross-reference to a prior block, so we'd be
    # guessing whether the rename was warranted.
    if not (isinstance(submitted_title, str) and submitted_title):
        return None
    prior_block = prior_by_unique_title.get(submitted_title)
    if prior_block is None:
        return None
    title_reason = _stale_metadata_reason(
        field_name="title",
        field_value=submitted_title,
        prior_block=prior_block,
        submitted_block=submitted_block,
        current_exclude_keys=_STALE_TITLE_EXCLUDE,
    )
    if not title_reason:
        return None
    return {"label": label, "reasons": [title_reason]}


def _stale_for_matched_label(
    label: str,
    submitted_block: dict[str, Any],
    prior_block: dict[str, Any],
) -> dict[str, Any] | None:
    reasons: list[str] = []
    submitted_title = submitted_block.get("title")
    prior_title = prior_block.get("title")
    title_reason = None
    if isinstance(submitted_title, str) and submitted_title and submitted_title == prior_title:
        title_reason = _stale_metadata_reason(
            field_name="title",
            field_value=submitted_title,
            prior_block=prior_block,
            submitted_block=submitted_block,
            current_exclude_keys=_STALE_TITLE_EXCLUDE,
        )
        if title_reason:
            reasons.append(title_reason)

    # When the title was already flagged stale, exclude its tokens from the
    # label-stale comparison so the same words don't double-count; otherwise
    # the title's tokens are stable content that should weigh in.
    label_exclude_keys = _STALE_TITLE_EXCLUDE if title_reason else _STALE_BASE_EXCLUDE
    label_reason = _stale_metadata_reason(
        field_name="label",
        field_value=label,
        prior_block=prior_block,
        submitted_block=submitted_block,
        current_exclude_keys=label_exclude_keys,
    )
    if label_reason:
        reasons.insert(0, label_reason)

    if not reasons:
        return None
    return {"label": label, "reasons": reasons}


def _detect_stale_block_metadata(submitted_yaml: str | None, prior_yaml: str | None) -> list[dict[str, Any]]:
    """Find corrected blocks whose old label/title no longer matches their revised goal text."""
    prior_by_label = _workflow_yaml_blocks_by_label(prior_yaml)
    submitted_by_label = _workflow_yaml_blocks_by_label(submitted_yaml)
    if not prior_by_label or not submitted_by_label:
        return []

    prior_by_unique_title = _prior_blocks_by_unique_title(prior_by_label)

    stale_items: list[dict[str, Any]] = []
    for label, submitted_block in submitted_by_label.items():
        prior_block = prior_by_label.get(label)
        if prior_block is None:
            item = _stale_for_renamed_label(label, submitted_block, prior_by_unique_title)
        else:
            item = _stale_for_matched_label(label, submitted_block, prior_block)
        if item is not None:
            stale_items.append(item)
    return stale_items


_STALE_BLOCK_METADATA_MESSAGE_LIMIT = 5


def _stale_block_metadata_message(items: list[dict[str, Any]]) -> str:
    details = []
    for item in items[:_STALE_BLOCK_METADATA_MESSAGE_LIMIT]:
        label = item.get("label", "?")
        reasons = item.get("reasons") or []
        detail = "; ".join(str(reason) for reason in reasons)
        details.append(f"{label}: {detail}")
    if len(items) > _STALE_BLOCK_METADATA_MESSAGE_LIMIT:
        details.append(f"(and {len(items) - _STALE_BLOCK_METADATA_MESSAGE_LIMIT} more)")
    joined = "; ".join(details)
    return (
        f"{INTERNAL_VALIDATION_FAILURE_PREFIX}corrected block metadata still appears stale. "
        "When changing a user's requested subject, URL, or action, rename affected block labels and titles "
        "to match the revised goal, and update next_block_label, block_labels, and Jinja references accordingly. "
        f"Stale metadata: {joined}"
    )


def _find_invalidated_labels(
    old_definition: object | None,
    new_definition: object | None,
    requested_labels: list[str],
) -> set[str]:
    """Return the set of requested labels whose behavior is invalidated.

    A label is invalidated when its own config changed or when any upstream
    label in the requested chain was invalidated (downstream trust propagates
    forward).
    """
    old_by_label = _blocks_by_label(old_definition)
    new_by_label = _blocks_by_label(new_definition)
    old_notes = definition_step_notes(old_definition) if old_definition else {}
    new_notes = definition_step_notes(new_definition) if new_definition else {}
    invalidated: set[str] = set()
    upstream_invalidated = False
    for label in requested_labels:
        if upstream_invalidated:
            invalidated.add(label)
            continue
        old_block = old_by_label.get(label)
        new_block = new_by_label.get(label)
        if old_block is None or new_block is None:
            invalidated.add(label)
            upstream_invalidated = True
            continue
        if _execution_block_config(old_block, old_notes) != _execution_block_config(new_block, new_notes):
            invalidated.add(label)
            upstream_invalidated = True
    return invalidated


def _earliest_invalidated(requested_labels: list[str], invalidated: set[str]) -> str | None:
    for label in requested_labels:
        if label in invalidated:
            return label
    return None


def _clear_runtime_anchor_evidence(ember_ctx: Any) -> None:
    # Clears the runtime-anchor *trust* flags only. evidence.current_url /
    # page_title / workflow_run_id are left intact: an edit does not move the
    # browser, so they remain accurate observational context — the cleared flags
    # are what mark that state as no longer verified.
    evidence = ember_ctx.workflow_verification_evidence
    ember_ctx.verified_prefix_current_url = None
    evidence.live_page_state_verified = False
    evidence.verified_from_current_browser_state = False
    evidence.current_url_observed_after_workflow_run = False
    evidence.current_url_may_encode_runtime_state = False


def _reset_all_verified_trust(ember_ctx: Any) -> None:
    evidence = ember_ctx.workflow_verification_evidence
    ember_ctx.verified_prefix_labels = []
    ember_ctx.composition_verified_labels = []
    ember_ctx.untaken_branch_labels = {}
    ember_ctx.verified_block_outputs = {}
    ember_ctx.verified_prefix_block_end_urls = {}
    ember_ctx.verified_prefix_block_end_session_id = None
    ember_ctx.verified_prefix_terminal_label = None
    ember_ctx.last_full_workflow_test_ok = False
    evidence.block_verified = []
    evidence.full_workflow_verified = False
    _clear_runtime_anchor_evidence(ember_ctx)


def _key_needles(keys: set[str]) -> set[str]:
    # json.dumps escapes non-ASCII, so a key like "contraseña" appears in the
    # serialized config only in its \uXXXX form.
    return keys | {json.dumps(key)[1:-1] for key in keys}


def _keys_named_by_blocks(keys: set[str], labels: set[str], definition: object | None) -> bool:
    if not keys or not labels:
        return False
    needles = _key_needles(keys)
    for serialized in _serialized_frontier_block_configs(list(labels), definition):
        if any(needle in serialized for needle in needles):
            return True
    return False


def _keys_named_by_definition(keys: set[str], definition: object | None) -> bool:
    """Whether anything outside the blocks names a key: a definition-level template
    such as ``workflow_system_prompt``, or another parameter's key-valued field
    (``url_parameter_key``, ``totp_secret_key``, ...).

    Unscoped by label — a workflow-level template is inherited by every block,
    trusted ones included. ``blocks`` are excluded (covered per-label above) and so
    is each changed key's own declaration, which is not a reference to itself.
    """
    if not keys or definition is None:
        return False
    dump = getattr(definition, "model_dump", None)
    if not callable(dump):
        return False
    cfg = dump(mode="json", exclude={"blocks"})
    parameters = cfg.get("parameters")
    if isinstance(parameters, list):
        cfg["parameters"] = [
            param for param in parameters if not (isinstance(param, dict) and param.get("key") in keys)
        ]
    serialized = json.dumps(cfg, default=str, separators=(",", ":"))
    return any(needle in serialized for needle in _key_needles(keys))


def _labels_through_trusted(definition: object | None, trusted_labels: set[str]) -> set[str]:
    """Trusted labels plus every label preceding them in the definition's chain order."""
    labels = _workflow_definition_block_labels(definition)
    last_trusted = max((index for index, label in enumerate(labels) if label in trusted_labels), default=-1)
    return set(labels[: last_trusted + 1]) | trusted_labels


def _workflow_parameters_changed(
    prior_definition: object | None,
    new_definition: object | None,
    trusted_labels: set[str],
) -> bool:
    new_by_key = {getattr(p, "key", None): p for p in (getattr(new_definition, "parameters", None) or [])}
    prior_by_key = {getattr(p, "key", None): p for p in (getattr(prior_definition, "parameters", None) or [])}
    # A block may reference a key by template without a config edit, so an added or
    # removed key can alter behavior the block-diff alone won't catch — but only when
    # a trusted block, or one upstream of it, names that key. Every block
    # auto-declares a ``<label>_output`` key, so a narrower test would invalidate the
    # whole verified prefix whenever a block is appended or deleted.
    changed_keys = set(prior_by_key) ^ set(new_by_key)
    if any(not isinstance(key, str) for key in changed_keys):
        return True
    removed = {key for key in changed_keys & set(prior_by_key) if isinstance(key, str)}
    added = {key for key in changed_keys & set(new_by_key) if isinstance(key, str)}
    try:
        if _keys_named_by_blocks(removed, _labels_through_trusted(prior_definition, trusted_labels), prior_definition):
            return True
        if _keys_named_by_blocks(added, _labels_through_trusted(new_definition, trusted_labels), new_definition):
            return True
        if _keys_named_by_definition(removed, prior_definition) or _keys_named_by_definition(added, new_definition):
            return True
    except Exception:
        LOG.debug("Parameter reference check failed on edit", exc_info=True)
        return True
    for key, prior_param in prior_by_key.items():
        if key not in new_by_key:
            continue
        try:
            if _stable_parameter_fingerprint(prior_param) != _stable_parameter_fingerprint(new_by_key[key]):
                return True
        except Exception:
            LOG.debug("Parameter fingerprint comparison failed on edit", exc_info=True)
            return True
    return False


def _invalidate_verified_state_on_edit(
    ember_ctx: Any,
    prior_definition: object | None,
    new_definition: object | None,
) -> None:
    if frontier_dump_root() is None:
        _apply_verified_state_invalidation(ember_ctx, prior_definition, new_definition)
        return
    before = trust_snapshot(ember_ctx)
    _apply_verified_state_invalidation(ember_ctx, prior_definition, new_definition)
    write_packet(
        "invalidation",
        {
            "prior_definition": definition_payload(prior_definition),
            "new_definition": definition_payload(new_definition),
            "trust_before": before,
            "trust_after": trust_snapshot(ember_ctx),
        },
    )


def _apply_verified_state_invalidation(
    ember_ctx: Any,
    prior_definition: object | None,
    new_definition: object | None,
) -> None:
    evidence = ember_ctx.workflow_verification_evidence
    if new_definition is None:
        # An unknown new definition can't be reconciled against; fail closed.
        if ember_ctx.verified_prefix_labels or evidence.block_verified:
            _reset_all_verified_trust(ember_ctx)
        return
    prior_labels = _workflow_definition_block_labels(prior_definition)
    trusted = (
        set(ember_ctx.verified_prefix_labels or [])
        | set(evidence.block_verified or [])
        | set(ember_ctx.untaken_branch_labels)
    )

    invalidated: set[str] = set()
    if trusted:
        # No reconcilable prior, or a parameter change that could alter any
        # block's behavior — fail closed rather than reuse unproven trust.
        if prior_definition is None or _workflow_parameters_changed(prior_definition, new_definition, trusted):
            _reset_all_verified_trust(ember_ctx)
            return
        # Diff the full prior chain, not just trusted labels, so a change to an
        # unverified upstream block still propagates to downstream trusted ones.
        full_order = list(prior_labels)
        for label in list(ember_ctx.verified_prefix_labels or []) + list(evidence.block_verified or []):
            if label not in full_order:
                full_order.append(label)
        try:
            invalidated = _find_invalidated_labels(prior_definition, new_definition, full_order) & trusted
        except Exception:
            LOG.debug("Verified-state invalidation diff failed on edit", exc_info=True)
            _reset_all_verified_trust(ember_ctx)
            return

    if invalidated:
        ember_ctx.verified_prefix_labels = [
            label for label in ember_ctx.verified_prefix_labels if label not in invalidated
        ]
        ember_ctx.untaken_branch_labels = {
            label: conditional_label
            for label, conditional_label in ember_ctx.untaken_branch_labels.items()
            if label not in invalidated and conditional_label not in invalidated
        }
        # Composition credit is an ordered prefix, so an invalidated block ends it there: the
        # labels after it were only composed by way of the block that just changed.
        credited = list(ember_ctx.composition_verified_labels or [])
        end = next((index for index, label in enumerate(credited) if label in invalidated), len(credited))
        ember_ctx.composition_verified_labels = credited[:end]
        for label in invalidated:
            ember_ctx.verified_block_outputs.pop(label, None)
            ember_ctx.verified_prefix_block_end_urls.pop(label, None)
        evidence.block_verified = [label for label in evidence.block_verified if label not in invalidated]
        # The recorded prefix-end URL came from a run that included a now-invalid
        # block, so it is no longer a safe runtime anchor for a re-run.
        _clear_runtime_anchor_evidence(ember_ctx)

    # The kept prefix must still be a contiguous leading run of the new workflow;
    # a reorder or upstream insertion breaks that (set-membership trust is
    # order-blind), so fail closed when it no longer is.
    current_labels = _workflow_definition_block_labels(new_definition)
    settled = set(ember_ctx.untaken_branch_labels)
    remaining = list(ember_ctx.verified_prefix_labels or [])
    if remaining and remaining != [label for label in current_labels if label not in settled][: len(remaining)]:
        _reset_all_verified_trust(ember_ctx)
        return

    # The end-to-end claim survives only an identical block list whose every block
    # is still verified, so append/removal/reorder/config edits all drop it.
    verified = set(remaining) | set(evidence.block_verified or []) | settled
    if not (current_labels == prior_labels and all(label in verified for label in current_labels)):
        evidence.full_workflow_verified = False
        ember_ctx.last_full_workflow_test_ok = False


def _live_session_is_at_frontier_anchor(
    ctx: AgentContext,
    frontier_label: str,
    new_definition: object | None,
    runtime_page_url: str | None,
) -> bool:
    """True when the live session is still on the page the frontier's predecessor ended on.

    The predecessor's recorded end page is where the frontier block started when it last ran, so
    matching it is the only evidence that resuming there resumes against the same browser state.
    """
    if not runtime_page_url:
        return False
    workflow_labels = _workflow_definition_block_labels(new_definition)
    try:
        idx = workflow_labels.index(frontier_label)
    except ValueError:
        return False
    if idx == 0:
        return False
    verified = set(ctx.verified_prefix_labels or [])
    if not all(label in verified for label in workflow_labels[:idx]):
        return False
    predecessor = workflow_labels[idx - 1]
    # A matching URL alone is not proof the browser is sitting before the frontier: an app that
    # never changes its URL matches the predecessor's page from anywhere in the chain. Only the
    # block that ran last says where the browser actually stopped — either just before the
    # frontier, or on the frontier block itself, which a rerun repeats either way.
    if ctx.verified_prefix_terminal_label not in {predecessor, frontier_label}:
        return False
    anchor_url = ctx.verified_prefix_block_end_urls.get(predecessor)
    if not _same_runtime_page(anchor_url, runtime_page_url):
        return False
    # A hash-routed app puts the whole route in the fragment, which _same_runtime_page ignores;
    # two routes of the same SPA are different pages for the purpose of resuming a block.
    return urlparse(anchor_url or "").fragment == urlparse(runtime_page_url).fragment


def _block_and_descendants(block: object, *, depth: int = 0) -> list[object]:
    """A block plus the blocks nested inside it, which run as part of it."""
    if block is None or depth > _MAX_BLOCK_NESTING_DEPTH:
        return []
    found = [block]
    for attribute in ("loop_blocks", "blocks"):
        children = getattr(block, attribute, None)
        if isinstance(children, list):
            for child in children:
                found.extend(_block_and_descendants(child, depth=depth + 1))
    return found


def _frontier_replays_a_credential_fill(
    requested_labels: list[str], frontier_label: str, new_definition: object | None
) -> bool:
    """A frontier that refills credentials cannot borrow the browser the prefix authenticated."""
    by_label = _blocks_by_label(new_definition)
    try:
        idx = requested_labels.index(frontier_label)
    except ValueError:
        return True
    scanned = list(requested_labels[idx:])
    # A finally block runs alongside the frontier without being in requested_labels.
    finally_label = getattr(new_definition, "finally_block_label", None)
    if isinstance(finally_label, str) and finally_label and finally_label not in scanned:
        scanned.append(finally_label)
    for label in scanned:
        for block in _block_and_descendants(by_label.get(label)):
            # A native login block signs in through its type and parameters and carries no code,
            # so reading code alone would call the one block built to authenticate safe to replay.
            if _block_type_name(block) in _BLOCK_TYPES_SIGN_IN:
                return True
            code = getattr(block, "code", None)
            if isinstance(code, str) and code_contains_credential_fill(code):
                return True
    return False


def _name_resume_session_for_plan(
    ctx: AgentContext,
    labels_to_execute: list[str],
    frontier_label: str,
    new_definition: object | None,
    runtime_page_url: str | None,
) -> bool:
    """Name the browser holding the verified state as the one this plan must run in."""
    session_id = ctx.verified_prefix_block_end_session_id
    if not session_id:
        return False
    if not _live_session_is_at_frontier_anchor(ctx, frontier_label, new_definition, runtime_page_url):
        return False
    if _frontier_replays_a_credential_fill(labels_to_execute, frontier_label, new_definition):
        return False
    ctx.frontier_resume_session_id = session_id
    return True


async def _frontier_runtime_page_url(ctx: AgentContext, *, use_chat_browser_page: bool = False) -> str | None:
    """Live page of the browser holding the verified state, or None when it cannot be read.

    A head start runs in a browser the chat does not keep, so that browser — not the chat's — is
    the one whose page can speak for where a resumed frontier would start. A test that must run in the
    chat's browser cannot resume another one, so it gets no page and its labels are not shortened to a resume.
    """
    if not ctx.verified_prefix_block_end_urls:
        return None
    session_id = ctx.verified_prefix_block_end_session_id
    if not session_id:
        return None
    if use_chat_browser_page and ctx.running_browser_pin is None and session_id != ctx.browser_session_id:
        return None
    # A self-heal turn resolves its own browser whatever session is asked for, so the page read
    # back would not be the browser named here.
    if ctx.turn_origin is TurnOrigin.code_block_ai_fallback:
        return None
    # Only the URL is needed here, and page.title() is what stalls on a busy renderer.
    url, _ = await _fallback_page_info(ctx, session_id_override=session_id, read_title=False)
    return _valid_runtime_anchor_url(url)


def _nearest_upstream_state_establisher(
    requested_labels: list[str], target_label: str, new_definition: object | None
) -> str | None:
    by_label = _blocks_by_label(new_definition)
    try:
        idx = requested_labels.index(target_label)
    except ValueError:
        return None
    for candidate in reversed(requested_labels[:idx]):
        block = by_label.get(candidate)
        if block is None:
            continue
        if _block_type_name(block) in _BLOCK_TYPES_STATE_ESTABLISHER:
            return candidate
    return None


@runtime_checkable
class _HasCode(Protocol):
    code: str | None


def _code_block_opens_on_static_url(block: _HasCode) -> bool:
    code = block.code
    if not isinstance(code, str):
        return False
    try:
        body = ast.parse(textwrap.dedent(code)).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    first = next((statement for statement in body if not isinstance(statement, ast.Import | ast.ImportFrom)), None)
    if not (isinstance(first, ast.Expr) and isinstance(first.value, ast.Await)):
        return False
    call = first.value.value
    if not (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "goto"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "page"
    ):
        return False
    url_node = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "url"), None)
    if not (isinstance(url_node, ast.Constant) and isinstance(url_node.value, str)):
        return False
    # CodeBlock.code is Jinja-templated before it runs, so a templated literal is a parameter URL.
    if "{{" in url_node.value or "{%" in url_node.value:
        return False
    return _valid_runtime_anchor_url(url_node.value) is not None


def _block_can_start_browser_run(block: object) -> bool:
    block_type = _block_type_name(block)
    if block_type == BlockType.GOTO_URL.value:
        return True
    if block_type == BlockType.CODE.value:
        return isinstance(block, _HasCode) and _code_block_opens_on_static_url(block)
    return _valid_runtime_anchor_url(getattr(block, "url", None)) is not None


def _code_needs_an_open_page(code: str | None) -> bool | None:
    """Whether the code's first use of `page` is anything but opening one; None when it uses no page."""
    code = code or ""
    try:
        tree = ast.parse(textwrap.dedent(code))
        nodes = list(ast.walk(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # Code with a Jinja statement is no Python until the run renders it, so its first use of the page is unknown.
        return True if "{%" in code and re.search(r"\bpage\b", code) else None
    helpers = {node.name: node.body for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}
    setup = {
        id(node.value) for node in nodes if isinstance(node, ast.Attribute) and node.attr in _PAGE_SETUP_BEFORE_OPENING
    }

    def page_uses(statements: Iterable[ast.stmt]) -> Iterator[ast.Name]:
        """In the order they run: a helper's body runs where the helper is first named."""
        names = [node for statement in statements for node in ast.walk(statement) if isinstance(node, ast.Name)]
        for name in sorted(names, key=lambda node: (node.lineno, node.col_offset)):
            if name.id == "page" and id(name) not in setup:
                yield name
            elif name.id in helpers:
                yield from page_uses(helpers.pop(name.id))

    main_code = [node for node in tree.body if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    first = next(page_uses(main_code), None)
    if first is None:
        return None
    return not any(isinstance(node, ast.Attribute) and node.attr == "goto" and node.value is first for node in nodes)


def first_steps_on_the_page(
    labels: list[str], definition: WorkflowDefinition, *, loops_can_be_empty: bool = False
) -> dict[str, bool]:
    """The step that uses the browser's page first, with whether it expects one to be open already. Several steps when
    a conditional comes before it, because the run can skip any step after that, or when a loop may run zero times."""
    by_label = {block.label: block for block in get_all_blocks(definition.blocks)}
    steps: dict[str, bool] = {}
    after_conditional = False
    for block in runnable_blocks(get_all_blocks([by_label[label] for label in labels if label in by_label])):
        needs_open_page: bool | None = None
        if block.block_type == BlockType.CONDITIONAL:
            after_conditional = True
        elif block.block_type == BlockType.GOTO_URL:
            needs_open_page = False
        elif block.block_type == BlockType.CODE:
            needs_open_page = _code_needs_an_open_page(block.code if isinstance(block, _HasCode) else None)
        elif block.block_type in _BLOCK_TYPES_ON_THE_PAGE:
            needs_open_page = not getattr(block, "url", None)
        if needs_open_page is not None:
            steps[block.label] = needs_open_page
            if not after_conditional and (block.label in labels or not loops_can_be_empty):
                break
    return steps


def _code_nodes(code: str) -> list[ast.AST] | None:
    try:
        return list(ast.walk(ast.parse(textwrap.dedent(code))))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _code_can_open_a_page(code: str) -> bool:
    nodes = _code_nodes(code)
    if nodes is None or re.search(r"\b(goto|set_content|evaluate\w*|location|open_page|globals|locals|vars)\b", code):
        return True
    harmless = {
        id(node.value)
        for node in nodes
        if isinstance(node, ast.Attribute) and node.attr in _PAGE_USES_THAT_OPEN_NOTHING
    }
    return any(isinstance(node, ast.Name) and node.id == "page" and id(node) not in harmless for node in nodes)


def _as_it_runs(block: Block) -> Block:
    return next(iter(runnable_blocks([block])), block)


def can_open_a_page(block: Block) -> bool:
    """Whether the step could open a page in an empty browser. Unlike ``first_steps_on_the_page`` it says yes in doubt."""
    block = _as_it_runs(block)
    if isinstance(block, CodeBlock):
        return _code_can_open_a_page(block.code)
    if isinstance(block, WorkflowTriggerBlock):
        return block.use_parent_browser_session
    return block.block_type in _BLOCK_TYPES_THAT_OPEN_A_PAGE or (
        block.block_type in _BLOCK_TYPES_ON_THE_PAGE and bool(getattr(block, "url", None))
    )


def _loop_list_is_data(listed: str, workflow: Workflow) -> bool:
    """Whether the run reads the list as one template expression. Any other text, and another loop's output, it takes to
    the page."""
    expression = f"{listed.strip(' {}')} | tojson"
    template = f"{{{{ {expression} }}}}"
    try:
        # Unoptimized, so that this check for unknown filters folds no constants.
        jinja_sandbox_env.overlay(optimized=False).compile_expression(expression)
        # The filter binds tighter than an operator, so `a or b` comes out as Python text that the run can't read.
        match jinja_sandbox_env.parse(template).body:
            case [jinja_nodes.Output(nodes=[jinja_nodes.Filter(name="tojson")])]:
                return "{{" in listed and not _names_a_loop(template, workflow)
        return False
    except (TemplateError, SyntaxError, ValueError, RecursionError, MemoryError):
        return False


def run_state_used(block: Block, workflow: Workflow) -> Literal["browser", "files"] | None:
    """What the step uses of what earlier steps leave behind. In doubt that is the browser, a desktop's included."""
    block = _as_it_runs(block)
    if isinstance(block, CodeBlock):
        nodes = _code_nodes(block.code)
        if nodes is None:
            return "browser"
        names = {node.id for node in nodes if isinstance(node, ast.Name)} & _CODE_NAMES_ON_RUN_STATE
        if names - _CODE_NAMES_ON_FILES_ONLY:
            return "browser"
        return "files" if names else None
    if isinstance(block, ForLoopBlock):
        listed = block.loop_variable_reference
        return "browser" if listed and not _loop_list_is_data(listed, workflow) else None
    if isinstance(block, WhileLoopBlock | ConditionalBlock):
        criteria = (
            [block.condition]
            if isinstance(block, WhileLoopBlock)
            else [branch.criteria for branch in block.branch_conditions if branch.criteria is not None]
        )
        # A condition in plain words is read from the page.
        return "browser" if any(item.criteria_type == "prompt" for item in criteria) else None
    if isinstance(block, HttpRequestBlock):
        return "files" if block.files or block.save_response_as_file else None
    if block.block_type in _BLOCK_TYPES_ON_FILES_ONLY:
        return "files"
    return None if block.block_type in _BLOCK_TYPES_WITHOUT_BROWSER_OR_FILES else "browser"


def _serialized_frontier_block_configs(frontier_labels: list[str], new_definition: object | None) -> list[str]:
    by_label = (
        {block.label: block for block in get_all_blocks(new_definition.blocks)}
        if isinstance(new_definition, WorkflowDefinition)
        else _blocks_by_label(new_definition)
    )
    serialized_configs: list[str] = []
    for label in frontier_labels:
        block = by_label.get(label)
        if block is None:
            continue
        try:
            serialized_configs.append(json.dumps(_canonical_block_config(block), default=str, separators=(",", ":")))
        except (TypeError, ValueError):
            serialized_configs.append(repr(block))
    return serialized_configs


def _workflow_parameter_keys(definition: object | None) -> set[str]:
    parameters = getattr(definition, "parameters", None) if definition else None
    keys: set[str] = set()
    if not parameters:
        return keys
    for parameter in parameters:
        key = getattr(parameter, "key", None)
        if isinstance(key, str):
            keys.add(key)
    return keys


def _classify_frontier_jinja_refs(
    frontier_labels: list[str],
    new_definition: object | None,
    serialized_configs: list[str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Single pass over frontier blocks; returns ``(suffix_form_refs, block_form_refs, unknown_roots)``.

    A reference anywhere in an expression counts, not just the one that opens it: seeding only the
    first of ``{{ a.output.x ~ b.output.x }}`` would leave ``b`` undefined in the scoped run."""
    if serialized_configs is None:
        serialized_configs = _serialized_frontier_block_configs(frontier_labels, new_definition)
    known_labels = set(_blocks_by_label(new_definition)) | set(_top_level_labels(new_definition))
    parameter_keys = _workflow_parameter_keys(new_definition)
    output_producers = _declared_output_producers(new_definition)
    known_roots = known_labels | parameter_keys | _TEMPLATE_BUILTIN_ROOTS

    suffix_form_refs: set[str] = set()
    block_form_refs: set[str] = set()
    unknown_roots: set[str] = set()

    for serialized in serialized_configs:
        for root in jinja_roots(serialized):
            parameter_key = root_parameter_key(root, set(output_producers))
            if parameter_key is not None:
                suffix_form_refs.add(output_producers[parameter_key])
                continue
            produced_by = root[: -len("_output")] if root.endswith("_output") else None
            if produced_by in known_labels:
                suffix_form_refs.add(str(produced_by))
                continue
            if root in known_labels:
                block_form_refs.add(root)
            if root in known_roots or root_parameter_key(root, parameter_keys) is not None:
                continue
            unknown_roots.add(root)

    return suffix_form_refs, block_form_refs, unknown_roots


def _top_level_labels(definition: object | None) -> dict[str, str]:
    """Every block label, nested ones included, with the label of the top-level block it runs inside."""
    if not isinstance(definition, WorkflowDefinition):
        return {}
    return {member.label: block.label for block in definition.blocks for member in get_all_blocks([block])}


def _declared_output_producers(definition: object | None) -> dict[str, str]:
    if not isinstance(definition, WorkflowDefinition):
        return {}
    producers = {block.output_parameter.key: block.label for block in get_all_blocks(definition.blocks)}
    for parameter in definition.parameters:
        source = parameter
        while isinstance(source, ContextParameter):
            source = source.source
        if isinstance(source, OutputParameter) and source.key in producers:
            producers[parameter.key] = producers[source.key]
    return producers


def _output_references(
    frontier_labels: list[str],
    new_definition: object | None,
    serialized_configs: list[str] | None = None,
) -> dict[str, list[OutputReferenceKind]]:
    """The blocks whose outputs the frontier reads, each with the ways it is read."""
    suffix_refs, block_form_refs, _ = _classify_frontier_jinja_refs(frontier_labels, new_definition, serialized_configs)
    references: dict[str, list[OutputReferenceKind]] = {label: ["template"] for label in suffix_refs | block_form_refs}
    if isinstance(new_definition, WorkflowDefinition):
        producers = _declared_output_producers(new_definition)
        blocks = {block.label: block for block in get_all_blocks(new_definition.blocks)}
        for label in frontier_labels:
            block = blocks.get(label)
            if block is None:
                continue
            declared: list[tuple[OutputReferenceKind, Parameter]] = []
            for member in get_all_blocks([block]):
                declared.extend(("parameter_keys", item) for item in getattr(member, "parameters", None) or [])
                if isinstance(member, ForLoopBlock) and member.loop_over is not None:
                    declared.append(("loop_over", member.loop_over))
            for kind, parameter in declared:
                while isinstance(parameter, ContextParameter):
                    parameter = parameter.source
                if isinstance(parameter, OutputParameter) and parameter.key in producers:
                    kinds = references.setdefault(producers[parameter.key], [])
                    if kind not in kinds:
                        kinds.append(kind)
    return references


def _referenced_output_labels(
    frontier_labels: list[str],
    new_definition: object | None,
    serialized_configs: list[str] | None = None,
) -> set[str]:
    return set(_output_references(frontier_labels, new_definition, serialized_configs))


def _unknown_jinja_roots(
    frontier_labels: list[str],
    new_definition: object | None,
    serialized_configs: list[str] | None = None,
) -> set[str]:
    _, _, unknown_roots = _classify_frontier_jinja_refs(frontier_labels, new_definition, serialized_configs)
    return unknown_roots


async def _get_prior_workflow_definition(ctx: AgentContext) -> WorkflowDefinition | None:
    """Hybrid: prefer ctx.last_workflow, fall back to DB fetch on cold start."""
    if ctx.last_workflow is not None:
        return ctx.last_workflow.workflow_definition
    last_yaml = ctx.last_workflow_yaml
    if last_yaml:
        try:
            workflow = await _process_workflow_yaml(
                workflow_id=ctx.workflow_id,
                workflow_permanent_id=ctx.workflow_permanent_id,
                organization_id=ctx.organization_id,
                workflow_yaml=last_yaml,
                private_workflow_settings=ctx.private_workflow_settings if isinstance(ctx, EmberContext) else None,
            )
            return workflow.workflow_definition
        except Exception:
            # Prior-parse is best-effort; a settings-inherit lookup failure must not break diffs.
            pass
    try:
        fetched = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
        )
        if fetched is not None:
            return fetched.workflow_definition
    except Exception:
        LOG.debug("Failed to fetch prior workflow definition for frontier diff", exc_info=True)
    return None


async def _get_prior_workflow(ctx: AgentContext) -> Workflow | None:
    """Return the prior Workflow; in-memory > re-parsed yaml > DB."""
    last_workflow = ctx.last_workflow
    if last_workflow is not None:
        return last_workflow
    last_yaml = ctx.last_workflow_yaml
    if last_yaml:
        try:
            return await _process_workflow_yaml(
                workflow_id=ctx.workflow_id,
                workflow_permanent_id=ctx.workflow_permanent_id,
                organization_id=ctx.organization_id,
                workflow_yaml=last_yaml,
                private_workflow_settings=ctx.private_workflow_settings if isinstance(ctx, EmberContext) else None,
            )
        except Exception:
            # Prior-parse is best-effort; a settings-inherit lookup failure must not break diffs.
            pass
    try:
        return await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
        )
    except Exception:
        LOG.warning(
            "Failed to fetch prior workflow for staging comparison; staging may skip a needed canonical write",
            exc_info=True,
        )
    return None


# Must stay in lockstep with the writers calling update_workflow_definition;
# missing fields silently drop accepted settings on auto-accept.
_CANONICAL_WORKFLOW_SETTING_FIELDS: tuple[str, ...] = (
    "title",
    "description",
    "proxy_location",
    "webhook_callback_url",
    "totp_verification_url",
    "totp_identifier",
    "persist_browser_session",
    "reuse_browser_session",
    "mask_secrets",
    "pin_saved_session_ip",
    "browser_profile_id",
    "browser_profile_key",
    "model",
    "max_screenshot_scrolls",
    "extra_http_headers",
    "cdp_connect_headers",
    "run_with",
    "ai_fallback",
    "cache_key",
    "adaptive_caching",
    "enable_self_healing",
    "code_version",
    "run_sequentially",
    "sequential_key",
)

# convert_workflow_definition regenerates ids/timestamps per call; ignore
# them when comparing parameters to react only to user intent.
_PARAMETER_FINGERPRINT_VOLATILE_KEYS = frozenset(
    {
        "workflow_parameter_id",
        "output_parameter_id",
        "aws_secret_parameter_id",
        "azure_secret_parameter_id",
        "azure_vault_credential_parameter_id",
        "bitwarden_credit_card_data_parameter_id",
        "bitwarden_login_credential_parameter_id",
        "bitwarden_sensitive_information_parameter_id",
        "credential_parameter_id",
        "onepassword_credential_parameter_id",
        "created_at",
        "modified_at",
    }
)


def _stable_parameter_fingerprint(parameter: Parameter) -> dict[str, Any]:
    dump = parameter.model_dump(mode="json")
    return {k: v for k, v in dump.items() if k not in _PARAMETER_FINGERPRINT_VOLATILE_KEYS}


def _workflow_requires_canonical_persist(prior: Workflow | None, new: Workflow) -> bool:
    if prior is None:
        return False
    for field_name in _CANONICAL_WORKFLOW_SETTING_FIELDS:
        if getattr(prior, field_name, None) != getattr(new, field_name, None):
            return True
    prior_params = prior.workflow_definition.parameters
    new_params = new.workflow_definition.parameters
    if len(prior_params) != len(new_params):
        return True
    prior_fingerprints = [_stable_parameter_fingerprint(p) for p in prior_params]
    new_fingerprints = [_stable_parameter_fingerprint(p) for p in new_params]
    return prior_fingerprints != new_fingerprints


def _plan_start_provenance(
    labels_to_execute: list[str],
    frontier_start_label: str | None,
    new_definition: object | None,
) -> FrontierStartProvenance:
    """Composition provenance of a plan, from what its start can prove about the page it opens on."""
    if not labels_to_execute or frontier_start_label != labels_to_execute[0]:
        return "unanchored"
    workflow_labels = _workflow_definition_block_labels(new_definition)
    start = labels_to_execute[0]
    start_block = _blocks_by_label(new_definition).get(start)
    start_establishes_state = start_block is not None and _block_can_start_browser_run(start_block)
    if workflow_labels and start == workflow_labels[0]:
        # Position alone proves nothing: a first block that establishes no state runs against
        # whatever page authoring left open, which is the discontinuity this value exists to catch.
        # A run given its own browser stamps "initial" directly and never reaches here.
        return "initial" if start_establishes_state else "unanchored"
    if start not in workflow_labels or labels_to_execute[-1] not in workflow_labels:
        return "unanchored"
    # A plan whose start is also its end replays nothing: the block runs against whatever page the
    # browser already holds, which is the state this provenance exists to distinguish.
    if workflow_labels.index(start) >= workflow_labels.index(labels_to_execute[-1]):
        return "unanchored"
    return "replayed" if start_establishes_state else "unanchored"


def _storage_order_is_traversal_order(new_definition: object | None, before_label: str | None = None) -> bool:
    """Whether a block's position in the stored list is its position in the run.

    Default edges follow adjacent storage position, so the two agree for an ordinary linear
    workflow. A branch or an explicit jump makes them disagree, and the planner's positional
    questions — which block is the head, which precede a frontier — then have no honest answer.
    With ``before_label`` only that block's prefix has to be ordered, so a workflow that branches
    after a linear sign-in still knows what preceded it. An edge from later in the workflow back
    into the prefix is read too: it means a stored predecessor can run after the frontier instead.
    A nested block has the prefix of the top-level block it runs inside.
    """
    blocks = list(getattr(new_definition, "blocks", None) or [])
    limit = len(blocks)
    if before_label is not None:
        labels = [getattr(block, "label", None) for block in blocks]
        before_label = _top_level_labels(new_definition).get(before_label, before_label)
        if before_label not in labels:
            return False
        limit = labels.index(before_label)
    for index in range(limit):
        block = blocks[index]
        if getattr(block, "ordered_branches", None):
            return False
        next_label = getattr(block, "next_block_label", None)
        successor = blocks[index + 1] if index + 1 < len(blocks) else None
        if next_label and next_label != getattr(successor, "label", None):
            return False
    prefix_labels = {getattr(block, "label", None) for block in blocks[:limit]}
    for block in blocks[limit:]:
        targets = {getattr(block, "next_block_label", None)}
        targets.update(
            getattr(branch, "next_block_label", None) for branch in getattr(block, "ordered_branches", None) or []
        )
        if targets & prefix_labels:
            return False
    return True


def _anchored_plan(
    ctx: AgentContext,
    plan: UnanchoredPlan,
    new_definition: object | None,
    runtime_page_url: str | None,
    requested_labels: list[str] | None = None,
    *,
    include_recorded_failed_prefix: bool = True,
) -> FrontierPlan:
    """Bind a mid-workflow start to the browser holding its verified prefix, or give it a browser of
    its own; the chat's browser is a build-test target only for an unanchored start.

    The plan never gains a label the caller did not request: an earlier block can submit, send or
    pay, and replaying one to rebuild state would repeat that effect. A shortened request stays short here;
    the dispatch runs the whole one when it can start, which a plan can't tell.
    """
    labels_to_execute, block_outputs_to_seed, frontier_start_label = plan
    ctx.frontier_needs_whole_request = False
    # Traversal order, not storage order: the finally block runs outside it and is never the head.
    workflow_labels = _executable_workflow_block_labels(new_definition)
    shortened = bool(requested_labels) and labels_to_execute != requested_labels
    if (
        labels_to_execute
        and frontier_start_label == labels_to_execute[0]
        and frontier_start_label in workflow_labels[1:]
    ):
        # A definition whose stored order is not its run order cannot say which blocks precede
        # this one, so nothing here may claim a prefix ran or that a browser holds its state.
        positional = _storage_order_is_traversal_order(new_definition, frontier_start_label)
        follows_verified_prefix = positional and _has_verified_prefix_before_frontier(
            ctx,
            new_definition,
            frontier_start_label,
            include_recorded_failed_prefix=include_recorded_failed_prefix,
        )
        if follows_verified_prefix and _name_resume_session_for_plan(
            ctx, labels_to_execute, frontier_start_label, new_definition, runtime_page_url
        ):
            return labels_to_execute, block_outputs_to_seed, frontier_start_label, "resumed"
        cannot_borrow_a_browser = not positional or _frontier_replays_a_credential_fill(
            labels_to_execute, frontier_start_label, new_definition
        )
        if follows_verified_prefix or cannot_borrow_a_browser:
            # No browser can be named for this start, and it depends on browser state that earlier steps set up.
            ctx.frontier_needs_whole_request = shortened
            ctx.frontier_requires_own_browser = True
            if not shortened:
                # An output that no step reads only stood for browser state, which this browser does not have.
                executed = (
                    executed_suffix_labels(labels_to_execute, new_definition)
                    if isinstance(new_definition, WorkflowDefinition)
                    else labels_to_execute
                )
                needed = _referenced_output_labels(executed, new_definition) - set(executed)
                block_outputs_to_seed = {
                    label: value for label, value in block_outputs_to_seed.items() if label in needed
                }
                ctx.frontier_selected_output_sources = {
                    label: source
                    for label, source in ctx.frontier_selected_output_sources.items()
                    if label in block_outputs_to_seed
                }
                ctx.frontier_origin_reused_labels = [
                    label for label in ctx.frontier_origin_reused_labels if label in block_outputs_to_seed
                ]
            LOG.info(
                "ember_frontier_start_requires_own_browser",
                frontier_start_label=frontier_start_label,
                labels_to_execute=labels_to_execute,
                needs_whole_request=ctx.frontier_needs_whole_request,
            )
    return (
        labels_to_execute,
        block_outputs_to_seed,
        frontier_start_label,
        _plan_start_provenance(labels_to_execute, frontier_start_label, new_definition),
    )


def _plan_frontier(
    ctx: AgentContext,
    requested_labels: list[str],
    old_definition: WorkflowDefinition | None,
    new_definition: WorkflowDefinition | None,
    runtime_page_url: str | None = None,
) -> FrontierPlan:
    if frontier_dump_root() is None:
        return _plan_frontier_uncaptured(ctx, requested_labels, old_definition, new_definition, runtime_page_url)
    before = trust_snapshot(ctx)
    plan = _plan_frontier_uncaptured(ctx, requested_labels, old_definition, new_definition, runtime_page_url)
    labels_to_execute, seed, frontier_start_label, start_provenance = plan
    refusal = ctx.frontier_origin_output_refusal
    named_refusal = ctx.frontier_named_output_refusal
    write_packet(
        "frontier",
        {
            "requested_labels": list(requested_labels),
            "old_definition": definition_payload(old_definition),
            "new_definition": definition_payload(new_definition),
            "runtime_page_url": runtime_page_url,
            "trust_before": before,
            "plan": {
                "labels_to_execute": list(labels_to_execute),
                "frontier_start_label": frontier_start_label,
                "frontier_start_provenance": start_provenance,
                "needs_whole_request": ctx.frontier_needs_whole_request,
                "seed_labels": sorted(seed),
                "origin_reused_labels": list(ctx.frontier_origin_reused_labels),
                "reused_block_outputs": [
                    source.as_payload() for source in ctx.frontier_selected_output_sources.values()
                ],
                "origin_output_refusal": refusal.as_payload() if refusal is not None else None,
                "named_output_refusal": named_refusal.as_payload() if named_refusal is not None else None,
            },
        },
    )
    return plan


def _plan_frontier_uncaptured(
    ctx: AgentContext,
    requested_labels: list[str],
    old_definition: WorkflowDefinition | None,
    new_definition: WorkflowDefinition | None,
    runtime_page_url: str | None = None,
) -> FrontierPlan:
    plan = _plan_frontier_from_sources(ctx, requested_labels, old_definition, new_definition, runtime_page_url)
    if current_named_output_source() is None or any(
        source.source == "named" for source in ctx.frontier_selected_output_sources.values()
    ):
        return plan
    # A named run that supplies no producer leaves the call planned exactly as one that names no run. It stays on
    # offer, because dispatch can still run steps this plan left out.
    named_refusal = ctx.frontier_named_output_refusal
    named_reasons = ctx.frontier_output_refusals
    with without_named_output_source():
        plan = _plan_frontier_from_sources(ctx, requested_labels, old_definition, new_definition, runtime_page_url)
    ctx.frontier_named_output_refusal = named_refusal
    # Why the run the caller named could not supply an output says more than why no other run could.
    ctx.frontier_output_refusals = {**ctx.frontier_output_refusals, **named_reasons}
    return plan


def _plan_frontier_from_sources(
    ctx: AgentContext,
    requested_labels: list[str],
    old_definition: WorkflowDefinition | None,
    new_definition: WorkflowDefinition | None,
    runtime_page_url: str | None,
) -> FrontierPlan:
    ctx.frontier_origin_reused_labels = []
    ctx.frontier_origin_output_refusal = None
    ctx.frontier_named_output_refusal = None
    ctx.frontier_output_refusals = {}
    ctx.frontier_selected_output_sources = {}
    carrier = ctx.repair_origin_outputs
    if (
        ((isinstance(carrier, RunOutputCarrier) and carrier.sources) or current_named_output_source() is not None)
        and new_definition is not None
        and requested_labels
    ):
        old_shapes = (
            _cross_version_block_shapes(old_definition, ctx.workflow_id) if old_definition is not None else None
        )
        new_shapes = _cross_version_block_shapes(new_definition, ctx.workflow_id)
        invalidated = {
            label
            for label in requested_labels
            if old_definition is not None
            and (old_shapes is None or new_shapes is None or old_shapes.get(label) != new_shapes.get(label))
        }
        earliest = _earliest_invalidated(requested_labels, invalidated)
        if earliest is None or old_definition is None or earliest in _blocks_by_label(old_definition):
            failed = _recorded_failed_frontier_label(ctx, requested_labels, new_definition)
            if earliest is None:
                earliest = (
                    failed
                    or (
                        _first_unverified_requested_label(requested_labels, set(ctx.verified_prefix_labels or []))
                        if old_definition is not None
                        else requested_labels[0]
                    )
                    or requested_labels[0]
                )
            if (
                failed is not None
                and failed in requested_labels
                and (
                    requested_labels.index(failed) < requested_labels.index(earliest)
                    or failed != _recorded_failed_attempted_label(ctx)
                )
            ):
                earliest = failed
            labels = requested_labels[requested_labels.index(earliest) :]
            ctx.frontier_resume_session_id = None
            ctx.frontier_requires_own_browser = False
            labels, seed, start = resolve_suffix_outputs(ctx, labels, new_definition, requested_labels)
            if ctx.frontier_origin_output_refusal is not None and labels == requested_labels:
                if not _storage_order_is_traversal_order(new_definition, earliest):
                    ctx.frontier_requires_own_browser = True
                if not ctx.frontier_selected_output_sources:
                    return _anchored_plan(
                        ctx, (labels, seed, start), new_definition, runtime_page_url, requested_labels
                    )
            if not ctx.frontier_selected_output_sources:
                base = _plan_frontier_base(ctx, requested_labels, old_definition, new_definition, runtime_page_url)
                return _fill_seed_from_origin(ctx, base, new_definition, requested_labels)
            return _anchored_plan(
                ctx,
                (labels, seed, start),
                new_definition,
                runtime_page_url,
                requested_labels,
                # A failed run's completed outputs are parameter facts, not browser-position
                # evidence. Actual verified prefix evidence still requires its matching browser.
                include_recorded_failed_prefix=False,
            )
    plan = _plan_frontier_base(ctx, requested_labels, old_definition, new_definition, runtime_page_url)
    return _fill_seed_from_origin(ctx, plan, new_definition, requested_labels)


def _without_per_version_parameter_ids(value: JsonValue) -> JsonValue:
    # Each persisted version mints its own parameter rows, so an unchanged block's nested parameters
    # differ between versions in their ids, owning workflow_id and timestamps.
    if isinstance(value, dict):
        volatile = _PARAMETER_FINGERPRINT_VOLATILE_KEYS | {"workflow_id"} if "parameter_type" in value else frozenset()
        return {key: _without_per_version_parameter_ids(item) for key, item in value.items() if key not in volatile}
    if isinstance(value, list):
        return [_without_per_version_parameter_ids(item) for item in value]
    return value


# Routing and display fields: storage order already proves the producer runs first, and neither
# changes what the producer outputs.
_PRODUCER_SHAPE_IGNORED_KEYS = frozenset({"next_block_label", "title"})


def _producer_shape(config: dict[str, JsonValue]) -> JsonValue:
    # The export schema shapes the output only while export is on.
    ignored = (
        _PRODUCER_SHAPE_IGNORED_KEYS
        if config.get("export_enabled")
        else _PRODUCER_SHAPE_IGNORED_KEYS | {"export_data_schema"}
    )
    return _without_per_version_parameter_ids({key: value for key, value in config.items() if key not in ignored})


# Ember's save path mints a new id for every branch, so a conditional always counts as changed between two conversions.
# Remembered shapes repeat their ids and would make it look unchanged.
def _with_new_branch_ids(shape: JsonValue) -> JsonValue:
    if not isinstance(shape, dict):
        return shape
    renewed = dict(shape)
    branches = shape.get("branch_conditions")
    if shape.get("block_type") == "conditional" and isinstance(branches, list):
        renewed["branch_conditions"] = [
            {**branch, "id": str(uuid4())} if isinstance(branch, dict) else branch for branch in branches
        ]
    loop_blocks = shape.get("loop_blocks")
    if isinstance(loop_blocks, list):
        renewed["loop_blocks"] = [_with_new_branch_ids(block) for block in loop_blocks]
    return renewed


def _cross_version_block_shapes(definition: WorkflowDefinition, workflow_id: str) -> dict[str, JsonValue] | None:
    try:
        return {
            label: _with_new_branch_ids(shape)
            for label, shape in pickle.loads(_pickled_block_shapes(definition, workflow_id)).items()
        }
    except Exception as exc:
        LOG.info("ember_frontier_origin_producer_shape_unavailable", error_type=type(exc).__name__)
        return None


# Block shapes of recent definitions, because normalizing a definition writes and parses it as YAML. Keyed by content,
# so one edited in place is normalized again, and through repr because model_dump_json rejects a lone surrogate.
@cached(
    LRUCache(maxsize=32 * 1024 * 1024, getsizeof=len),
    key=lambda definition, workflow_id: (
        workflow_id,
        sha256(repr(definition.model_dump(mode="json")).encode()).digest(),
    ),
    lock=Lock(),
)
def _pickled_block_shapes(definition: WorkflowDefinition, workflow_id: str) -> bytes:
    return pickle.dumps(_normalized_block_shapes(definition, workflow_id))


def _normalized_block_shapes(definition: WorkflowDefinition, workflow_id: str) -> dict[str, JsonValue]:
    # Both versions go through Copilot's own save path first, so a version authored elsewhere (the API,
    # say) is compared by what Copilot would persist rather than by how its author serialized it.
    normalized = ember_round_trip_definition(definition, workflow_id=workflow_id)
    return {
        label: _producer_shape(_canonical_block_config(block)) for label, block in _blocks_by_label(normalized).items()
    }


def _upstream_prefix(producer: str, definition: WorkflowDefinition) -> list[str]:
    """The producer and every block stored before it: what its output was computed after."""
    labels = _executable_workflow_block_labels(definition)
    return labels[: labels.index(producer) + 1] if producer in labels else []


def _producer_dependencies(producer: str, definition: WorkflowDefinition) -> set[str]:
    """The producer and the top-level blocks holding the structured outputs its value was computed from."""
    containers = _top_level_labels(definition)
    dependencies: set[str] = set()
    pending = [producer]
    while pending:
        label = pending.pop()
        if label not in dependencies:
            dependencies.add(label)
            referenced = _referenced_output_labels([label], definition)
            pending.extend({containers.get(name, name) for name in referenced} - dependencies)
    return dependencies


def _producer_definition_changed(
    producer: str,
    source: WorkflowDefinition,
    candidate: WorkflowDefinition,
    source_shapes: dict[str, JsonValue],
    candidate_shapes: dict[str, JsonValue],
) -> bool:
    # Any earlier block can establish browser state read implicitly by the producer.
    # Compare the whole ordered prefix, without inferring browser effects from code.
    source_prefix = _upstream_prefix(producer, source)
    candidate_prefix = _upstream_prefix(producer, candidate)
    return (
        (source.workflow_system_prompt or None) != (candidate.workflow_system_prompt or None)
        or not source_prefix
        or source_prefix != candidate_prefix
        or any(
            source_shapes.get(label) is None
            or candidate_shapes.get(label) is None
            or source_shapes[label] != candidate_shapes[label]
            for label in set(source_prefix)
            | _producer_dependencies(producer, source)
            | _producer_dependencies(producer, candidate)
        )
    )


def _eligible_origin_output(
    ctx: AgentContext,
    producer: str,
    first_executed_label: str,
    new_definition: WorkflowDefinition,
    shapes: tuple[dict[str, JsonValue] | None, dict[str, JsonValue] | None],
) -> OriginBlockOutput | OriginOutputRefusalDetail:
    def refused(reason: OriginOutputRefusal, changed_label: str | None = None) -> OriginOutputRefusalDetail:
        return OriginOutputRefusalDetail(
            reason=reason,
            block_label=producer,
            origin_workflow_run_id=ctx.repair_origin_outputs_run_id,
            changed_label=changed_label if changed_label != producer else None,
        )

    snapshot = origin_snapshot(ctx.repair_origin_outputs)
    if not isinstance(snapshot, OriginOutputSnapshot):
        return refused(snapshot or OriginOutputRefusal.OUTPUT_UNAVAILABLE)
    if not _reuse_order_provable(
        producer, first_executed_label, new_definition
    ) or not _storage_order_is_traversal_order(snapshot.definition, producer):
        return refused(OriginOutputRefusal.ORDER_UNPROVABLE)
    recorded = snapshot.outputs.get(producer)
    if recorded is None:
        return refused(OriginOutputRefusal.UPSTREAM_ABSENT)
    if recorded.status != BlockStatus.completed:
        return refused(OriginOutputRefusal.UPSTREAM_FAILED)
    origin_shapes, candidate_shapes = shapes
    if origin_shapes is None or candidate_shapes is None:
        return refused(OriginOutputRefusal.OUTPUT_UNAVAILABLE)
    # Every LLM-driven block renders the workflow-level prompt, so a change there makes the output stale too.
    if (snapshot.definition.workflow_system_prompt or None) != (new_definition.workflow_system_prompt or None):
        return refused(OriginOutputRefusal.CHANGED_PRODUCER)
    # Like verified-state invalidation, a change anywhere upstream makes the producer's output stale.
    prefix = _upstream_prefix(producer, new_definition)
    origin_labels = _executable_workflow_block_labels(snapshot.definition)
    for index, label in enumerate(prefix):
        origin_shape = origin_shapes.get(label)
        if (
            index >= len(origin_labels)
            or origin_labels[index] != label
            or origin_shape is None
            or origin_shape != candidate_shapes.get(label)
        ):
            return refused(OriginOutputRefusal.CHANGED_PRODUCER, changed_label=label)
    # The output was computed after the prefix only if the origin itself ran each prefix block first.
    for label in prefix[:-1]:
        predecessor = snapshot.outputs.get(label)
        if predecessor is None:
            return refused(OriginOutputRefusal.UPSTREAM_ABSENT, changed_label=label)
        if predecessor.status != BlockStatus.completed:
            return refused(OriginOutputRefusal.UPSTREAM_FAILED, changed_label=label)
        if predecessor.created_at > recorded.created_at:
            return refused(OriginOutputRefusal.ORDER_UNPROVABLE, changed_label=label)
    # The retention scrubber nulls output values in place, and a completed run with no inputs keeps no
    # scrub marker, so a stored null cannot be told apart from a scrubbed value.
    if not recorded.has_value or recorded.value is None:
        return refused(OriginOutputRefusal.OUTPUT_UNAVAILABLE)
    if _names_file_of_run(recorded.value, ctx.repair_origin_outputs_run_id):
        return refused(OriginOutputRefusal.EARLIER_RUN_FILE_PATH)
    return recorded


def _names_file_of_run(value: JsonValue, workflow_run_id: str | None) -> bool:
    """Whether the value holds an absolute path in the run's own folder, which later runs cannot open. A ``file_path``
    beside a link to the same file does not count, because a file block reads the link."""
    if isinstance(value, dict):
        has_link = bool(value.get("url")) or extract_file_url_from_block_output(value) not in (
            None,
            value.get("file_path"),
        )
        return any(
            _names_file_of_run(item, workflow_run_id)
            for key, item in value.items()
            if not (has_link and key == "file_path")
        )
    if isinstance(value, list):
        return any(_names_file_of_run(item, workflow_run_id) for item in value)
    return isinstance(value, str) and value.startswith("/") and workflow_run_id in PurePosixPath(value).parts


def executed_suffix_labels(labels: list[str], definition: WorkflowDefinition) -> list[str]:
    """The labels the run executes: the finally block always runs, and a block runs the blocks nested in it."""
    finally_label = definition.finally_block_label
    requested = [*labels, finally_label] if finally_label else list(labels)
    nested = [
        member.label
        for block in get_all_blocks(definition.blocks)
        if block.label in requested
        for member in get_all_blocks([block])
    ]
    return list(dict.fromkeys([*requested, *nested]))


def _select_output_source(
    ctx: AgentContext,
    producer: str,
    first_label: str,
    definition: WorkflowDefinition,
    rejected: RejectedOutputSources,
) -> SelectedOutputSource | OriginOutputRefusalDetail:
    carrier = ctx.repair_origin_outputs
    if not _reuse_order_provable(producer, first_label, definition):
        return OriginOutputRefusalDetail(
            OriginOutputRefusal.ORDER_UNPROVABLE, producer, ctx.repair_origin_outputs_run_id
        )
    candidate_shapes = _cross_version_block_shapes(definition, ctx.workflow_id)
    refused_reason = OriginOutputRefusal.UPSTREAM_ABSENT
    rejection: OriginOutputRefusalDetail | None = None
    if producer in (ctx.verified_block_outputs or {}):
        verified = carrier.verified_sources.get(producer) if isinstance(carrier, RunOutputCarrier) else None
        if verified is None:
            # Legacy verified state predates source receipts; retain its selection semantics.
            return OriginOutputRefusalDetail(OriginOutputRefusal.OUTPUT_UNAVAILABLE, producer, None)
        rejection = rejected.get((producer, verified.workflow_run_id))
        if not _storage_order_is_traversal_order(verified.snapshot.definition, producer):
            refused_reason = OriginOutputRefusal.ORDER_UNPROVABLE
        elif rejection is None:
            refusal = selected_output_definition_refusal({producer: verified}, definition, ctx.workflow_id)
            if refusal is None:
                return verified
            refused_reason = refusal.reason
    if isinstance(carrier, RunOutputCarrier):
        sources = sorted(
            carrier.sources.values(), key=lambda source: (source.created_at, source.workflow_run_id), reverse=True
        )
        for source in sources:
            if producer not in source.snapshot.outputs:
                continue
            if (already_refused := rejected.get((producer, source.workflow_run_id))) is not None:
                rejection = rejection or already_refused
                continue
            reason = _recorded_source_refusal(
                producer, source, definition, candidate_shapes, ctx.workflow_id, kind="banked"
            )
            if reason is None:
                return SelectedOutputSource(producer, source.workflow_run_id, "banked", source.snapshot)
            refused_reason = reason
    snapshot = origin_snapshot(carrier)
    origin_run_id = ctx.repair_origin_outputs_run_id
    if snapshot is not None and (producer, origin_run_id) not in rejected:
        shapes = (
            _cross_version_block_shapes(snapshot.definition, ctx.workflow_id)
            if isinstance(snapshot, OriginOutputSnapshot)
            else None,
            candidate_shapes,
        )
        eligible = _eligible_origin_output(ctx, producer, first_label, definition, shapes)
        if isinstance(eligible, OriginOutputRefusalDetail):
            return rejection or eligible
        if isinstance(snapshot, OriginOutputSnapshot) and origin_run_id is not None:
            return SelectedOutputSource(producer, origin_run_id, "origin", snapshot)
    return (
        rejection
        or rejected.get((producer, origin_run_id))
        or OriginOutputRefusalDetail(refused_reason, producer, origin_run_id)
    )


def _reuse_order_provable(producer: str, first_label: str, definition: WorkflowDefinition) -> bool:
    workflow_labels = _executable_workflow_block_labels(definition)
    start = _top_level_labels(definition).get(first_label)
    return (
        producer in workflow_labels
        and start in workflow_labels
        and workflow_labels.index(producer) < workflow_labels.index(start)
        and _storage_order_is_traversal_order(definition, start)
    )


def _named_output_source(
    ctx: AgentContext,
    producer: str,
    first_label: str,
    definition: WorkflowDefinition,
    rejected: RejectedOutputSources,
) -> SelectedOutputSource | OriginOutputRefusalDetail | None:
    named = current_named_output_source()
    if named is None:
        return None
    if isinstance(named, RefusedOutputSource):
        owned = named.reason is not OriginOutputRefusal.FOREIGN_OR_MISMATCHED_ORIGIN
        return OriginOutputRefusalDetail(named.reason, producer, named.workflow_run_id if owned else None)
    if (rejection := rejected.get((producer, named.workflow_run_id))) is not None:
        return rejection
    if producer not in named.snapshot.outputs:
        reason: OriginOutputRefusal | None = OriginOutputRefusal.OUTPUT_UNAVAILABLE
    elif not _reuse_order_provable(producer, first_label, definition):
        reason = OriginOutputRefusal.ORDER_UNPROVABLE
    else:
        reason = _recorded_source_refusal(
            producer,
            named,
            definition,
            _cross_version_block_shapes(definition, ctx.workflow_id),
            ctx.workflow_id,
            kind="named",
        )
    if reason is not None:
        return OriginOutputRefusalDetail(reason, producer, named.workflow_run_id)
    return SelectedOutputSource(producer, named.workflow_run_id, "named", named.snapshot)


def _recorded_source_refusal(
    producer: str,
    source: CompletedOutputSource,
    definition: WorkflowDefinition,
    candidate_shapes: dict[str, JsonValue] | None,
    workflow_id: str,
    *,
    kind: OutputSourceKind,
) -> OriginOutputRefusal | None:
    snapshot = source.snapshot
    observed = snapshot.outputs[producer]
    if not _storage_order_is_traversal_order(snapshot.definition, producer):
        return OriginOutputRefusal.ORDER_UNPROVABLE
    source_shapes = _cross_version_block_shapes(snapshot.definition, workflow_id)
    if (
        candidate_shapes is None
        or source_shapes is None
        or _producer_definition_changed(producer, snapshot.definition, definition, source_shapes, candidate_shapes)
    ):
        return OriginOutputRefusal.CHANGED_PRODUCER
    if observed.status != BlockStatus.completed:
        return OriginOutputRefusal.UPSTREAM_FAILED
    if _recorded_output_unusable(observed, kind):
        return OriginOutputRefusal.OUTPUT_UNAVAILABLE
    if _names_file_of_run(observed.value, source.workflow_run_id):
        return OriginOutputRefusal.EARLIER_RUN_FILE_PATH
    return None


def _recorded_output_unusable(observed: OriginBlockOutput, source: OutputSourceKind) -> bool:
    # A run read back from storage keeps no scrub marker on a completed run with no inputs, so its null is unproven.
    return not observed.has_value or observed.value == SCRUBBED_VALUE or (source == "named" and observed.value is None)


def selected_output_definition_refusal(
    selected: dict[str, SelectedOutputSource],
    definition: WorkflowDefinition,
    workflow_id: str,
) -> OriginOutputRefusalDetail | None:
    candidate_shapes = _cross_version_block_shapes(definition, workflow_id)
    for producer, source in selected.items():
        source_shapes = _cross_version_block_shapes(source.snapshot.definition, workflow_id)
        observed = source.snapshot.outputs.get(producer)
        if candidate_shapes is None or source_shapes is None:
            reason = OriginOutputRefusal.OUTPUT_UNAVAILABLE
        elif _producer_definition_changed(
            producer, source.snapshot.definition, definition, source_shapes, candidate_shapes
        ):
            reason = OriginOutputRefusal.CHANGED_PRODUCER
        elif observed is None or _recorded_output_unusable(observed, source.source):
            reason = OriginOutputRefusal.OUTPUT_UNAVAILABLE
        elif observed.status != BlockStatus.completed:
            reason = OriginOutputRefusal.UPSTREAM_FAILED
        elif _names_file_of_run(observed.value, source.workflow_run_id):
            reason = OriginOutputRefusal.EARLIER_RUN_FILE_PATH
        else:
            continue
        return OriginOutputRefusalDetail(reason, producer, source.workflow_run_id)
    return None


@dataclass(frozen=True, slots=True)
class SuffixOutputs:
    """The outputs a suffix starts with, and why each one it reads but does not get was refused."""

    labels: list[str]
    seed: dict[str, JsonValue] = field(default_factory=dict, repr=False)
    selected: dict[str, SelectedOutputSource] = field(default_factory=dict, repr=False)
    refusals: dict[str, OriginOutputRefusalDetail] = field(default_factory=dict)
    named_refusals: dict[str, OriginOutputRefusalDetail] = field(default_factory=dict)

    @property
    def origin_refusal(self) -> OriginOutputRefusalDetail | None:
        return next(iter(self.refusals.values()), None)

    @property
    def named_refusal(self) -> OriginOutputRefusalDetail | None:
        return next(iter(self.named_refusals.values()), None)

    @property
    def refusal_by_label(self) -> dict[str, OriginOutputRefusalDetail]:
        return {label: self.named_refusals.get(label, refusal) for label, refusal in self.refusals.items()}

    @property
    def origin_labels(self) -> list[str]:
        return [label for label, source in self.selected.items() if source.source == "origin"]


def select_suffix_outputs(
    ctx: AgentContext,
    labels: list[str],
    definition: WorkflowDefinition,
    requested_labels: list[str],
    rejected: RejectedOutputSources | None = None,
) -> SuffixOutputs:
    """Find every output the suffix reads but does not produce. A refused output is left out on its own; the whole
    request comes back only when it holds the block that produces the refused output, so running it supplies it."""
    rejected = rejected or {}
    executed = executed_suffix_labels(labels, definition)
    if labels != requested_labels and _unknown_jinja_roots(executed, definition):
        return select_suffix_outputs(ctx, list(requested_labels), definition, requested_labels, rejected)
    missing = _referenced_output_labels(executed, definition) - set(executed)
    outputs = SuffixOutputs(list(labels))
    carrier = ctx.repair_origin_outputs
    containers = _top_level_labels(definition)
    # The loops of nested steps that this test runs by themselves, without their loop.
    opened_loops = {containers[label] for label in labels if label in containers} - set(labels)
    producer_order = _workflow_definition_block_labels(definition)
    producer_order.extend(sorted(missing - set(producer_order)))
    for producer in producer_order:
        if producer not in missing:
            continue
        named = _named_output_source(ctx, producer, labels[0], definition, rejected)
        if isinstance(named, SelectedOutputSource):
            outputs.selected[producer] = named
            outputs.seed[producer] = deepcopy(named.value)
            continue
        if named is not None:
            outputs.named_refusals[producer] = (
                named if named in rejected.values() else logged_origin_refusal(named, source="named")
            )
        if (
            producer in (ctx.verified_block_outputs or {})
            # The recorded output of a step in the same loop can be from another iteration.
            and (producer in opened_loops or containers.get(producer) not in opened_loops)
            and (not isinstance(carrier, RunOutputCarrier) or producer not in carrier.verified_sources)
            and (producer, None) not in rejected
        ):
            outputs.seed[producer] = deepcopy(ctx.verified_block_outputs[producer])
            continue
        source = rejected.get((producer, None)) or _select_output_source(ctx, producer, labels[0], definition, rejected)
        if isinstance(source, OriginOutputRefusalDetail):
            outputs.refusals[producer] = source if source in rejected.values() else logged_origin_refusal(source)
            continue
        outputs.selected[producer] = source
        outputs.seed[producer] = deepcopy(source.value)
    if labels != requested_labels and any(
        containers.get(producer, producer) in requested_labels for producer in outputs.refusals
    ):
        return whole_request_outputs(ctx, outputs, definition, requested_labels, rejected)
    return outputs


def whole_request_outputs(
    ctx: AgentContext,
    outputs: SuffixOutputs,
    definition: WorkflowDefinition,
    requested_labels: list[str],
    rejected: RejectedOutputSources,
) -> SuffixOutputs:
    restored = select_suffix_outputs(ctx, list(requested_labels), definition, requested_labels, rejected)
    return replace(
        restored,
        refusals={**outputs.refusals, **restored.refusals},
        named_refusals={**outputs.named_refusals, **restored.named_refusals},
    )


def resumes_with_other_inputs(
    ctx: AgentContext,
    start_label: str,
    workflow: Workflow,
    given: Mapping[str, Any],
    resolved_inputs: dict[str, Any],
    selected: Mapping[str, SelectedOutputSource],
) -> bool:
    """Whether the caller gives an input another value than the steps that left the resumable browser had, so its page
    can show another record. An input the caller leaves out is no request to change it, unless an output of another run
    is used."""
    definition = workflow.workflow_definition
    workflow_keys = _workflow_level_input_keys(definition, workflow.browser_profile_key)
    carrier = ctx.repair_origin_outputs
    verified = carrier.verified_sources if isinstance(carrier, RunOutputCarrier) else {}
    left_by = {label: verified[label] for label in _upstream_prefix(start_label, definition)[:-1] if label in verified}
    browser_runs = {source.workflow_run_id for source in left_by.values()}
    asks_for = (
        given.keys()
        if {source.workflow_run_id for source in selected.values()} <= browser_runs
        else resolved_inputs.keys()
    )
    return any(
        not _same_input(source.snapshot.input_values[key], resolved_inputs[key])
        for label, source in left_by.items()
        for key in (_producer_input_keys(label, definition) | workflow_keys) & asks_for & resolved_inputs.keys()
        if key in source.snapshot.input_values
    )


def refused_verified_source(ctx: AgentContext, rejected: RejectedOutputSources) -> bool:
    """Whether a refused output came from the run that left the resumable browser, so that browser is refused too."""
    carrier = ctx.repair_origin_outputs
    verified = carrier.verified_sources if isinstance(carrier, RunOutputCarrier) else {}
    return any(
        run_id is None or (producer in verified and verified[producer].workflow_run_id == run_id)
        for producer, run_id in rejected
    )


def _offer_suffix_outputs(ctx: AgentContext, outputs: SuffixOutputs) -> None:
    ctx.frontier_selected_output_sources = outputs.selected
    ctx.frontier_origin_reused_labels = outputs.origin_labels
    # A plan can be resolved twice, and a refusal from the first pass still explains the one that runs.
    ctx.frontier_origin_output_refusal = outputs.origin_refusal or ctx.frontier_origin_output_refusal
    ctx.frontier_named_output_refusal = outputs.named_refusal or ctx.frontier_named_output_refusal
    ctx.frontier_output_refusals = {**ctx.frontier_output_refusals, **outputs.refusal_by_label}


def resolve_suffix_outputs(
    ctx: AgentContext,
    labels: list[str],
    definition: WorkflowDefinition,
    requested_labels: list[str],
) -> UnanchoredPlan:
    outputs = select_suffix_outputs(ctx, labels, definition, requested_labels)
    _offer_suffix_outputs(ctx, outputs)
    return outputs.labels, outputs.seed, outputs.labels[0] if outputs.labels else None


def recheck_suffix_outputs(
    ctx: AgentContext,
    seed: dict[str, JsonValue],
    selected: dict[str, SelectedOutputSource],
    workflow: Workflow,
    resolved_inputs: dict[str, Any],
    labels: list[str],
    requested_labels: list[str],
    rejected: RejectedOutputSources,
    *,
    execution_settings: OriginExecutionSettings | None,
    browser_settings: OriginExecutionSettings | None = None,
    saved_profile_id: str | None = None,
    check_settings: bool = True,
    unproven_input_key: str | None = None,
) -> SuffixOutputs | None:
    """None when every reused output still holds. Otherwise each refused one is replaced by its producer's next
    source until none is refused, and every refused pair is added to ``rejected``. ``unproven_input_key`` refuses
    all of them, because the run they are for reads an input that no source was compared on."""
    outputs: SuffixOutputs | None = None
    while True:
        if unproven_input_key is not None:
            refused = {
                producer: logged_origin_refusal(
                    OriginOutputRefusalDetail(
                        OriginOutputRefusal.CHANGED_INPUT,
                        producer,
                        selected[producer].workflow_run_id if producer in selected else None,
                        parameter_key=unproven_input_key,
                    ),
                    source=selected[producer].source if producer in selected else None,
                )
                for producer in seed
            }
        else:
            refused = selected_output_run_refusals(
                ctx,
                selected,
                workflow,
                resolved_inputs,
                labels[0],
                execution_settings=execution_settings,
                browser_settings=browser_settings,
                saved_profile_id=saved_profile_id,
                check_settings=check_settings,
            )
        if not refused:
            return outputs
        for producer, refusal in refused.items():
            rejected[(producer, selected[producer].workflow_run_id if producer in selected else None)] = refusal
        outputs = select_suffix_outputs(ctx, labels, workflow.workflow_definition, requested_labels, rejected)
        labels, seed, selected = outputs.labels, outputs.seed, outputs.selected


def plan_restored_request(
    ctx: AgentContext,
    outputs: SuffixOutputs,
    definition: WorkflowDefinition,
    runtime_page_url: str | None,
) -> FrontierPlan:
    """Plan the whole request a recheck restored, leaving the plan on the context for the run that takes it."""
    _offer_suffix_outputs(ctx, outputs)
    ctx.frontier_resume_session_id = None
    ctx.frontier_requires_own_browser = False
    plan = _anchored_plan(
        ctx, (outputs.labels, outputs.seed, outputs.labels[0]), definition, runtime_page_url, outputs.labels
    )
    ctx.frontier_start_provenance = plan[3]
    return plan


def _fill_seed_from_origin(
    ctx: AgentContext,
    plan: FrontierPlan,
    new_definition: WorkflowDefinition | None,
    requested_labels: list[str] | None = None,
) -> FrontierPlan:
    labels, seed, start, provenance = plan
    if (
        (ctx.repair_origin_outputs is None and current_named_output_source() is None)
        or new_definition is None
        or not labels
    ):
        return plan
    resolved_labels, resolved_seed, resolved_start = resolve_suffix_outputs(
        ctx, labels, new_definition, requested_labels or labels
    )
    if resolved_labels != labels:
        ctx.frontier_resume_session_id = None
        ctx.frontier_requires_own_browser = False
        return _anchored_plan(
            ctx, (resolved_labels, resolved_seed, resolved_start), new_definition, None, requested_labels
        )
    # The base plan copies verified outputs without these checks, so a refused one is still in its seed.
    kept = {label: value for label, value in seed.items() if label not in ctx.frontier_output_refusals}
    return labels, {**kept, **resolved_seed}, start, provenance


def upstream_outputs_not_supplied(
    labels: list[str],
    seed: dict[str, JsonValue],
    definition: WorkflowDefinition,
    refusals: dict[str, OriginOutputRefusalDetail],
) -> list[UpstreamOutputNotSupplied]:
    """Every earlier output the run reads that neither it produces nor its seed holds. A step wired to a later step's
    output is not listed, because a saved run lacks that one too."""
    executed = executed_suffix_labels(labels, definition)
    containers = _top_level_labels(definition)
    references: dict[str, list[OutputReferenceKind]] = {}
    read_by: dict[str, list[str]] = {}
    order = _workflow_definition_block_labels(definition)

    def runs_after(producer: str, reader: str) -> bool:
        container = containers.get(producer)
        return (
            reader != definition.finally_block_label
            and container in order
            and order.index(container) > order.index(containers[reader])
            and _storage_order_is_traversal_order(definition, container)
        )

    # A nested step requested by its own label runs without its loop, so it is the one that reads.
    readers: dict[str, list[str]] = {}
    for label in executed:
        if label in containers:
            readers.setdefault(containers[label] if containers[label] in executed else label, []).append(label)
    for reader, members in readers.items():
        for producer, kinds in _output_references(members, definition).items():
            if runs_after(producer, reader):
                continue
            read_by.setdefault(producer, []).append(reader)
            references[producer] = list(dict.fromkeys([*references.get(producer, []), *kinds]))
    return [
        UpstreamOutputNotSupplied.model_validate(
            {
                **(
                    refusals.get(label) or OriginOutputRefusalDetail(OriginOutputRefusal.UPSTREAM_ABSENT, label, None)
                ).as_payload(),
                "read_by": read_by[label],
                "referenced_as": references[label],
            }
        )
        for label in containers
        if label in references and label not in executed and label not in seed
    ]


def _producer_input_keys(producer: str, definition: WorkflowDefinition) -> set[str]:
    """Run inputs the producer reads: workflow parameters it binds, its templates name or its logins take their
    account from."""
    block = _blocks_by_label(definition).get(producer)
    if block is None:
        return set()
    input_keys = {parameter.key for parameter in definition.parameters if isinstance(parameter, WorkflowParameter)}
    logins = {
        parameter.key: parameter.model_dump(mode="json")
        for parameter in definition.parameters
        if not isinstance(parameter, WorkflowParameter | OutputParameter)
    }
    config = _canonical_block_config(block)
    login_keys = {root_parameter_key(root, logins) for root in jinja_roots(json.dumps(config, default=str))}
    stack: list[JsonValue] = [config, *(login for key, login in logins.items() if key in login_keys)]
    referenced = {
        key for root in jinja_roots(json.dumps(stack, default=str)) if (key := root_parameter_key(root, input_keys))
    }
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if "parameter_type" in item:
                # A login can name the input that holds its account, without a template.
                named = {value for value in item.values() if isinstance(value, str)} & input_keys
                referenced |= {key for key in named if key == item.get("key")} or named
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return referenced


def _workflow_level_input_keys(definition: WorkflowDefinition, browser_profile_key: str | None) -> set[str]:
    """Run inputs no block has to name: the workflow prompt reads them, or they pick the saved login."""
    input_keys = {parameter.key for parameter in definition.parameters if isinstance(parameter, WorkflowParameter)}
    roots = {
        root for text in (definition.workflow_system_prompt, browser_profile_key) if text for root in jinja_roots(text)
    }
    return {key for root in roots if (key := root_parameter_key(root, input_keys)) is not None}


def _deleted_block_input_keys(label: str, stored_yaml: str) -> set[str]:
    scan = safe_load_no_dates(bind_referenced_parameters_in_yaml(stored_yaml))
    if not isinstance(scan, dict):
        return set()
    declared = declared_workflow_parameter_keys(scan)
    block = next((loc.block for loc in workflow_block_locations(scan) if loc.block.get("label") == label), None)
    if block is None or not declared:
        return set()
    # Reads raw YAML rather than _producer_input_keys because a cold start has no validated prior workflow.
    return keys_named_in(json.dumps(block, default=str), declared)


def inputs_only_read_by_deleted_block(label: str, stored_yaml: str, saved: Workflow) -> list[str]:
    """Inputs the deleted block read in ``stored_yaml`` that ``saved`` still declares and nothing left in it names.
    Any exact string or template root naming a key counts as a read, so a key in doubt is left off the list."""
    try:
        candidates = _deleted_block_input_keys(label, stored_yaml)
        if not candidates:
            return []
        scan = saved.model_dump(mode="json", include={"workflow_definition", *_CANONICAL_WORKFLOW_SETTING_FIELDS})
        # The serializer masks header values, which can reference inputs.
        scan["extra_http_headers"] = saved.extra_http_headers
        scan["cdp_connect_headers"] = saved.cdp_connect_headers
        candidates &= declared_workflow_parameter_keys(scan)
        for parameter in scan["workflow_definition"]["parameters"]:
            if parameter.get("key") in candidates:
                parameter.pop("key")
        return sorted(candidates - keys_named_in(json.dumps(scan), candidates))
    except Exception as exc:  # noqa: BLE001 - an advisory scan must never fail the write it reports on.
        # No exc_info: a validation error quotes workflow values, which can include input defaults.
        LOG.warning("ember_deleted_block_input_scan_failed", error_type=type(exc).__name__)
        return []


def origin_input_refusal(
    ctx: AgentContext,
    reused_labels: list[str],
    definition: WorkflowDefinition,
    resolved_inputs: dict[str, Any],
    *,
    browser_profile_key: str | None = None,
    require_recorded_inputs: bool = False,
    source: OutputSourceKind | None = None,
) -> OriginOutputRefusalDetail | None:
    """Refuse a reused origin output when the producer, a block before it or the workflow itself would read a
    different input in this test run than in the origin run, or when the origin input cannot be proven."""
    snapshot = origin_snapshot(ctx.repair_origin_outputs)
    origin_run_id = ctx.repair_origin_outputs_run_id
    origin_parameters = (
        {p.key: p for p in snapshot.definition.parameters if isinstance(p, WorkflowParameter)}
        if isinstance(snapshot, OriginOutputSnapshot)
        else {}
    )
    for producer in reused_labels:
        upstream_keys = set().union(
            *(
                _producer_input_keys(label, definition)
                for label in set(_upstream_prefix(producer, definition)) | _producer_dependencies(producer, definition)
            ),
            _workflow_level_input_keys(definition, browser_profile_key),
        )
        for key in sorted(upstream_keys):
            origin_parameter = origin_parameters.get(key)
            if not isinstance(snapshot, OriginOutputSnapshot) or origin_parameter is None:
                proven = False
            elif key in snapshot.input_values:
                origin_value = snapshot.input_values[key]
                proven = (
                    key in resolved_inputs
                    and origin_value != SCRUBBED_VALUE
                    and _same_input(origin_value, resolved_inputs[key])
                )
            elif require_recorded_inputs:
                proven = False
            else:
                proven = _same_input(origin_parameter.default_value, resolved_inputs.get(key))
            if not proven:
                return logged_origin_refusal(
                    OriginOutputRefusalDetail(
                        reason=OriginOutputRefusal.CHANGED_INPUT,
                        block_label=producer,
                        origin_workflow_run_id=origin_run_id,
                        parameter_key=key,
                    ),
                    source=source,
                )
    return None


def _changed_settings(
    recorded: OriginExecutionSettings | None, candidate: OriginExecutionSettings | None
) -> tuple[str, ...]:
    """Every setting that differs. All of them when either side is unknown."""
    if recorded is None or candidate is None:
        return tuple(setting.name for setting in fields(OriginExecutionSettings))
    earlier, current = asdict(recorded), asdict(candidate)
    return tuple(name for name in earlier if earlier[name] != current[name])


def selected_output_run_refusals(
    ctx: AgentContext,
    selected: dict[str, SelectedOutputSource],
    workflow: Workflow,
    resolved_inputs: dict[str, Any],
    first_executed_label: str,
    *,
    execution_settings: OriginExecutionSettings | None,
    browser_settings: OriginExecutionSettings | None = None,
    saved_profile_id: str | None = None,
    check_settings: bool = True,
) -> dict[str, OriginOutputRefusalDetail]:
    """Recheck each recorded producer's facts without assigning browser or composition credit."""
    refusals: dict[str, OriginOutputRefusalDetail] = {}
    for producer, source in selected.items():
        refusal = _selected_output_run_refusal(
            ctx,
            source,
            workflow,
            resolved_inputs,
            first_executed_label,
            execution_settings=execution_settings,
            browser_settings=browser_settings,
            saved_profile_id=saved_profile_id,
            check_settings=check_settings,
        )
        if refusal is not None:
            refusals[producer] = refusal
    return refusals


def _selected_output_run_refusal(
    ctx: AgentContext,
    source: SelectedOutputSource,
    workflow: Workflow,
    resolved_inputs: dict[str, Any],
    first_executed_label: str,
    *,
    execution_settings: OriginExecutionSettings | None,
    browser_settings: OriginExecutionSettings | None,
    saved_profile_id: str | None,
    check_settings: bool,
) -> OriginOutputRefusalDetail | None:
    producer = source.block_label
    refusal = selected_output_definition_refusal({producer: source}, workflow.workflow_definition, ctx.workflow_id)
    if refusal is not None:
        return logged_origin_refusal(refusal, source=source.source)
    source_ctx = replace(
        ctx, repair_origin_outputs=source.snapshot, repair_origin_outputs_run_id=source.workflow_run_id
    )
    if source.source == "origin":
        refusal = origin_definition_refusal(source_ctx, [producer], first_executed_label, workflow.workflow_definition)
        if refusal is not None:
            return refusal
    if check_settings:
        changed = _changed_settings(source.snapshot.settings, execution_settings)
        if source.snapshot.settings_from_browser and not _changed_settings(source.snapshot.settings, browser_settings):
            changed = ()
        # Equal settings can still pick another account's profile, through an input the producer never names.
        loaded_profile_id = source.snapshot.loaded_profile_id
        if (
            not changed
            and None not in (loaded_profile_id, saved_profile_id)
            and saved_profile_id not in (loaded_profile_id, source.snapshot.run_sink_profile_id)
        ):
            changed = ("browser_profile_id",)
        if changed:
            return logged_origin_refusal(
                OriginOutputRefusalDetail(
                    OriginOutputRefusal.CHANGED_EXECUTION_SETTINGS,
                    producer,
                    source.workflow_run_id,
                    changed_settings=changed,
                ),
                source=source.source,
            )
    return origin_input_refusal(
        source_ctx,
        [producer],
        workflow.workflow_definition,
        resolved_inputs,
        browser_profile_key=workflow.browser_profile_key,
        require_recorded_inputs=source.source != "origin",
        source=source.source,
    )


def origin_definition_refusal(
    ctx: AgentContext, reused_labels: list[str], first_executed_label: str, definition: WorkflowDefinition
) -> OriginOutputRefusalDetail | None:
    """Re-prove each reused output against the definition that will be dispatched, which the planner
    did not necessarily read."""
    if not reused_labels:
        return None
    snapshot = origin_snapshot(ctx.repair_origin_outputs)
    shapes = (
        _cross_version_block_shapes(snapshot.definition, ctx.workflow_id)
        if isinstance(snapshot, OriginOutputSnapshot)
        else None,
        _cross_version_block_shapes(definition, ctx.workflow_id),
    )
    for producer in reused_labels:
        eligible = _eligible_origin_output(ctx, producer, first_executed_label, definition, shapes)
        if isinstance(eligible, OriginOutputRefusalDetail):
            return logged_origin_refusal(eligible)
    return None


def logged_origin_refusal(
    detail: OriginOutputRefusalDetail, *, source: OutputSourceKind | None = None
) -> OriginOutputRefusalDetail:
    LOG.info("ember_frontier_origin_output_refused", **detail.as_payload(), **({"source": source} if source else {}))
    return detail


def _same_input(origin_value: OriginInputValue | None, test_value: OriginInputValue | None) -> bool:
    return json.dumps(origin_value, sort_keys=True, default=str) == json.dumps(test_value, sort_keys=True, default=str)


def _plan_frontier_base(
    ctx: AgentContext,
    requested_labels: list[str],
    old_definition: WorkflowDefinition | None,
    new_definition: WorkflowDefinition | None,
    runtime_page_url: str | None = None,
) -> FrontierPlan:
    """Plan the frontier execution.

    Returns ``(labels_to_execute, block_outputs_to_seed, frontier_start_label, start_provenance)``.

    Falls back to the full requested list on any ambiguity. When there is no
    workflow change (plain run path) the frontier is the first requested label,
    and we seed verified outputs referenced by the suffix plus prior
    browser-state outputs needed to start a downstream frontier.
    """
    # Only the plan being dispatched may name a resume browser; one left by an earlier plan that
    # never reached the seam would carry a head start into a browser it was never proven against.
    ctx.frontier_resume_session_id = None
    ctx.frontier_requires_own_browser = False
    if not requested_labels:
        return requested_labels, {}, None, "unanchored"
    if new_definition is None:
        # Nothing to prove a start against, so the run cannot claim a composition state.
        return requested_labels, {}, requested_labels[0], "unanchored"

    verified_outputs: dict[str, Any] = dict(ctx.verified_block_outputs or {})
    verified_prefix: list[str] = list(ctx.verified_prefix_labels or [])
    verified_prefix_set = set(verified_prefix)
    failed_frontier_label = _recorded_failed_frontier_label(ctx, requested_labels, new_definition)

    # No old definition (cold start or parse failure) OR no diff signal → plain path.
    if old_definition is None:
        frontier = failed_frontier_label or requested_labels[0]
        return _anchored_plan(
            ctx,
            _seed_for_frontier(requested_labels, frontier, verified_outputs, new_definition),
            new_definition,
            runtime_page_url,
            requested_labels,
        )

    try:
        invalidated = _find_invalidated_labels(old_definition, new_definition, requested_labels)
    except Exception:
        LOG.debug("Frontier diff failed, falling back to full run", exc_info=True)
        return _anchored_plan(
            ctx, (requested_labels, {}, requested_labels[0]), new_definition, runtime_page_url, requested_labels
        )

    earliest = _earliest_invalidated(requested_labels, invalidated)
    if earliest is None:
        if failed_frontier_label is not None:
            return _anchored_plan(
                ctx,
                _seed_for_frontier(
                    requested_labels,
                    failed_frontier_label,
                    verified_outputs,
                    new_definition,
                ),
                new_definition,
                runtime_page_url,
                requested_labels,
            )
        # No invalidation at all — unchanged request. Continue from the
        # first unverified requested label so a model may keep passing the
        # complete chain while the tool advances the browser in small
        # verified frontiers.
        next_frontier = _first_unverified_requested_label(requested_labels, verified_prefix_set)
        if next_frontier is not None:
            return _anchored_plan(
                ctx,
                _seed_for_frontier(requested_labels, next_frontier, verified_outputs, new_definition),
                new_definition,
                runtime_page_url,
                requested_labels,
            )

        return _anchored_plan(
            ctx,
            _seed_for_frontier(requested_labels, requested_labels[0], verified_outputs, new_definition),
            new_definition,
            runtime_page_url,
            requested_labels,
        )

    earliest_idx = requested_labels.index(earliest)
    failed_frontier_idx = (
        requested_labels.index(failed_frontier_label) if failed_frontier_label in requested_labels else None
    )
    if (
        failed_frontier_label is not None
        and failed_frontier_idx is not None
        and (failed_frontier_idx < earliest_idx or failed_frontier_label != _recorded_failed_attempted_label(ctx))
    ):
        return _anchored_plan(
            ctx,
            _seed_for_frontier(
                requested_labels,
                failed_frontier_label,
                verified_outputs,
                new_definition,
            ),
            new_definition,
            runtime_page_url,
            requested_labels,
        )

    # Ensure the prefix before the earliest invalidated label is all in the
    # verified prefix from a successful prior run. Otherwise we have no
    # trusted anchor — fall back to the full requested list.
    prefix_in_requested = [label for label in requested_labels if label != earliest]
    prefix_in_requested = prefix_in_requested[: requested_labels.index(earliest)]
    if not all(label in verified_prefix_set for label in prefix_in_requested):
        return _anchored_plan(
            ctx, (requested_labels, {}, requested_labels[0]), new_definition, runtime_page_url, requested_labels
        )

    old_by_label = _blocks_by_label(old_definition)
    is_append_only = earliest not in old_by_label
    if is_append_only:
        # Case A — append-after-success. The earliest invalidated label is a
        # new block that didn't exist in the prior definition, so the verified
        # prefix represents the browser state just before it. Start there.
        # An unverified prefix is reported, not replayed: the blocks before an appended one can
        # submit, send or pay, and the caller left them out. The run tells the model its browser
        # started blank, and the model can ask for the prefix by name.
        #
        # The prefix ran somewhere; an appended block has to run there too, or it acts on a page
        # that browser never reached. Naming it is safe only on the same evidence a resume needs.
        return _anchored_plan(
            ctx,
            _seed_for_frontier(requested_labels, earliest, verified_outputs, new_definition),
            new_definition,
            runtime_page_url,
            requested_labels,
        )

    # Edit-in-place. The edited block can only be rerun alone when the live session is provably
    # still on the page its predecessor ended on; otherwise walk back to the nearest upstream
    # state establisher, or to the full requested list when there is no safe anchor.
    if _live_session_is_at_frontier_anchor(ctx, earliest, new_definition, runtime_page_url):
        return _anchored_plan(
            ctx,
            _seed_for_frontier(requested_labels, earliest, verified_outputs, new_definition),
            new_definition,
            runtime_page_url,
            requested_labels,
        )
    anchor = _nearest_upstream_state_establisher(requested_labels, earliest, new_definition)
    if anchor is None:
        return _anchored_plan(
            ctx, (requested_labels, {}, requested_labels[0]), new_definition, runtime_page_url, requested_labels
        )
    return _anchored_plan(
        ctx,
        _seed_for_frontier(requested_labels, anchor, verified_outputs, new_definition),
        new_definition,
        runtime_page_url,
        requested_labels,
    )


def _first_unverified_requested_label(requested_labels: list[str], verified_prefix_set: set[str]) -> str | None:
    for label in requested_labels:
        if label not in verified_prefix_set:
            return label
    return None


def _frontier_label_shape_hashes(labels: list[str], workflow_definition: object | None) -> dict[str, str] | None:
    hashes = block_shape_hashes_by_label(labels, workflow_definition)
    return hashes if len(hashes) == len(set(labels)) else None


def _recorded_failed_attempted_label(ctx: AgentContext) -> str | None:
    outcome = ctx.latest_recorded_build_test_outcome
    if not isinstance(outcome, RecordedBuildTestOutcome) or not outcome.attempted_block_label:
        return None
    return outcome.attempted_block_label


def _recorded_failed_frontier_label(
    ctx: AgentContext,
    requested_labels: list[str],
    new_definition: object | None = None,
) -> str | None:
    outcome = ctx.latest_recorded_build_test_outcome
    if not isinstance(outcome, RecordedBuildTestOutcome):
        return None
    if outcome.phase != "persisted_block_run" or outcome.verdict != "repairable_failure":
        return None
    if not outcome.attempted_block_label:
        return None
    recorded_requested_labels = outcome.requested_block_labels or outcome.block_labels
    if len(recorded_requested_labels) != len(requested_labels):
        return None
    if recorded_requested_labels == requested_labels:
        return outcome.attempted_block_label if outcome.attempted_block_label in requested_labels else None

    recorded_shape_hashes = outcome.block_shape_hashes
    attempted_shape = recorded_shape_hashes.get(outcome.attempted_block_label)
    if not attempted_shape:
        return None
    current_shape_hashes = _frontier_label_shape_hashes(requested_labels, new_definition)
    if current_shape_hashes is None:
        return None
    recorded_chain_shapes = [recorded_shape_hashes.get(label) for label in recorded_requested_labels]
    current_chain_shapes = [current_shape_hashes.get(label) for label in requested_labels]
    if any(shape is None for shape in recorded_chain_shapes) or recorded_chain_shapes != current_chain_shapes:
        return None
    candidates = [label for label in requested_labels if current_shape_hashes.get(label) == attempted_shape]
    return candidates[0] if len(candidates) == 1 else None


def _seed_for_frontier(
    requested_labels: list[str],
    frontier: str,
    verified_outputs: dict[str, Any],
    new_definition: object | None,
) -> tuple[list[str], dict[str, Any], str]:
    try:
        idx = requested_labels.index(frontier)
    except ValueError:
        return requested_labels, {}, requested_labels[0]
    labels_to_execute = requested_labels[idx:]
    workflow_labels = _workflow_definition_block_labels(new_definition)
    if frontier in workflow_labels:
        prefix_labels = workflow_labels[: workflow_labels.index(frontier)]
    else:
        prefix_labels = requested_labels[:idx]
    if not prefix_labels:
        return labels_to_execute, {}, frontier
    if idx and _unknown_jinja_roots(labels_to_execute, new_definition):
        return _seed_for_frontier(requested_labels, requested_labels[0], verified_outputs, new_definition)
    serialized_configs = _serialized_frontier_block_configs(labels_to_execute, new_definition)
    suffix_refs, block_form_refs, _ = _classify_frontier_jinja_refs(
        labels_to_execute, new_definition, serialized_configs
    )
    needed = suffix_refs | block_form_refs
    containers = _top_level_labels(new_definition)
    if idx and any(
        containers.get(label, label) in requested_labels[:idx] for label in needed - verified_outputs.keys()
    ):
        return _seed_for_frontier(requested_labels, requested_labels[0], verified_outputs, new_definition)
    seed: dict[str, Any] = {
        label: verified_outputs[label] for label in prefix_labels if label in needed and label in verified_outputs
    }
    by_label = _blocks_by_label(new_definition)
    for label in prefix_labels:
        block = by_label.get(label)
        if block is None or _block_type_name(block) not in _BLOCK_TYPES_STATE_ESTABLISHER:
            continue
        if label in verified_outputs:
            seed.setdefault(label, verified_outputs[label])
    return labels_to_execute, seed, frontier


def _workflow_with_runtime_block_goal_context(workflow: Workflow, ctx: EmberContext) -> Workflow:
    block_goal_main_goal = ctx.block_goal_main_goal or ctx.user_message or ""
    if not block_goal_main_goal:
        LOG.warning("run_blocks invoked without block-goal context; using persisted workflow goals unchanged")
        return workflow
    return wrap_workflow_block_goals(workflow, block_goal_main_goal)


def _blank_runtime_page_url(value: object) -> bool:
    if not isinstance(value, str):
        return True
    # Chrome/CDP can expose ":" while the page is still in early blank-page initialization.
    return value.strip() in {"about:blank", "", ":"}


def _missing_runtime_frontier_block_url(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _same_runtime_page(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    try:
        left_parsed = urlparse(left)
        right_parsed = urlparse(right)
    except ValueError:
        return False
    return (
        left_parsed.scheme.lower(),
        left_parsed.netloc.lower(),
        left_parsed.path,
        left_parsed.query,
    ) == (
        right_parsed.scheme.lower(),
        right_parsed.netloc.lower(),
        right_parsed.path,
        right_parsed.query,
    )


def _frontier_anchor_url_from_value(value: object, *, depth: int = 0) -> str | None:
    if depth > 3:
        return None
    direct = _valid_runtime_anchor_url(value)
    if direct is not None:
        return direct
    if isinstance(value, dict):
        for key in ("current_url", "url", "page_url"):
            candidate = _valid_runtime_anchor_url(value.get(key))
            if candidate is not None:
                return candidate
        for nested in value.values():
            candidate = _frontier_anchor_url_from_value(nested, depth=depth + 1)
            if candidate is not None:
                return candidate
    if isinstance(value, list):
        for nested in value:
            candidate = _frontier_anchor_url_from_value(nested, depth=depth + 1)
            if candidate is not None:
                return candidate
    return None


def _frontier_runtime_anchor_url(ctx: EmberContext, block_outputs_to_seed: dict[str, Any]) -> str | None:
    for value in (
        ctx.verified_prefix_current_url,
        getattr(ctx, "composition_page_evidence", None),
        _recorded_failed_run_anchor_url(ctx),
    ):
        candidate = _frontier_anchor_url_from_value(value)
        if candidate is not None:
            return candidate
    for value in reversed(list((block_outputs_to_seed or {}).values())):
        candidate = _frontier_anchor_url_from_value(value)
        if candidate is not None:
            return candidate
    return None


def _iter_workflow_model_blocks(blocks: list[BlockTypeVar] | None) -> list[BlockTypeVar]:
    if not isinstance(blocks, list):
        return []
    return get_all_blocks(blocks)


def _workflow_model_block_by_label(workflow_definition: object | None, label: str | None) -> BlockTypeVar | None:
    if workflow_definition is None or not label:
        return None
    blocks = workflow_definition.blocks if hasattr(workflow_definition, "blocks") else None
    for block in _iter_workflow_model_blocks(blocks):
        if block.label == label:
            return block
    return None


def _has_verified_prefix_before_frontier(
    ctx: AgentContext,
    workflow_definition: object | None,
    frontier_label: str | None,
    *,
    include_recorded_failed_prefix: bool = True,
) -> bool:
    if not frontier_label:
        return False
    # The finally block runs outside traversal, so it is never part of a frontier's prefix.
    workflow_labels = _executable_workflow_block_labels(workflow_definition)
    if frontier_label not in workflow_labels:
        return False
    prefix_labels = workflow_labels[: workflow_labels.index(frontier_label)]
    if not prefix_labels:
        return False
    verified = set(ctx.verified_prefix_labels or [])
    return all(label in verified for label in prefix_labels) or (
        include_recorded_failed_prefix
        and _has_recorded_failed_prefix_before_frontier(ctx, workflow_definition, frontier_label)
    )


def _has_recorded_failed_prefix_before_frontier(
    ctx: AgentContext, workflow_definition: object | None, frontier_label: str | None
) -> bool:
    if not frontier_label:
        return False
    workflow_labels = _workflow_definition_block_labels(workflow_definition)
    try:
        frontier_idx = workflow_labels.index(frontier_label)
    except ValueError:
        return False
    if frontier_idx == 0:
        return False
    return _recorded_failed_frontier_label(ctx, workflow_labels, workflow_definition) == frontier_label


def _recorded_failed_run_anchor_url(ctx: EmberContext) -> str | None:
    outcome = ctx.latest_recorded_build_test_outcome
    if not isinstance(outcome, RecordedBuildTestOutcome) or not outcome.workflow_run_id:
        return None
    evidence = ctx.workflow_verification_evidence
    if evidence.workflow_run_id != outcome.workflow_run_id:
        return None
    return evidence.current_url


def _workflow_with_runtime_frontier_anchor(
    workflow: Workflow,
    ctx: EmberContext,
    *,
    labels_to_execute: list[str],
    frontier_start_label: str | None,
    block_outputs_to_seed: dict[str, Any],
    include_recorded_failed_prefix: bool = True,
) -> tuple[Workflow, str | None]:
    if not labels_to_execute:
        return workflow, None
    workflow_definition = workflow.workflow_definition
    if not _has_verified_prefix_before_frontier(
        ctx,
        workflow_definition,
        frontier_start_label,
        include_recorded_failed_prefix=include_recorded_failed_prefix,
    ):
        return workflow, None

    first_label = labels_to_execute[0]
    first_block = _workflow_model_block_by_label(workflow_definition, first_label)
    if first_block is None or not hasattr(first_block, "url"):
        return workflow, None

    anchor_url = _frontier_runtime_anchor_url(ctx, block_outputs_to_seed)
    if anchor_url is None:
        return workflow, None

    existing_url = _valid_runtime_anchor_url(first_block.url if hasattr(first_block, "url") else None)
    if existing_url is not None and not _same_runtime_page(existing_url, anchor_url):
        return workflow, None

    if existing_url is not None:
        if _block_type_name(first_block) != BlockType.NAVIGATION.value:
            return workflow, None
        anchored = workflow.model_copy(deep=True)
        anchored_block = _workflow_model_block_by_label(anchored.workflow_definition, first_label)
        if anchored_block is None or not hasattr(anchored_block, "url"):
            return workflow, None
        anchored_block.url = None
        LOG.info(
            "Cleared runtime frontier URL to preserve browser state",
            frontier_start_label=frontier_start_label,
            first_block_label=first_label,
            existing_url=existing_url,
            continuation_url=anchor_url,
        )
        return anchored, anchor_url

    LOG.info(
        "Preserved runtime frontier browser state without URL reload",
        frontier_start_label=frontier_start_label,
        first_block_label=first_label,
        continuation_url=anchor_url,
    )
    return workflow, anchor_url


async def _workflow_with_runtime_frontier_starter_url_seed(
    workflow: Workflow,
    ctx: EmberContext,
    *,
    labels_to_execute: list[str],
    runtime_frontier_anchor_url: str | None,
    session_id_override: str | None = None,
) -> Workflow:
    session_id = session_id_override or ctx.browser_session_id
    if not labels_to_execute or runtime_frontier_anchor_url is None or not session_id:
        return workflow

    first_label = labels_to_execute[0]
    first_block = _workflow_model_block_by_label(workflow.workflow_definition, first_label)
    if (
        first_block is None
        or not hasattr(first_block, "url")
        or _block_type_name(first_block) != BlockType.NAVIGATION.value
        or not _missing_runtime_frontier_block_url(first_block.url)
    ):
        return workflow

    current_page_url: str | None = None
    try:
        browser_state = await resolve_browser_state_for_context(ctx, session_id=session_id)
        if browser_state is not None:
            page = await browser_state.get_working_page()
            # Playwright Page.url is exposed as a dynamic property at this boundary.
            current_page_url = page.url if page is not None else None
    except Exception:
        LOG.debug(
            "Failed to inspect runtime frontier browser page before starter URL seed",
            browser_session_id=session_id,
            frontier_start_label=first_label,
            exc_info=True,
        )

    if not _blank_runtime_page_url(current_page_url):
        LOG.info(
            "Preserved attached runtime frontier browser page",
            browser_session_id=session_id,
            frontier_start_label=first_label,
            current_url=current_page_url,
            continuation_url=runtime_frontier_anchor_url,
        )
        return workflow

    seeded = workflow.model_copy(deep=True)
    seeded_block = _workflow_model_block_by_label(seeded.workflow_definition, first_label)
    # Defensive: the copied workflow definition should preserve labels and URL fields.
    if seeded_block is None or not hasattr(seeded_block, "url"):
        return workflow
    seeded_block.url = runtime_frontier_anchor_url
    LOG.info(
        "Seeded runtime frontier starter URL because attached browser page was blank",
        browser_session_id=session_id,
        frontier_start_label=first_label,
        current_url=current_page_url,
        continuation_url=runtime_frontier_anchor_url,
    )
    return seeded
