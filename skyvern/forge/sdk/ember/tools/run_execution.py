from __future__ import annotations

import ast
import asyncio
import base64
import codecs
import copy
import hashlib
import io
import json
import os
import re
import tempfile
import time
from collections import defaultdict
from collections.abc import Awaitable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict
from urllib.parse import urlparse

import pyarrow.parquet as pq
import structlog
from fastapi import HTTPException

from skyvern.config import settings
from skyvern.constants import EMBER_RUN_CREATOR, SCRUBBED_VALUE
from skyvern.exceptions import (
    BrowserSessionClosed,
    BrowserSessionStartupTimeout,
    EmberInlineSequentialCredentialUnsupported,
    MissingValueForParameter,
    PDFParsingError,
    WorkflowNotFound,
)
from skyvern.forge import app
from skyvern.forge.agent_functions import RunBrowserCategory, RunBrowserRecord, RunProxyKind
from skyvern.forge.failure_classifier import without_output_only_categories, without_output_only_labels
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.storage.base import artifact_filename_from_uri
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db._sentinels import _UNSET
from skyvern.forge.sdk.db.enums import BrowserSeedSource
from skyvern.forge.sdk.db.exceptions import EmberProposalConflictError, EmberProposalConflictReason
from skyvern.forge.sdk.ember.active_run_session import (
    ActiveRunSessionAssociation,
    clear_active_run_session,
    publish_active_run_session,
)
from skyvern.forge.sdk.ember.agent_context import (
    FrontierStartProvenance,
    OriginRunRedactionRegistry,
    PreRunPageReference,
    RegisteredArtifactEntry,
    RegisteredArtifactEvidence,
    RegisteredDownloadTextError,
)
from skyvern.forge.sdk.ember.authoring_parameter_binding import _literal_locator_selector
from skyvern.forge.sdk.ember.budget_expiry import (
    BudgetExpiryState,
    RecordedBlockState,
    RecordedRunState,
)
from skyvern.forge.sdk.ember.build_test_connect_failure import (
    SUPERSEDED_BY_NEWER_TEST_REASON,
    BuildTestConnectFailure,
    BuildTestConnectFailureState,
    build_test_connect_failure_sentence,
)
from skyvern.forge.sdk.ember.build_test_outcome import (
    ACTION_OBSERVATIONS_EMPTY,
    ACTION_TRACE_PER_TASK_LIMIT,
    BLOCK_FACT_MAX_CHARS,
    DOWNLOAD_TEXT_AFTER_PARSE_TIMEOUT,
    DOWNLOAD_TEXT_AFTER_TIME_LIMIT,
    DOWNLOAD_TEXT_OVER_SIZE_LIMIT,
    DOWNLOAD_TEXT_PAST_CHAR_LIMIT,
    DOWNLOAD_TEXT_PAST_FILE_LIMIT,
    DOWNLOAD_TEXT_WITHHELD,
    FAILURE_OMITTED_AGENT_STEP_CHILD,
    FAILURE_OMITTED_NONE_RECORDED,
    INFRASTRUCTURE_RUNNER_ERROR_CODES,
    MISSED_FIXED_IP,
    OBSERVED_BLOCK_END_URLS_UNREPORTABLE,
    OBSERVED_BLOCK_END_URLS_WITHHELD,
    SCREENSHOT_OMITTED_NOT_KEPT,
    SCREENSHOTS_NOT_KEPT,
    SOLVER_ATTEMPT_KEY,
    UPSTREAM_OUTPUTS_NOT_SUPPLIED_KEY,
    BuildTestEvidencePacket,
    BuildTestPacketAiFallbackBlock,
    BuildTestPacketDownload,
    BuildTestPacketFailure,
    BuildTestPacketLocatorObservation,
    BuildTestPacketLocatorUnobservedReason,
    BuildTestPacketPageCapture,
    BuildTestPacketPageState,
    BuildTestPacketRegisteredOutput,
    BuildTestPacketRequestedOutput,
    BuildTestPacketRun,
    BuildTestPacketRunBrowser,
    BuildTestPacketScreenshot,
    BuildTestPacketUnfinishedItem,
    LoopInputFact,
    LoopInputs,
    LoopInputsUnavailable,
    LoopSelectedInput,
    RecordedBuildTestOutcome,
    SavedProfileNotLoaded,
    SolverAttempt,
    SolverFacts,
    UpstreamOutputNotSupplied,
    append_omission_notice,
    authored_block_parameter_keys_from_workflow,
    authored_structure_signature_from_workflow,
    bind_post_run_page_evidence,
    challenge_notices,
    coerce_block_action_observations,
    coerce_block_end_urls,
    connect_failure_from_run_blocks_result,
    failed_operation_from_run_blocks_result,
    governing_solver_receipt,
    lacked_start,
    newest_failed_block,
    post_run_page_capture_from_result,
    prior_attempt_change_identity,
    record_build_test_outcome,
    recorded_observations,
    recorded_outcome_from_run_blocks_result,
    recovered_agent_step_child_ids,
    saved_profile_not_loaded,
    solver_receipt,
)
from skyvern.forge.sdk.ember.build_test_outside_cancel import (
    OUTSIDE_CANCEL_KEY,
    OutsideCancel,
    outside_cancel_from_result,
    outside_cancel_sentence,
)
from skyvern.forge.sdk.ember.challenge_evidence import (
    ChallengeEvidenceSource,
    ChallengeKind,
    carrier_backed_anti_bot_categories,
    composition_challenge_carrier,
    first_carrier_backed_anti_bot_source,
)
from skyvern.forge.sdk.ember.completion_output_grounding import page_evidence_prose_text
from skyvern.forge.sdk.ember.completion_verification import (
    CompletionVerificationResult,
    CriterionVerdict,
)
from skyvern.forge.sdk.ember.composition_browser_expressions import (
    resolved_locator_selector_candidates_expression,
)
from skyvern.forge.sdk.ember.composition_evidence import (
    has_bounded_page_schema,
    model_visible_composition_evidence,
    parse_composition_html,
    stamp_page_evidence_provenance,
    without_authoring_facts,
)
from skyvern.forge.sdk.ember.config import EmberTestMachine, EmberTestMachineUnavailable
from skyvern.forge.sdk.ember.context import (
    EmberContext,
    EmberTestInput,
    PageObstruction,
    SkippedPrefixBlock,
    block_failure_code,
    ember_sees_notes,
    upsert_narrative_block_attempt,
)
from skyvern.forge.sdk.ember.cost_telemetry import exclude_workflow_block_cost
from skyvern.forge.sdk.ember.diagnosis_repair_contract import (
    DiagnosisRepairContract,
    build_diagnosis_repair_contract,
    solver_facts_from_traces,
)
from skyvern.forge.sdk.ember.enforcement import (
    proxy_hop_failure_reason,
)
from skyvern.forge.sdk.ember.failure_tracking import block_shape_hashes_by_label
from skyvern.forge.sdk.ember.frontier_provenance_dump import frontier_dump_root, trust_snapshot, write_packet
from skyvern.forge.sdk.ember.heal_content_sanitization import build_heal_episode_detail
from skyvern.forge.sdk.ember.input_references import file_inputs_read
from skyvern.forge.sdk.ember.narration import _TERMINAL_BLOCK_STATUSES, NarratorState, narrator_poll_tick
from skyvern.forge.sdk.ember.nav_attribution import (
    block_nav_error_codes,
    iter_failure_reason_codes,
    machine_code_positions,
    proxy_owns_nav_codes,
    restore_machine_codes,
    target_owns_nav_codes,
)
from skyvern.forge.sdk.ember.next_step import read_next_step
from skyvern.forge.sdk.ember.outcome_verification_trace import record_gate_decision
from skyvern.forge.sdk.ember.output_utils import (
    _BASE64_IMAGE_OMITTED_MESSAGE,
    _INTERNAL_GOAL_PATH_OMISSIONS_KEY,
    _INTERNAL_RUN_CANCELLED_BY_WATCHDOG_KEY,
    _INTERNAL_RUN_OUTCOME_RECORDED_KEY,
    BUILD_TEST_PACKET_KEY,
    DOWNLOADS_NOTICE_PREFIX,
    LOOP_INPUTS_KEY,
    REGISTERED_OUTPUTS_NOTICE_PREFIX,
    _cut_to_serialized_chars,
    bounded_loop_inputs,
    build_run_blocks_response,
    iter_failure_reasons,
    labelled_block_names,
    labelled_url_screen_reasons,
    project_build_test_packet_for_llm,
    sanitize_tool_result_for_llm,
    screened_recorded_url,
)
from skyvern.forge.sdk.ember.repair_origin_run import (
    OriginExecutionSettings,
    OriginOutputRefusalDetail,
    RunOutputCarrier,
    SelectedOutputSource,
    bank_completed_outputs,
    browser_session_settings,
    build_test_preview_run,
)
from skyvern.forge.sdk.ember.request_policy import blank_required_login_inputs
from skyvern.forge.sdk.ember.review_gate import workflow_block_fingerprints
from skyvern.forge.sdk.ember.run_outcome import (
    TERMINAL_CHALLENGE_RUN_OUTCOME_REASON_CODE,
    RecordedRunOutcome,
    RunOutcomeReasonCode,
    RunOutcomeRole,
    RunOutcomeVerdict,
    interim_run_start_outcome,
    is_interim_run_outcome,
    run_outcome_display_reason,
    trusted_terminal_challenge_category_name,
)
from skyvern.forge.sdk.ember.runtime import (
    AgentContext,
    BuildTestBrowserSeed,
    _build_test_connect_failure_result,
    _build_test_session_occupancy_stop,
    acquire_fresh_exit_browser_session,
    browser_session_lock,
    browser_session_recovery,
    claim_build_test_prestart,
    close_browser_session_quietly,
    discard_build_test_prestart,
    end_minted_browser_renewal,
    ending_browser_seconds_left,
    ensure_build_test_browser_session,
    hand_off_browser_to_studio,
    record_attached_browser_driver,
    resolve_persistent_browser_state,
    start_browser_driver_release,
    start_build_test_prestart,
    verify_build_test_browser_session_by_attaching,
    wait_for_driver_releases,
)
from skyvern.forge.sdk.ember.runtime_authoring_repair import (
    build_test_page_state_from_evidence,
    inject_runtime_authoring_repair_context,
    is_runtime_authoring_repair_context,
    post_run_inspection_cleanly_matches,
    record_pending_runtime_authoring_repair_context,
    repair_page_evidence_is_admissible,
    same_run_typed_challenge_kind,
)
from skyvern.forge.sdk.ember.screenshot_utils import (
    ScreenshotActionRelation,
    ScreenshotProvenance,
    enqueue_screenshot,
    enqueue_screenshot_from_result,
    stored_run_frame_provenance,
)
from skyvern.forge.sdk.ember.secret_scrub import (
    hide_new_account_passwords_before_browser_calls,
    is_registered_scrub_value,
    register_recorded_new_account_passwords,
    register_saved_new_account_passwords,
    register_secret_field_value,
    register_secret_scrub_values_from_structure,
    registered_scrub_values,
    scrub_secrets_from_structure,
    scrub_secrets_from_text,
    string_leaves,
)
from skyvern.forge.sdk.ember.streaming_adapter import emit_progress_narration
from skyvern.forge.sdk.ember.tracing_setup import ember_span
from skyvern.forge.sdk.ember.turn_halt import (
    stash_build_test_superseded_halt,
    stash_turn_halt_from_blocker_signal,
)
from skyvern.forge.sdk.ember.turn_origin import TurnOrigin
from skyvern.forge.sdk.ember.workflow_credential_utils import LEGACY_BITWARDEN_PARAM_ID_PREFIX
from skyvern.forge.sdk.ember.workflow_yaml import (
    _process_workflow_yaml,
    runner_code_block_associations,
    stored_block_code,
)
from skyvern.forge.sdk.executor.factory import AsyncExecutorFactory
from skyvern.forge.sdk.integrations.connected_accounts import (
    org_connections_by_id,
    record_run_connection_ids,
)
from skyvern.forge.sdk.schemas.credentials import (
    CredentialVaultType,
    CreditCardCredential,
    PasswordCredential,
    SecretCredential,
)
from skyvern.forge.sdk.schemas.ember import (
    EmberRunOutcomeUpdate,
    EmberRunStartedUpdate,
    EmberStreamMessageType,
    EmberTestBrowserStartingUpdate,
)
from skyvern.forge.sdk.schemas.ember_turn_outcome import DeliveredOutputFile
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    FreshExitOutcome,
    FreshExitReceipt,
    NoAlternateReason,
    is_final_status,
)
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.forge.sdk.services.request_principal import get_request_principal, requesting_user_id
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.forge.sdk.utils.pdf_parser import PdfExtractStats
from skyvern.forge.sdk.workflow.authoring_yaml import workflow_to_authoring_yaml
from skyvern.forge.sdk.workflow.block_notes import drop_submitted_note_fields
from skyvern.forge.sdk.workflow.code_block_security import (
    CodeBlockSecurityError,
    CodeBlockSecurityInput,
    runtime_code_security_errors,
)
from skyvern.forge.sdk.workflow.document_text import SUPPORTED_DOCUMENT_EXTENSIONS, DocumentText
from skyvern.forge.sdk.workflow.exceptions import FileParseTimeout
from skyvern.forge.sdk.workflow.models.block import (
    Block,
    BlockTypeVar,
    CodeBlock,
    ComputerUseBlock,
    ConditionalBlock,
    ForLoopBlock,
    WhileLoopBlock,
    can_make_new_account_password,
    get_all_blocks,
    labels_only_on_untaken_branches,
    read_pdf_text_layer,
    resolve_conditional_merge_edges,
)
from skyvern.forge.sdk.workflow.models.code_block_recorder import RECORDED_FAILURE_RESPONSE_MAX_CHARS
from skyvern.forge.sdk.workflow.models.parameter import (
    OutputParameter,
    WorkflowParameter,
    WorkflowParameterType,
    is_sensitive_workflow_parameter,
)
from skyvern.forge.sdk.workflow.models.tags import event_inputs_tag
from skyvern.forge.sdk.workflow.models.workflow import (
    EMBER_TEST_WORKFLOW_CREATOR,
    Workflow,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowRunOutputParameter,
    WorkflowRunParameter,
    WorkflowRunStatus,
    workflow_definition_sha256,
)
from skyvern.forge.sdk.workflow.reached_download_target import generated_file_artifact_ids
from skyvern.forge.sdk.workflow.runtime_secret_bridge import consume_ember_runtime_secret_values
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.proxy_location import ProxyLocationInput, runtime_proxy_location
from skyvern.schemas.proxy_pinning import isp_geo_target_as_location
from skyvern.schemas.self_heal import HealEpisodeDetail, HealStatus
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.services.otp_service import end_code_wait_after, read_code_wait_inbox_facts
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.files import initialize_skyvern_state_file
from skyvern.utils.raw_secret_redaction import redact_raw_secrets_for_prompt, redact_totp_runtime_values
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import Action, ActionStatus
from skyvern.webeye.utils.page import SkyvernFrame

from ._shared import (
    _FAILED_BLOCK_STATUSES,
    RUN_BLOCKS_SAFETY_CEILING_SECONDS,
    _completed_run_block_labels,
    _composition_unverified_current_workflow_labels,
    _current_executable_workflow_block_labels,
    _current_finally_block_label,
    _current_workflow_block_labels,
    _ember_seconds_remaining,
    _executable_workflow_block_labels,
    _failed_run_block_labels,
    _fallback_page_info,
    _unverified_current_workflow_labels,
    _valid_runtime_anchor_url,
    _workflow_definition_block_labels,
    _workflow_verification_evidence,
    browser_session_hop_proxy,
)
from .banned_blocks import _ember_authoring_capability
from .blockers import (
    _analyze_run_blocks,
    _artifact_challenge_flag_from_result,
    _latch_suppression_blocker_message,
    _looks_like_anti_bot_blocker,
    _run_blocks_structured_blocker_message,
    _safe_read_workflow_run,
    _trusted_post_drain_status,
)
from .browser_code import restore_page_state_before_run
from .completion import _artifact_health_blocker_from_result
from .composition_capture import (
    _read_run_session_page_evidence,
    store_post_run_page_evidence,
)
from .credentials import (
    _credential_ids_validation_error,
    _credential_run_approval_error,
    choose_saved_credentials,
    run_credential_gate,
    run_input_vault_placement_error,
)
from .frontier import (
    FrontierRequest,
    RejectedOutputSources,
    SuffixOutputs,
    _blank_runtime_page_url,
    _workflow_with_runtime_block_goal_context,
    _workflow_with_runtime_frontier_anchor,
    _workflow_with_runtime_frontier_starter_url_seed,
    can_open_a_page,
    first_steps_on_the_page,
    plan_restored_request,
    recheck_suffix_outputs,
    refused_verified_source,
    resumes_with_other_inputs,
    run_state_used,
    upstream_outputs_not_supplied,
    whole_request_outputs,
)
from .guardrails import (
    _authority_tool_error,
    _parameter_binding_invariant_error,
    _placeholder_for_parameter_type,
)
from .page_challenge import studio_browser_in_use
from .scouting import _mark_post_run_page_observed, _redact_codeblock_value
from .workflow_update import (
    EmberCanonicalWorkflowUnavailableError,
    ProposalAdoptionOutcome,
    adopt_stored_workflow_candidate,
    canonical_workflow_unavailable_result,
    prior_draft_settings_match_stored_candidate,
    proposal_conflict_result,
    require_active_canonical_workflow,
    strip_ember_yaml_headers,
    unseen_adoption,
)

LOG = structlog.get_logger()

EMBER_CODE_SECURITY_FAILURE_CATEGORY = "COPILOT_CODE_SECURITY"


def _code_security_failure_category(error: CodeBlockSecurityError) -> dict[str, str | float]:
    return {
        "category": EMBER_CODE_SECURITY_FAILURE_CATEGORY,
        "reason_code": error.reason_code,
        "confidence_float": 0.99,
        "reasoning": f"{error.reason_code}: blocked {error.surface} before browser dispatch",
    }


_MAX_REGISTERED_ARTIFACTS = 3
_MAX_REGISTERED_ARTIFACT_BYTES = 5 * 1024 * 1024
_MAX_REGISTERED_ARTIFACT_TEXT_CHARS = 20_000
# Logged in place of the file name, which can carry customer document metadata.
_REGISTERED_DOWNLOAD_PARSE_IDENTIFIER = "copilot_registered_download"
# Shared by every copilot session in this API process, so parses a timeout left running never hold more than two
# threads; a read queued behind them times out instead.
_REGISTERED_DOWNLOAD_PARSE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="copilot_download_text")

_POST_RUN_PAGE_HTML_ARTIFACT_TYPES = (ArtifactType.HTML_ACTION, ArtifactType.HTML_SCRAPE)
_MAX_POST_RUN_PAGE_HTML_CHARS = 1_500_000
_POST_RUN_PAGE_PARSE_TIMEOUT_SECONDS = 15.0
# Non-S3 backends ignore an artifact's bundle_key and return the whole ZIP; page HTML never
# starts with a ZIP local/central/spanning signature, so treat these prefixes as fail-closed.
_ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

# 5 s balances how quickly a terminal row is noticed against DB load (240 polls worst case at the safety ceiling).
RUN_BLOCKS_POLL_INTERVAL_SECONDS = 5.0
# Bounds how long this process stamps a kept browser whose run never reports final, after the turn that minted it.
_KEPT_RUN_ACTIVITY_RENEWAL_CAP_SECONDS = 20 * 60

EMBER_SANDBOX_UNAVAILABLE_ERROR = "Sandboxed worker is unavailable; execution was not started."
EMBER_SNAPSHOT_PREPARATION_ERROR = "Unable to prepare the Ember test-run snapshot; execution was not started."


EMBER_FOLDER_REFERENCE_ERROR = (
    "This test run names a browser session, profile or workflow in a folder you cannot run; remove that reference "
    "and try again. Execution was not started."
)
_PROPOSAL_BIND_REFUSED_KEY = "proposal_bind_refused"
EMBER_PROPOSAL_SETTINGS_CHANGED_ERROR = (
    "This request's workflow settings differ from the pending Ember proposal's; "
    "re-save the proposal with the current settings, then test again."
)

# Block types that can reach exec() in the API process, so a run containing one may
# only proceed on the sandboxed worker. CODE compiles user code directly;
# WORKFLOW_TRIGGER runs its child in-process with block_labels=None, which both
# executes the child's own code blocks and re-opens the cached-script import path;
# TaskV2 synthesizes a code block at runtime from planner output. The latter two
# cannot be proven code-free by inspecting the draft, so they stay fail-closed.
_SANDBOX_REQUIRED_BLOCK_TYPES = frozenset(
    {
        BlockType.CODE.value,
        BlockType.WORKFLOW_TRIGGER.value,
        BlockType.TaskV2.value,
    }
)

# Detached cleanup tasks held here so the garbage collector does not drop them
# while they still have work to do, and so the "task exception was never
# retrieved" warning cannot fire — each task adds a done-callback that logs
# exceptions and removes itself from this set.
_DETACHED_CLEANUP_TASKS: set[asyncio.Task] = set()

# Longer than the two longest cleanup steps together: saving downloads (180 s) and webhook retries (150 s).
_FINISHED_RUN_CLEANUP_CAP_SECONDS = 600.0
_CANCEL_STATUS_READ_TIMEOUT_SECONDS = 2.0


async def _only_cleanup_left(run: WorkflowRun, organization_id: str, any_outcome_label: str | None) -> bool:
    """Whether the run can take no further action, so its task has only cleanup and the webhook left.

    ``canceled`` never qualifies: another party can write it while the run's task still drives the browser. A failed
    run is final before its any-outcome block sets it running again, so it qualifies only once that block has ended.
    """
    if not WorkflowRunStatus(run.status).is_final_excluding_canceled():
        return False
    if any_outcome_label is None or run.status == WorkflowRunStatus.completed:
        return True
    try:
        rows = await app.DATABASE.observer.get_workflow_run_blocks(
            workflow_run_id=run.workflow_run_id, organization_id=organization_id
        )
    except Exception:
        LOG.warning("Any-outcome block read failed", workflow_run_id=run.workflow_run_id, exc_info=True)
        return False
    return any(row.label == any_outcome_label and row.status in _TERMINAL_BLOCK_STATUSES for row in rows)


async def _finish_run_cleanup(run_task: asyncio.Task, workflow_run_id: str) -> None:
    done, _ = await asyncio.wait((run_task,), timeout=_FINISHED_RUN_CLEANUP_CAP_SECONDS)
    if not done:
        LOG.warning("Cancelling a finished run's cleanup at its time cap", workflow_run_id=workflow_run_id)
        run_task.cancel()
    elif not run_task.cancelled() and (error := run_task.exception()) is not None:
        LOG.warning("A finished run's cleanup failed", workflow_run_id=workflow_run_id, exc_info=error)


def _let_run_cleanup_finish(run_task: asyncio.Task, workflow_run_id: str) -> None:
    detached_task = asyncio.create_task(_finish_run_cleanup(run_task, workflow_run_id))
    _DETACHED_CLEANUP_TASKS.add(detached_task)
    detached_task.add_done_callback(_DETACHED_CLEANUP_TASKS.discard)
    detached_task.add_done_callback(_log_detached_cleanup_failure)


async def _cancel_run_task_if_not_final(
    run_task: asyncio.Task,
    workflow_run_id: str,
    organization_id: str,
    any_outcome_label: str | None,
) -> None:
    """Cancel ``run_task`` and reconcile the workflow run row to a terminal
    state, unless only its cleanup is left: that finishes in the background.

    ``run_task.cancel()`` is synchronous — it just flips the cancel flag. We
    then wait briefly for ``execute_workflow``'s outer ``finally`` to drain
    its shielded ``_finalize_workflow_run_status`` call, which restores the
    real terminal status (``failed``/``terminated``/``timed_out``) even when
    we cancel mid-flight. After that we issue a conditional DB cancel that
    is a no-op when the row is already terminal — so a run whose finally
    block produced a proper terminal status keeps it, and a run that truly
    never finalized (e.g. cancel landed before block execution captured a
    ``pre_finally_status``) lands as ``canceled``. All awaits are
    exception-contained so teardown of the enclosing tool task doesn't
    surface a secondary error over the original cancellation.
    """
    only_cleanup_left = False
    try:
        # Bounded so a slow database cannot hold back a Stop.
        async with asyncio.timeout(_CANCEL_STATUS_READ_TIMEOUT_SECONDS):
            run = await _safe_read_workflow_run(workflow_run_id, organization_id, context="cancel")
            only_cleanup_left = run is not None and await _only_cleanup_left(run, organization_id, any_outcome_label)
    except TimeoutError:
        LOG.warning("Run status read timed out before a cancel", workflow_run_id=workflow_run_id)
    if only_cleanup_left:
        _let_run_cleanup_finish(run_task, workflow_run_id)
        return
    run_task.cancel()
    try:
        # Shield run_task so OUR wait timeout does not send another cancel
        # through to it — the cancel we want is already pending.
        await asyncio.wait_for(asyncio.shield(run_task), timeout=5.0)
    except (TimeoutError, asyncio.CancelledError):
        pass
    except Exception:
        LOG.warning(
            "Run task raised during cancellation grace window",
            workflow_run_id=workflow_run_id,
            exc_info=True,
        )
    try:
        await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled_if_not_final(
            workflow_run_id=workflow_run_id,
        )
    except Exception:
        LOG.warning(
            "Conditional cancel write failed",
            workflow_run_id=workflow_run_id,
            exc_info=True,
        )
    # A task that outlived the wait may have swallowed the first cancel.
    run_task.cancel()


async def _cooperative_cancel_dispatched_run(workflow_run_id: str) -> None:
    """Best-effort cooperative cancel of a worker-dispatched copilot run.

    The run executes on the worker (Temporal), so there is no in-process ``run_task`` to
    cancel/drain. We flip the DB status to ``canceled`` (a no-op when already terminal) so the
    worker stops at the next step boundary. Unlike the inline path's 5s task drain this is
    cooperative-first; a true Temporal ``workflow_handle.cancel()`` is a follow-up.
    """
    try:
        await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled_if_not_final(
            workflow_run_id=workflow_run_id,
        )
    except Exception:
        LOG.warning(
            "Cooperative cancel of dispatched ember run failed",
            workflow_run_id=workflow_run_id,
            exc_info=True,
        )


async def _delete_dispatch_draft(workflow_id: str, organization_id: str) -> None:
    """Best-effort soft-delete of the copilot dispatch version once the run is done.

    Test versions are excluded from saved-workflow resolution while still addressable by exact
    ID. Terminal cleanup retires the version after its executor has finished; a cleanup failure
    does not expose the proposal as the saved version and must never fail the run.
    """
    try:
        await app.DATABASE.workflows.soft_delete_workflow_by_id(
            workflow_id=workflow_id,
            organization_id=organization_id,
        )
    except Exception:
        LOG.warning(
            "Failed to soft-delete ember dispatch draft",
            workflow_id=workflow_id,
            organization_id=organization_id,
            exc_info=True,
        )


async def _delete_dispatch_draft_if_run_final(workflow_id: str, workflow_run_id: str, organization_id: str) -> None:
    """Soft-delete the dispatch draft, but only once the run is in a final state.

    The worker resolves the pinned draft via get_workflow(run.workflow_id) when it picks the run
    up. Deleting the draft while the run is still non-final — e.g. an unexpected exception bubbles
    out of the poll loop before the worker loads it — would make that resolution 404 with
    WorkflowNotFound. A non-final exit leaves the draft in place rather than racing the worker.
    """
    run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    if run is None or not run.status.is_final():
        LOG.info(
            "Skipping ember dispatch draft delete; run is not final yet",
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            status=run.status if run else None,
        )
        return
    await _delete_dispatch_draft(workflow_id, organization_id)


async def _retire_snapshot_after_execution(
    run_task: asyncio.Task,
    workflow_id: str | None,
    workflow_run_id: str,
    organization_id: str,
    *,
    ctx: EmberContext,
    execution: _RunExecution,
    run: WorkflowRun,
    seeded_only_labels: frozenset[str],
) -> None:
    try:
        await asyncio.shield(run_task)
    finally:
        try:
            rows = await _chronological_run_block_rows(workflow_run_id, organization_id)
            await _observe_completed_run_outputs(ctx, execution, run, rows, seeded_only_labels)
        finally:
            if workflow_id is not None:
                await _delete_dispatch_draft_if_run_final(workflow_id, workflow_run_id, organization_id)


def _log_detached_cleanup_failure(task: asyncio.Task) -> None:
    exc = task.exception() if task.done() and not task.cancelled() else None
    if exc is not None:
        LOG.warning("Detached cleanup task failed", exc_info=exc)


def resolve_ember_run_lane(*, rollout_dispatches: bool, inline_opt_in: bool) -> tuple[bool, bool]:
    """Return (dispatch_to_worker, allow_inline_code_execution) for one copilot test run.

    The rollout decides where a run *may* execute; an explicit inline opt-in decides where this one
    does. Honouring the opt-in under an enrolled runner is what lets a developer stack exercise a
    workflow whose target is host-local, which the runner's egress guard refuses. Open source always
    opts in, having no sandbox; a cloud image opts in only from a developer checkout.
    """
    if inline_opt_in:
        return False, True
    return rollout_dispatches, False


def _ember_sandbox_unavailable_result(*, organization_id: str, workflow_permanent_id: str) -> dict[str, Any]:
    # No repair can make the sandbox reachable, so the result carries
    # UNRECOVERABLE_TOOL_ERROR to reach the contract's STOP lane. Without it the
    # refusal classifies as a generic FAILED_RUN and the enforcement loop nudges
    # the model to retry a run that never started.
    # The single choke point every "sandbox unavailable" return goes through, so the
    # org/workflow refusal rate is measurable regardless of which caller refused.
    LOG.info(
        "Ember block run refused: sandboxed worker unavailable",
        organization_id=organization_id,
        workflow_permanent_id=workflow_permanent_id,
    )
    return {
        "ok": False,
        "error": EMBER_SANDBOX_UNAVAILABLE_ERROR,
        "data": {
            "workflow_run_id": None,
            "overall_status": "failed",
            "failure_reason": EMBER_SANDBOX_UNAVAILABLE_ERROR,
            "blocks": [],
            "failure_categories": [
                {
                    "category": "UNRECOVERABLE_TOOL_ERROR",
                    "confidence_float": 1.0,
                    "reasoning": "Sandboxed execution was unavailable; no workflow run was created.",
                }
            ],
        },
    }


async def _chronological_run_block_rows(workflow_run_id: str, organization_id: str) -> list[WorkflowRunBlock]:
    """The run's block rows oldest-first. The repository orders them newest-first, and every
    projection below reads them chronologically: a bound that keeps the end of the list has to keep
    the newest and failing block, not the oldest one."""
    rows = await app.DATABASE.observer.get_workflow_run_blocks(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    return [_without_output_only_label_output(row) for row in reversed(rows)]


def _without_output_only_label_output(row: WorkflowRunBlock) -> WorkflowRunBlock:
    output = without_output_only_labels(row.output)
    return row if output is row.output else row.model_copy(update={"output": output})


def _reconcile_narrative_block_attempts(ctx: EmberContext, blocks: list[WorkflowRunBlock]) -> None:
    iteration = ctx.narrator_state.current_iteration if ctx.narrator_state is not None else 0
    for block in blocks:
        if not block.workflow_run_block_id or not block.label or not block.status:
            continue
        observed = ctx.narrative_block_attempts.get(block.workflow_run_block_id)
        observed_span = (
            (observed["startedAt"], observed["endedAt"])
            if observed is not None and observed["startedAt"] and observed["endedAt"]
            else None
        )
        terminal = block.status in _TERMINAL_BLOCK_STATUSES
        started_at = block.created_at.isoformat()
        # modified_at also moves on writes after completion (the async block description and its LLM cost),
        # so it is never used as an end; only a task's measured duration is.
        ended_at = (
            (block.created_at + timedelta(seconds=block.duration)).isoformat()
            if terminal and block.duration is not None
            else None
        )
        attempt = upsert_narrative_block_attempt(
            ctx.narrative_block_attempts,
            workflow_run_block_id=block.workflow_run_block_id,
            workflow_run_id=block.workflow_run_id,
            parent_workflow_run_block_id=block.parent_workflow_run_block_id,
            label=block.label,
            block_type=block.block_type.value,
            status=block.status,
            iteration=iteration,
            started_at=started_at,
            ended_at=ended_at,
            failure_code=block_failure_code(block.status, block.error_codes, block.block_type.value),
        )
        # Both ends of an elapsed must share one source: keep the pair the live poll observed, which is
        # what the user watched, and otherwise take both ends from the row.
        if terminal and observed_span is not None:
            attempt["startedAt"], attempt["endedAt"] = observed_span
        else:
            attempt["startedAt"], attempt["endedAt"] = started_at, ended_at


# Playwright 1.46 writes `  -   fill("…")`; 1.58 indents it and may prefix a repeat count, `    2 × fill("…")`.
# Either echoes the typed text raw, newlines included, so no line can be shown to end it. After an echo only whole
# lines matching a message Playwright's dom.js logs (same in 1.46 and 1.58) are kept, with their numbers masked.
_TYPED_INPUT_ECHO = re.compile(r'^\s*(?:-\s*)?(?:\d+ × )?(?:elementHandle\.)?(?:fill|type)\("')
_PLAYWRIGHT_ACTION = r"(?:click|dblclick|hover|tap|fill|select option|scroll into view)"
_CALL_LOG_STEP = re.compile(
    r"^\s*(?:-\s*)?(?:\d+ × )?(?:"
    rf"(?:attempting|retrying|performing) {_PLAYWRIGHT_ACTION} action(?: \(trial run\))?(?:, attempt #\d+)?"
    rf"|(?:trial )?{_PLAYWRIGHT_ACTION} action done|forcing action|waiting \d+ms|done scrolling"
    r"|scrolling into view if needed"
    r"|waiting for element to be (?:visible, enabled and (?:editable|stable)|visible and (?:stable|enabled)"
    r"|stable|visible)"
    r"|element is (?:not (?:visible|enabled|editable|stable|attached)|visible, enabled and stable"
    r"|visible and stable|outside of the viewport)"
    r"|waiting for scheduled navigations to finish|navigations have finished"
    r")\s*$"
)
# An element preview cuts a long attribute with "…" and no closing quote.
_VALUE_ATTRIBUTE = re.compile(r'\svalue="[^"\n]*"?')


def _without_typed_input(text: str) -> str:
    """Playwright's call log echoes the text a fill or type call entered, and its element previews carry an input's
    value. Persistence masks only registered secrets and parameters, not a value the block obtained at runtime."""
    kept: list[str] = []
    after_echo = False
    for line in text.split("\n"):
        if _TYPED_INPUT_ECHO.match(line):
            after_echo = True
        elif not after_echo:
            kept.append(line)
        elif _CALL_LOG_STEP.match(line):
            kept.append(re.sub(r"\d+", "N", line))
    return _VALUE_ATTRIBUTE.sub(' value="[omitted]"', "\n".join(kept))


def _screened_failure_output(output: Any) -> Any:
    """A failed or terminated block's output repeats its failure text as ``failure_reason``, each error's
    ``reasoning`` and ``code_failure``."""
    if not isinstance(output, dict) or output.get("status") not in (
        BlockStatus.failed.value,
        BlockStatus.terminated.value,
    ):
        return output
    screened = dict(output)
    if isinstance(screened.get("failure_reason"), str):
        screened["failure_reason"] = _without_typed_input(screened["failure_reason"])
    if isinstance(screened.get("errors"), list):
        screened["errors"] = [
            {**error, "reasoning": _without_typed_input(error["reasoning"])}
            if isinstance(error, dict) and isinstance(error.get("reasoning"), str)
            else error
            for error in screened["errors"]
        ]
    if isinstance(screened.get("code_failure"), dict):
        # diagnostic=True is explicit because the TOTP screen recognizes diagnostics by key name and does not list these.
        screened["code_failure"] = {
            key: redact_totp_runtime_values(_without_typed_input(value), diagnostic=True)
            if key in ("message", "source_line") and isinstance(value, str)
            else value
            for key, value in screened["code_failure"].items()
        }
    return screened


# An apostrophe is legal in a URL, credentials included; Playwright quotes the URLs it logs with double quotes.
_RECORDED_URL = re.compile(r"https?://[^\s\"<>]+")


def _screened_recorded_url_text(match: re.Match[str]) -> str:
    url, _ = screened_recorded_url(match.group())
    return url or "[URL withheld]"


def _screened_recorded_failure(response: str) -> str:
    """Playwright repeats a navigation's whole target URL, credentials and query included, so each URL gets the
    recorded-URL screen."""
    text = _RECORDED_URL.sub(_screened_recorded_url_text, _without_typed_input(response))
    return redact_raw_secrets_for_prompt(text)[:RECORDED_FAILURE_RESPONSE_MAX_CHARS]


async def _attach_action_traces(
    blocks: list[WorkflowRunBlock],
    results: list[dict[str, Any]],
    organization_id: str,
    *,
    include_completed: bool = False,
) -> dict[str, list[Action]]:
    """Fetch compact retained actions for failed blocks, or every block in the just-finished run."""
    task_ids = [
        block.task_id
        for block, result in zip(blocks, results)
        if block.task_id and (include_completed or result.get("status") in _FAILED_BLOCK_STATUSES)
    ]
    if not task_ids:
        return {}

    try:
        rows = await app.DATABASE.tasks.get_recent_actions_for_tasks(
            task_ids=task_ids,
            organization_id=organization_id,
            per_task_limit=ACTION_TRACE_PER_TASK_LIMIT,
        )
    except Exception:
        if not include_completed:
            raise
        LOG.warning(
            "Failed to load optional completed-run action observations",
            organization_id=organization_id,
            task_count=len(task_ids),
            exc_info=True,
        )
        return {}

    actions_by_task: dict[str, list[Action]] = defaultdict(list)
    for row in rows:
        if row.task_id is not None:
            actions_by_task[row.task_id].append(row)

    for block, block_result in zip(blocks, results):
        task_id = block.task_id
        if not task_id or (not include_completed and block_result.get("status") not in _FAILED_BLOCK_STATUSES):
            continue
        task_actions = actions_by_task.get(task_id, [])
        newest_step_id = next(
            (step_id for action in task_actions if isinstance(step_id := action.step_id, str) and step_id),
            None,
        )
        if newest_step_id is not None:
            block_result["step_id"] = newest_step_id
        action_trace = []
        for action in task_actions:
            entry: dict[str, str | int | bool | dict[str, str | None] | None] = {
                "action": action.action_type,
                "status": action.status,
                "reasoning": redact_totp_runtime_values(action.reasoning)[:150] if action.reasoning else None,
                "element": action.element_id,
            }
            output = action.output
            receipt = (
                solver_receipt(output.get("challenge"))
                if action.action_type == ActionType.SOLVE_CAPTCHA and isinstance(output, dict)
                else None
            )
            if receipt is not None:
                entry["challenge"] = receipt.model_dump(mode="json")
            solver_boolean = action.response.strip().lower() if isinstance(action.response, str) else None
            if (
                action.action_type == ActionType.SOLVE_CAPTCHA
                and action.status == ActionStatus.completed
                and solver_boolean in {"true", "false"}
            ):
                # The recorder writes this builtin's own boolean return, so it is the solver's verdict
                # rather than user data, unlike the typed-in values personalize_action writes here.
                entry["solver_cleared"] = solver_boolean == "true"
            code_line = output.get("code_line") if isinstance(output, dict) else None
            if action.status == ActionStatus.failed and type(code_line) is int:
                # code_line is the code-block recorder's stamp. Gating on it keeps this to the
                # recorder's own rows: personalize_action writes the typed-in field value to
                # response, which is user data and must not reach the packet.
                entry["code_line"] = code_line
                if action.response:
                    entry["response"] = _screened_recorded_failure(action.response)
            action_trace.append(entry)
        block_result["action_trace"] = action_trace
    return actions_by_task


_AI_FALLBACK_FIRED_STATUSES = frozenset(
    {HealStatus.fired_completed, HealStatus.fired_failed, HealStatus.fired_unverified}
)


_AI_FALLBACK_PACKET_MAX_BLOCKS = 12


def _packet_ai_fallback_blocks(blocks: Sequence[Any]) -> list[BuildTestPacketAiFallbackBlock] | None:
    facts = [
        BuildTestPacketAiFallbackBlock(block_label=_packet_string(block.get("label")), **block["ai_fallback"])
        for block in blocks
        if isinstance(block, Mapping) and isinstance(block.get("ai_fallback"), Mapping)
    ]
    return facts or None


def _code_failure_text(task_actions: Sequence[Action]) -> str | None:
    # The code's error is the last failed row stamped with an integer code_line: the secure runner's synthetic row,
    # or the failed page call in-process. As in the action trace, other rows can hold a typed-in value.
    failure_rows = [
        action
        for action in task_actions
        if action.status == ActionStatus.failed
        and isinstance(action.output, dict)
        and type(action.output.get("code_line")) is int
    ]
    if not failure_rows:
        return None
    response = max(failure_rows, key=lambda action: action.action_order or 0).response
    return _screened_recorded_failure(response) if response else None


async def _attach_ai_fallback_facts(
    blocks: list[WorkflowRunBlock],
    results: list[dict[str, Any]],
    actions_by_task: Mapping[str, list[Action]],
    *,
    workflow_run_id: str,
    organization_id: str,
) -> None:
    # A code block's only child row is the AI fallback's recovery row.
    code_block_labels = {
        block.workflow_run_block_id: block.label for block in blocks if block.block_type == BlockType.CODE
    }
    results_by_block_id = {block.workflow_run_block_id: result for block, result in zip(blocks, results)}
    for block, result in zip(blocks, results):
        if parent_label := code_block_labels.get(block.parent_workflow_run_block_id or ""):
            result["parent_block_label"] = parent_label
    try:
        episodes = await app.DATABASE.self_heal.get_heal_episodes_for_run(
            organization_id=organization_id, workflow_run_id=workflow_run_id
        )
    except Exception:
        LOG.warning(
            "Failed to read AI fallback episodes for run results", workflow_run_id=workflow_run_id, exc_info=True
        )
        for block_id in code_block_labels:
            results_by_block_id[block_id]["ai_fallback_unread"] = True
        return
    fired: dict[str, HealEpisodeDetail] = {}
    for episode in episodes:
        if episode.status not in _AI_FALLBACK_FIRED_STATUSES:
            continue
        try:
            fired[episode.workflow_run_block_id] = build_heal_episode_detail(episode)
        except Exception:
            LOG.warning(
                "Skipping an AI fallback episode that could not be read",
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=episode.workflow_run_block_id,
                exc_info=True,
            )
            if (unread := results_by_block_id.get(episode.workflow_run_block_id)) is not None:
                unread["ai_fallback_unread"] = True
    for block, result in zip(blocks, results):
        detail = fired.get(block.workflow_run_block_id)
        if detail is None:
            continue
        result["ai_fallback"] = BuildTestPacketAiFallbackBlock(
            status=detail.status.value,
            task_id=detail.escalation_task_id,
            failing_line=detail.failing_line,
            failure_text=_code_failure_text(actions_by_task.get(block.task_id or "", [])),
            recovery_failure_text=(
                detail.sanitized_failure_message[:RECORDED_FAILURE_RESPONSE_MAX_CHARS]
                if detail.status == HealStatus.fired_failed and detail.sanitized_failure_message
                else None
            ),
        ).model_dump(mode="json", exclude_none=True)


async def _attach_page_loading_facts(
    blocks: list[WorkflowRunBlock], results: list[dict[str, Any]], organization_id: str, *, withhold_urls: bool
) -> None:
    """Say on a code block's row that its code went on while the page was still loading: the block completes, and an
    answer like "nothing found" would look final."""
    task_ids = [block.task_id for block in blocks if block.task_id and block.block_type == BlockType.CODE]
    if not task_ids:
        return
    try:
        steps = await app.DATABASE.tasks.get_steps_by_task_ids(task_ids, organization_id)
    except Exception:
        LOG.warning("Failed to read page loading facts for run results", organization_id=organization_id, exc_info=True)
        return
    facts_by_task = {
        step.task_id: step.output.page_still_loading for step in steps if step.output and step.output.page_still_loading
    }
    for block, result in zip(blocks, results):
        if fact := facts_by_task.get(block.task_id or ""):
            requests = [] if withhold_urls else fact.requests
            asked = ", ".join(url for request in requests if (url := screened_recorded_url(request)[0]))
            reason = f"no answer yet from {asked}" if asked else "one of its requests had no answer yet"
            result["page_still_loading"] = f"The page was still loading after {fact.seconds:g} seconds: {reason}."


def _recorded_run_block_result(block: WorkflowRunBlock) -> dict[str, Any]:
    """Project one persisted run-block row without dropping its machine identity."""
    result: dict[str, Any] = {
        "label": block.label,
        "block_type": block.block_type.name,
        "status": block.status,
    }
    result["workflow_run_block_id"] = block.workflow_run_block_id
    if block.parent_workflow_run_block_id:
        result["parent_workflow_run_block_id"] = block.parent_workflow_run_block_id
    if block.task_id:
        result["task_id"] = block.task_id
    if block.failure_reason:
        result["failure_reason"] = redact_totp_runtime_values(_without_typed_input(block.failure_reason))
    if block.error_codes:
        result["error_codes"] = list(block.error_codes)
    # The persisted row owns null too. Keeping the key distinguishes an explicit null from an
    # older result that carried no block-output fact at all.
    result["output"] = redact_totp_runtime_values(_screened_failure_output(block.output))
    return result


async def _fetch_last_screenshot_b64(task_id: str, organization_id: str) -> str | None:
    try:
        artifacts = await app.DATABASE.artifacts.get_artifacts_for_task_v2(
            task_v2_id=task_id,
            organization_id=organization_id,
            artifact_types=[ArtifactType.SCREENSHOT_LLM],
        )
        if not artifacts:
            return None
        # The last artifact is the one captured closest to the failure.
        artifact_bytes = await app.ARTIFACT_MANAGER.retrieve_artifact(artifacts[-1])
        if not artifact_bytes:
            return None
        return base64.b64encode(artifact_bytes).decode("utf-8")
    except Exception:
        LOG.debug("Failed to fetch screenshot for failed block", task_id=task_id, exc_info=True)
        return None


async def _fetch_run_block_screenshot_b64(workflow_run_block_id: str, organization_id: str) -> str | None:
    try:
        artifact = await app.DATABASE.artifacts.get_artifact_by_entity_id(
            artifact_type=ArtifactType.SCREENSHOT_LLM,
            organization_id=organization_id,
            workflow_run_block_id=workflow_run_block_id,
        )
        if not artifact:
            return None
        artifact_bytes = await app.ARTIFACT_MANAGER.retrieve_artifact(artifact)
        if not artifact_bytes:
            return None
        return base64.b64encode(artifact_bytes).decode("utf-8")
    except Exception:
        # Warn, not debug: this is the only thing standing between a captured at-failure frame and
        # the repair loop, and at debug level a persistent retrieval failure is invisible in production.
        LOG.warning(
            "Failed to fetch run-block screenshot for failed block",
            workflow_run_block_id=workflow_run_block_id,
            exc_info=True,
        )
        return None


async def _fetch_failed_block_screenshot_b64(block: Any, organization_id: str) -> str | None:
    """Resolve a failed block's at-failure screenshot.

    Code blocks persist theirs on the workflow_run_block, so read that first. The task_v2
    lookup filters on observer_cruise_id — it can never match a code block — and is kept only
    so runs whose screenshots resolved through it before keep resolving.
    """
    if block.workflow_run_block_id:
        b64 = await _fetch_run_block_screenshot_b64(block.workflow_run_block_id, organization_id)
        if b64 is not None:
            return b64
    if block.task_id:
        return await _fetch_last_screenshot_b64(block.task_id, organization_id)
    return None


async def _attach_failed_block_screenshots(
    blocks: list,
    results: list[dict[str, Any]],
    organization_id: str,
) -> None:
    """Attach the at-failure screenshot and final URL to every failed block that has them."""
    failed = [
        (block, block_result)
        for block, block_result in zip(blocks, results)
        if block_result.get("status") in _FAILED_BLOCK_STATUSES
    ]
    if not failed:
        return

    screenshots = await asyncio.gather(
        *(_fetch_failed_block_screenshot_b64(block, organization_id) for block, _ in failed),
    )
    keeps_screenshots = app.AGENT_FUNCTION.may_record_runs(organization_id)
    for (block, block_result), b64 in zip(failed, screenshots):
        if b64 is not None:
            block_result["screenshot_b64"] = b64
        if block.final_url:
            block_result["final_url"] = block.final_url
        if b64 is None and not keeps_screenshots:
            block_result["at_failure_evidence"] = SCREENSHOTS_NOT_KEPT
        elif b64 is None and not block.final_url:
            # "not available" rather than "not persisted": a retrieval failure leaves the same empty
            # hand as a block that never captured anything, and asserting the stronger claim told the
            # model the page was unobservable when its frame was sitting in the artifact store.
            block_result["at_failure_evidence"] = "No at-failure screenshot or final URL is available for this block."
        if b64 is not None or block.final_url:
            LOG.info(
                "Attached at-failure evidence to failed block",
                workflow_run_block_id=block.workflow_run_block_id,
                block_type=block_result.get("block_type"),
                has_screenshot=b64 is not None,
                final_url=block.final_url,
            )


def _resolve_run_screenshot_b64(
    *,
    live_capture: str | None,
    results: list[dict[str, Any]],
    run_ok: bool,
) -> str | None:
    """Pick the screenshot the model sees for this run.

    Only data.screenshot_base64 becomes a model-visible image, and the live capture that fills
    it is skipped on dispatched runs — so a failed run falls back to its newest failed block's
    at-failure screenshot, the same row the failure is attributed to. A successful run never
    promotes one: a healed or continue_on_failure block must not put a failure image in front
    of the model.
    """
    if live_capture is not None:
        return live_capture
    if run_ok:
        return None
    failed = newest_failed_block(results)
    screenshot = failed.get("screenshot_b64") if failed is not None else None
    return screenshot if isinstance(screenshot, str) else None


def _untaken_branch_labels(
    definition: WorkflowDefinition, rows: list[WorkflowRunBlock], planned_labels: list[str]
) -> dict[str, str]:
    """Planned blocks with no row that sit only behind a branch a conditional in this run completed without taking,
    each mapped to that conditional."""
    finally_label = definition.finally_block_label
    blocks = [block for block in definition.blocks if block.label != finally_label]
    label_to_block: dict[str, BlockTypeVar] = {block.label: block for block in blocks}
    # The engine drops edges into the finally block before resolving merge points, so a branch block aimed there
    # continues at the merge point.
    default_next_map = {
        block.label: None if block.next_block_label == finally_label else block.next_block_label for block in blocks
    }
    resolve_conditional_merge_edges(blocks, label_to_block, default_next_map)
    labels_with_rows = {row.label for row in rows}
    untaken: dict[str, str] = {}
    for row in rows:
        conditional = label_to_block.get(row.label or "")
        if row.status != BlockStatus.completed.value or not isinstance(conditional, ConditionalBlock):
            continue
        # A branch with no target, or aimed at the finally block, continues at the merge point, as the engine runs it.
        taken = row.executed_branch_next_block
        if taken not in label_to_block:
            taken = default_next_map.get(conditional.label)
        for label in labels_only_on_untaken_branches(conditional, taken, label_to_block, default_next_map):
            if label in planned_labels and label not in labels_with_rows:
                untaken[label] = conditional.label
    return untaken


def _block_duration_seconds(block: WorkflowRunBlock) -> int:
    # The row's duration field times only its linked task, which for some block types is not the whole block.
    return round((block.modified_at - block.created_at).total_seconds())


async def _recorded_watchdog_block_receipts(
    workflow_run_id: str, organization_id: str
) -> tuple[list[WorkflowRunBlock], list[dict[str, Any]]]:
    try:
        blocks = await _chronological_run_block_rows(workflow_run_id, organization_id)
    except Exception:
        LOG.debug("Failed to load block receipts after watchdog exit", workflow_run_id=workflow_run_id, exc_info=True)
        return [], []
    # The same projection a normal run's receipts get: a block that failed before the watchdog exit
    # failed for a reason, and dropping it here left that failure with no identity to repair.
    recorded = [block for block in blocks if block.status]
    results = [
        {**_recorded_run_block_result(block), "duration_seconds": _block_duration_seconds(block)} for block in recorded
    ]
    await _attach_action_traces(recorded, results, organization_id, include_completed=True)
    return recorded, results


async def recorded_open_step_runs(ctx: EmberContext) -> list[RecordedRunState]:
    """Each run started in the step the turn stopped waiting for, as its record reads now."""
    runs: list[RecordedRunState] = []
    for workflow_run_id in ctx.open_step_run_ids:
        run = await _safe_read_workflow_run(workflow_run_id, ctx.organization_id, context="budget-expiry-reply")
        try:
            rows = await _chronological_run_block_rows(workflow_run_id, ctx.organization_id)
        except Exception:
            LOG.warning(
                "Failed to read the blocks of an unreported run", workflow_run_id=workflow_run_id, exc_info=True
            )
            rows = []
        blocks = [
            RecordedBlockState(
                label=row.label,
                status=row.status,
                failure_reason=_without_typed_input(row.failure_reason) if row.failure_reason else None,
            )
            for row in rows
            if row.label and row.status
        ]
        shown = blocks[-RUN_RESULTS_PAGE_ROWS:]
        state = RecordedRunState(
            workflow_run_id=workflow_run_id,
            status=str(run.status) if run is not None else None,
            failure_reason=_without_typed_input(run.failure_reason) if run is not None and run.failure_reason else None,
            blocks=shown,
            earlier_blocks_not_shown=len(blocks) - len(shown),
            left_running=ctx.budget_expiry_state.hard_backstop_reached
            and workflow_run_id in ctx.budget_expiry_state.leavable_run_ids,
            verification_code_wait_last_reported=await read_code_wait_inbox_facts(ctx.organization_id, workflow_run_id),
        )
        # The same scrub a run tool's own result gets before the model reads it.
        runs.append(
            RecordedRunState.model_validate(
                redact_totp_runtime_values(scrub_secrets_from_structure(ctx, state.model_dump()))
            )
        )
    return runs


def _forget_browser_position(ctx: EmberContext) -> None:
    """Drop the claim about where the browser stopped, keeping the verified prefix itself."""
    ctx.verified_prefix_block_end_urls = {}
    ctx.verified_prefix_block_end_session_id = None
    ctx.verified_prefix_terminal_label = None


def _forget_interim_run_start(ctx: EmberContext, workflow_run_id: str) -> None:
    """Drop the run-start record when submission unwound, so no terminal reports a run that never ran."""
    outcomes = ctx.run_outcome_trace
    outcomes[:] = [
        outcome
        for outcome in outcomes
        if not (is_interim_run_outcome(outcome) and outcome.workflow_run_id == workflow_run_id)
    ]
    ctx.open_step_run_ids[:] = [run_id for run_id in ctx.open_step_run_ids if run_id != workflow_run_id]


def _block_end_urls_by_label(run_block_rows: list[WorkflowRunBlock]) -> dict[str, str]:
    """Page each labelled block ended on, chronologically, from worker-persisted run rows.

    A loop body reuses one label across iterations, and re-assigning a dict key keeps its original
    position, so the label is re-inserted to keep the map ordered by when each value was recorded."""
    end_urls: dict[str, str] = {}
    for block in run_block_rows:
        final_url = _valid_runtime_anchor_url(block.final_url)
        if block.label and final_url is not None:
            end_urls.pop(block.label, None)
            end_urls[block.label] = final_url
    return end_urls


async def _resolve_post_run_page_info(
    ctx: EmberContext,
    *,
    run_block_rows: list[WorkflowRunBlock],
    dispatch_to_worker: bool,
    run_session_id: str | None,
    on_desktop_machine: bool = False,
) -> tuple[str, str, str | None]:
    # A machine run's page is on the machine, which only the run's rows describe.
    if dispatch_to_worker or on_desktop_machine:
        dispatched_end_url = _dispatched_end_url(run_block_rows)
        return dispatched_end_url or "", "", dispatched_end_url
    current_url, page_title = await _fallback_page_info(ctx, session_id_override=run_session_id)
    return current_url, page_title, None


NO_PERSISTED_END_URL = "No worker-persisted final URL exists for this run; the page it ended on is unknown."

_ACTION_OBSERVATION_BUDGET = 6


def _reportable_end_url(url: str) -> str | None:
    """The form of a recorded end URL the model may be shown, or None when the shared recorded-URL
    screen withholds it whole."""
    return screened_recorded_url(url)[0]


def _dispatched_end_url(run_block_rows: list[WorkflowRunBlock]) -> str | None:
    """Page the run ended on, read from the terminal worker-persisted row because the session is worker-owned.

    Only the terminal row counts: an earlier block's URL is a different page, and reporting it would
    answer "where did the run end" with a page the run left.
    """
    if not run_block_rows:
        return None
    final_url = _valid_runtime_anchor_url(run_block_rows[-1].final_url)
    return None if final_url is None else _reportable_end_url(final_url)


def _model_visible_block_end_urls(
    run_block_rows: list[WorkflowRunBlock],
    notices: list[str] | None = None,
) -> dict[str, str]:
    """Screen the per-block end URLs the way the terminal one is screened before the model sees them;
    ``_block_end_urls_by_label`` stays unscreened because frontier anchoring needs the URL byte-exact."""
    screened: dict[str, str] = {}
    refused: list[tuple[str, str | None]] = []
    reduced: list[tuple[str, str | None]] = []
    for label, url in _block_end_urls_by_label(run_block_rows).items():
        reportable, reason = screened_recorded_url(url)
        if reportable is None:
            refused.append((label, reason))
            continue
        if reason is not None:
            reduced.append((label, reason))
        screened[label] = reportable
    if notices is not None and refused:
        append_omission_notice(
            notices,
            f"observed_block_end_urls omitted block(s): {labelled_url_screen_reasons(refused)}.",
        )
        if not screened:
            append_omission_notice(notices, OBSERVED_BLOCK_END_URLS_UNREPORTABLE)
    if notices is not None and reduced:
        append_omission_notice(
            notices,
            f"observed_block_end_urls reduced block(s) to their path: {labelled_url_screen_reasons(reduced)}.",
        )
    return screened


def _attach_block_fact_projection(
    data: dict[str, Any],
    run_block_rows: list[WorkflowRunBlock],
    per_block_action_observations: dict[str, list[str]],
    *,
    unreported_predecessor_labels: list[str],
    withhold_end_urls: bool = False,
) -> None:
    """Every run outcome carries the per-block page facts, so a failure exit that skips them reads
    downstream as a run that recorded nothing rather than one whose facts were dropped."""
    notices: list[str] = []
    observed_block_end_urls = {} if withhold_end_urls else _model_visible_block_end_urls(run_block_rows, notices)
    if observed_block_end_urls:
        data["observed_block_end_urls"] = observed_block_end_urls
    if withhold_end_urls:
        notices = [OBSERVED_BLOCK_END_URLS_WITHHELD]
    if unreported_predecessor_labels:
        append_omission_notice(
            notices,
            f"action_observations and per_block_action_observations omitted "
            f"{len(unreported_predecessor_labels)} predecessor block(s) at the "
            f"{_ACTION_OBSERVATION_BUDGET}-observation run budget: "
            f"{labelled_block_names(unreported_predecessor_labels)}.",
        )
    if notices:
        data["block_fact_omission_notices"] = notices
    if per_block_action_observations:
        data["per_block_action_observations"] = per_block_action_observations


def _failing_code_line(action_trace: Any) -> int | None:
    """The code-block recorder's line stamp on the newest failed action, if it recorded one."""
    if not isinstance(action_trace, list):
        return None
    for entry in action_trace:
        if not isinstance(entry, dict):
            continue
        code_line = entry.get("code_line")
        if type(code_line) is int:
            return code_line
    return None


def _summarize_action_trace(action_trace: list[dict[str, Any]] | None) -> list[str]:
    """Render the six newest action entries chronologically for the compact packet."""
    if not action_trace:
        return []
    summary: list[str] = []
    for entry in reversed(action_trace[:6]):
        if not isinstance(entry, dict):
            continue
        action = entry.get("action") or "?"
        status = entry.get("status") or ""
        element = entry.get("element")
        response = entry.get("response")
        code_line = entry.get("code_line")
        bits = [str(action)]
        if element:
            # A selector the block built from runtime page text is in no secret registry, the same
            # residual the response screen below exists for.
            bits.append(redact_raw_secrets_for_prompt(str(element)))
        if status:
            bits.append(str(status))
        if isinstance(response, str) and response:
            bits.append(f"response={response}")
        if type(code_line) is int:
            bits.append(f"code_line={code_line}")
        summary.append(" ".join(bits).strip())
    return summary


def _capture_solver_facts_and_strip_traces(results: list[dict[str, Any]]) -> SolverAttempt:
    """Read the solver rows, then drop per-block action_trace from the compact packet.

    The order is the point and is why these two steps share a function: after the pop nothing
    downstream can tell a run that called ``solve_captcha`` from one that never did, so a capture
    placed after it would silently report every run as unresolved. ``get_run_results`` remains the
    heavier inspection path for the traces themselves.
    """
    solver_facts: SolverFacts = solver_facts_from_traces(results)
    code_block_solver_facts: SolverFacts = solver_facts_from_traces(results, code_block_only=True)
    solver_attempt: SolverAttempt = {
        **solver_facts,
        "code_block": code_block_solver_facts,
    }
    receipt = governing_solver_receipt(results)
    if receipt is not None:
        solver_attempt["receipt"] = receipt.model_dump(mode="json")
    for entry in results:
        entry.pop("action_trace", None)
    return solver_attempt


def _result_current_url(result: Mapping[str, Any] | None) -> str | None:
    """The run's terminal URL, for modes that record no post-run composition evidence."""
    data = result.get("data") if isinstance(result, Mapping) else None
    url = data.get("current_url") if isinstance(data, dict) else None
    return str(url) if isinstance(url, str) and url.strip() else None


def _recorded_error_digest(response: str) -> str:
    """Playwright's call log repeats every retry's steps after a one-line header. Drop the repeats and lead with the
    steps stating why the action could not proceed, so the cause survives the per-observation cut."""
    header, _, call_log = response.partition("Call log:")
    steps = list(dict.fromkeys(step for line in call_log.splitlines() if (step := line.strip().lstrip("- ").strip())))
    causes = [
        step
        for step in steps
        if "intercepts pointer events" in step
        or "intercepted by another element" in step
        or step.startswith(("element is not ", "element is outside"))
    ]
    parts = [*causes, " ".join(header.split()), *(step for step in steps if step not in causes)]
    return "; ".join(part for part in parts if part)


def _action_observation(entry: Mapping[str, Any], *, block_continued: bool) -> str | None:
    raw_action = entry.get("action")
    raw_status = entry.get("status")
    if not isinstance(raw_action, str) or not isinstance(raw_status, str):
        return None
    try:
        action = ActionType(raw_action)
        status = ActionStatus(raw_status)
    except ValueError:
        return None
    observation = f"{action.value} {status.value}"
    code_line = entry.get("code_line")
    if type(code_line) is not int:
        return observation
    observation += f" code_line={code_line}"
    if status != ActionStatus.failed:
        return observation
    if block_continued:
        observation += " (block continued)"
    # Only the code-block recorder's own failed rows carry code_line and a response, already screened on attach.
    response = entry.get("response")
    if isinstance(response, str) and response:
        observation = f"{observation}: {_recorded_error_digest(response)}"
    return observation if len(observation) <= BLOCK_FACT_MAX_CHARS else observation[: BLOCK_FACT_MAX_CHARS - 3] + "..."


def _block_continued(block_result: Mapping[str, Any]) -> bool:
    """The block finished on its own code: completed, and not by an AI fallback taking over after the code raised."""
    return (
        block_result.get("status") == BlockStatus.completed.value
        and "ai_fallback" not in block_result
        and not block_result.get("ai_fallback_unread")
    )


def _recorded_code_failure(entry: Mapping[str, Any]) -> bool:
    return (
        entry.get("status") == ActionStatus.failed.value
        and type(entry.get("code_line")) is int
        and isinstance(entry.get("response"), str)
        and bool(entry["response"])
    )


class _ActionObservationSelection(NamedTuple):
    retained: list[tuple[int, str]]
    unreported_predecessor_indexes: list[int]


def _selected_action_observations(results: Sequence[Mapping[str, Any]]) -> _ActionObservationSelection:
    """Pick the retained action facts chronologically as (block index, observation) pairs, plus the
    predecessor blocks the budget left with no entry at all.
    Recorded code-block failures go first, then each newest unreported predecessor's terminal entry (entry 0 of its
    newest-first ``action_trace``), then the newest block fills the rest."""
    traces: list[list[Mapping[str, Any]]] = []
    for block_result in results:
        action_trace = block_result.get("action_trace")
        traces.append(
            [entry for entry in action_trace if isinstance(entry, Mapping)] if isinstance(action_trace, list) else []
        )

    newest_block_index = len(traces) - 1
    newest_trace = traces[newest_block_index] if traces else []
    # An older block's failures must not take every slot from a newest block that recorded none of its own.
    failure_budget = _ACTION_OBSERVATION_BUDGET - (
        1 if newest_trace and not any(_recorded_code_failure(entry) for entry in newest_trace) else 0
    )
    selected: set[tuple[int, int]] = set()
    # A program retrying one call in a loop records the same failure each time; only the newest copy takes a slot.
    seen_failures: set[tuple[int, Any, Any]] = set()
    for block_index in range(newest_block_index, -1, -1):
        for entry_index, entry in enumerate(traces[block_index]):
            failure_key = (block_index, entry.get("code_line"), entry.get("response"))
            if len(selected) < failure_budget and _recorded_code_failure(entry) and failure_key not in seen_failures:
                seen_failures.add(failure_key)
                selected.add((block_index, entry_index))
    newest_block_slot = 0 if any(block_index == newest_block_index for block_index, _ in selected) else 1
    unreserved: list[int] = []
    for block_index in range(newest_block_index - 1, -1, -1):
        if not traces[block_index] or any(selected_block == block_index for selected_block, _ in selected):
            continue
        if len(selected) >= _ACTION_OBSERVATION_BUDGET - newest_block_slot:
            unreserved.append(block_index)
            continue
        selected.add((block_index, 0))
    for block_index in range(newest_block_index, -1, -1):
        if len(selected) >= _ACTION_OBSERVATION_BUDGET:
            break
        for entry_index in range(len(traces[block_index])):
            if len(selected) >= _ACTION_OBSERVATION_BUDGET:
                break
            selected.add((block_index, entry_index))

    retained: list[tuple[int, str]] = []
    for block_index in range(len(traces)):
        block_continued = _block_continued(results[block_index])
        for entry_index in range(len(traces[block_index]) - 1, -1, -1):
            if (block_index, entry_index) not in selected:
                continue
            observation = _action_observation(traces[block_index][entry_index], block_continued=block_continued)
            if observation is not None:
                retained.append((block_index, observation))
    reported = {block_index for block_index, _ in retained}
    return _ActionObservationSelection(
        retained, [block_index for block_index in sorted(unreserved) if block_index not in reported]
    )


def _retained_action_observations(results: Sequence[Mapping[str, Any]]) -> list[str]:
    """Render the retained safe action facts chronologically from chronological results."""
    return [observation for _, observation in _selected_action_observations(results).retained]


def _retained_action_observations_by_label(results: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Group the same retained facts under the label of the block that produced them, keeping a label
    a loop reused at the position of its newest facts."""
    by_label: dict[str, list[str]] = {}
    for block_index, observation in _selected_action_observations(results).retained:
        label = results[block_index].get("label")
        if isinstance(label, str) and label:
            by_label[label] = by_label.pop(label, []) + [observation]
    return by_label


def _unreported_predecessor_labels(results: Sequence[Mapping[str, Any]]) -> list[str]:
    """Labels of the predecessor blocks whose recorded actions the run budget dropped whole."""
    labels: list[str] = []
    for block_index in _selected_action_observations(results).unreported_predecessor_indexes:
        label = results[block_index].get("label")
        if isinstance(label, str) and label:
            labels.append(label)
    return labels


def _failure_action_trace_summary(failed_result: Mapping[str, Any] | None) -> list[str]:
    """Keep code-recorder diagnostics; native task rows use only the safe typed projection."""
    if failed_result is None:
        return []
    action_trace = failed_result.get("action_trace")
    if str(failed_result.get("block_type") or "").upper() == BlockType.CODE.name and isinstance(action_trace, list):
        return _summarize_action_trace(action_trace)
    return _retained_action_observations([failed_result])


# ``success`` means a trustworthy terminal status was read in the poll loop or after the post-drain
# reconcile; ``paused`` leaves a live run waiting on a person, so it is neither cancelled nor reconciled.
WatchdogExitReason = Literal[
    "success",
    "ceiling",
    "task_exit_unfinalized",
    "paused",
    "loop_iteration_failed",
]

_LOOP_BLOCK_TYPES = frozenset({BlockType.FOR_LOOP, BlockType.WHILE_LOOP})
_FAILED_ITERATION_STATUSES = frozenset(
    {BlockStatus.failed.value, BlockStatus.terminated.value, BlockStatus.timed_out.value}
)


@dataclass(frozen=True)
class _FailedLoopIteration:
    loop_label: str
    iteration_index: int
    block_label: str
    failure_reason: str | None
    iterations_started: int
    total_iterations: int | None

    @property
    def iterations_not_run(self) -> int | None:
        return None if self.total_iterations is None else max(0, self.total_iterations - self.iterations_started)


def _failed_loop_iteration_carried_past(rows: Sequence[WorkflowRunBlock]) -> _FailedLoopIteration | None:
    """The earliest loop iteration whose last block failed while a later iteration of the same loop has a row.

    Status, not success: a TaskV2 block reports success under continue_on_failure."""
    iterations_by_loop: dict[str, dict[int, list[WorkflowRunBlock]]] = defaultdict(lambda: defaultdict(list))
    rows_by_id = {row.workflow_run_block_id: row for row in rows}
    for row in rows:
        # A branch block inside a loop is parented to its conditional's row, not the loop's.
        parent_id = row.parent_workflow_run_block_id
        while (parent := rows_by_id.get(parent_id or "")) is not None and parent.block_type == BlockType.CONDITIONAL:
            parent_id = parent.parent_workflow_run_block_id
        if parent_id and row.current_index is not None:
            iterations_by_loop[parent_id][row.current_index].append(row)
    for loop_row in sorted(rows, key=lambda row: row.created_at):
        iterations = iterations_by_loop.get(loop_row.workflow_run_block_id)
        if loop_row.block_type not in _LOOP_BLOCK_TYPES or not iterations:
            continue
        last_started = max(iterations)
        for index in sorted(iterations):
            if index == last_started:
                break
            last_block = max(iterations[index], key=lambda row: row.created_at)
            if last_block.status in _FAILED_ITERATION_STATUSES:
                return _FailedLoopIteration(
                    loop_label=loop_row.label or "",
                    iteration_index=index,
                    block_label=last_block.label or "",
                    failure_reason=redact_totp_runtime_values(_without_typed_input(last_block.failure_reason))
                    if last_block.failure_reason
                    else None,
                    iterations_started=last_started + 1,
                    total_iterations=len(loop_row.loop_values) if loop_row.loop_values is not None else None,
                )
    return None


def _failed_iteration_message(failed: _FailedLoopIteration) -> str:
    reason = f": {failed.failure_reason}" if failed.failure_reason else ""
    message = (
        f"Stopped this test after iteration {failed.iteration_index} of loop '{failed.loop_label}' ended on a "
        f"failed block ('{failed.block_label}'{reason}). "
    )
    if failed.iterations_not_run is not None:
        message += f"{failed.iterations_not_run} of {failed.total_iterations} iterations did not run. "
    else:
        message += f"{failed.iterations_started} iterations had started. "
    return message + (
        "A saved run of this workflow keeps the loop's settings and would continue past this failure. "
        "To run every iteration, call again with run_every_loop_iteration=true."
    )


async def _read_progress_sources(
    ctx: EmberContext,
    workflow_run_id: str,
) -> tuple[WorkflowRun | None, datetime | None]:
    """Read one ``workflow_runs`` row and the latest block progress timestamp. The two repo calls run
    concurrently because they open separate async sessions and hit different tables."""

    async def _read_block_timestamp() -> datetime | None:
        try:
            return await app.DATABASE.tasks.get_workflow_run_block_progress_timestamp(
                workflow_run_id=workflow_run_id,
                organization_id=ctx.organization_id,
            )
        except Exception:
            LOG.warning(
                "Workflow run block progress timestamp read failed",
                workflow_run_id=workflow_run_id,
                exc_info=True,
            )
            return None

    run, block_ts = await asyncio.gather(
        _safe_read_workflow_run(workflow_run_id, ctx.organization_id, context="watchdog-poll"),
        _read_block_timestamp(),
    )
    return run, block_ts


async def _watchdog_error_message(
    exit_reason: WatchdogExitReason,
    ctx: AgentContext,
    workflow_run_id: str,
    run: WorkflowRun | None,
    budget_seconds: int,
    dispatch_to_worker: bool = False,
    origin_registry: OriginRunRedactionRegistry | None = None,
    failed_iteration: _FailedLoopIteration | None = None,
) -> str:
    """LLM-facing error string for a non-success watchdog exit. No variant uses
    "timed out" or other retry-inviting phrasing — those are SKY-9163 traps.

    ``dispatch_to_worker`` runs skip the ``_fallback_page_info`` CDP read: the worker
    owns the run's persistent browser session, so the API must not attach to it.
    """
    suppress_live_page = dispatch_to_worker or _origin_run_secrets_unregistered(origin_registry, workflow_run_id)
    if failed_iteration is not None:
        # The recorded failure is the outcome, so the shared "outcome is uncertain" tail would be false here.
        return _failed_iteration_message(failed_iteration)
    if exit_reason == "paused":
        # A pause is a healthy waiting state rather than an uncertain outcome, so it returns here
        # instead of picking up the shared "outcome is uncertain" tail below.
        return (
            "The run is paused at a human_interaction block, waiting for a person to approve or "
            "reject it. It stays paused until someone acts on it in Skyvern or the block's timeout "
            "elapses; nothing was cancelled."
        )
    elif exit_reason == "ceiling":
        body = (
            f"The run did not reach a terminal status within the {budget_seconds}s absolute ceiling. "
            f"If the workflow is too long to fit in a single tool invocation, split it into smaller block groups."
        )
    else:  # task_exit_unfinalized
        last_observed = f"last observed status: {run.status}" if run is not None else "workflow run row was unreadable"
        body = (
            f"The run ended but did not record a trustworthy terminal status in the "
            f"cancellation grace window ({last_observed})."
        )

    message = (
        f"{body} Run ID: {workflow_run_id}. Outcome is uncertain. "
        f"Do NOT re-invoke block-running tools in this session without first calling "
        f"`get_run_results` with this workflow_run_id."
    )
    current_url, _ = ("", "") if suppress_live_page else await _fallback_page_info(ctx)
    if current_url:
        message += f" Browser was on: {current_url}"
    return message


def _watchdog_user_facing_summary(
    exit_reason: WatchdogExitReason,
    budget_seconds: int,
    run: WorkflowRun | None,
    failed_iteration: _FailedLoopIteration | None = None,
) -> str:
    if failed_iteration is not None:
        summary = f"Stopped the test after row {failed_iteration.iteration_index + 1} failed"
        if failed_iteration.iterations_not_run is None:
            return f"{summary}."
        return (
            f"{summary}; {failed_iteration.iterations_not_run} of {failed_iteration.total_iterations} rows did not run."
        )
    if exit_reason == "paused":
        return "The run is paused, waiting for a person to approve or reject it."
    if exit_reason == "ceiling":
        return f"The run did not finish within the {budget_seconds}s absolute ceiling."
    if run is not None:
        return f"The run ended before recording a trustworthy terminal status. Last observed status: {run.status}."
    return "The run ended before recording a trustworthy terminal status."


def _workflow_covers_labels(workflow: Workflow | None, labels: list[str]) -> bool:
    return workflow is not None and all(workflow.get_output_parameter(label) for label in labels)


def _workflow_has_blocks(workflow: Workflow | None) -> bool:
    if workflow is None:
        return False
    definition = workflow.workflow_definition
    if isinstance(definition, dict):
        return bool(definition.get("blocks"))
    return bool(definition.blocks)


async def _workflow_from_prior_draft(ctx: EmberContext, labels: list[str]) -> Workflow | None:
    """Returns None on empty/malformed yaml or when it still misses a label, so the
    caller falls through to the existing not-found error."""
    workflow_yaml = ctx.prior_ember_workflow_yaml
    if not workflow_yaml or not workflow_yaml.strip():
        return None
    try:
        workflow = await _process_workflow_yaml(
            workflow_id=ctx.workflow_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
            workflow_yaml=workflow_yaml,
            private_workflow_settings=ctx.private_workflow_settings,
            prefer_live_title=True,
        )
    except Exception:
        # Prior-parse is best-effort; a settings-inherit lookup failure must not block the run tool.
        LOG.warning("Could not parse prior ember draft for run-tool label resolution", exc_info=True)
        return None
    return workflow if _workflow_covers_labels(workflow, labels) else None


def _run_starts_at_workflow_head(frontier_start_label: str | None, workflow_labels: Sequence[str]) -> bool:
    """A plan that starts at the first block is the workflow as production runs it: from the browser state a
    normal run would load."""
    return bool(workflow_labels) and frontier_start_label == workflow_labels[0]


def _runtime_code_security_failure_for_selected_labels(
    workflow: Workflow,
    *,
    block_labels: list[str],
    labels_to_execute: list[str],
    frontier_start_label: str | None,
) -> dict[str, Any] | None:
    code_blocks = _selected_code_security_inputs(
        _workflow_definition_blocks_for_code_security(workflow.workflow_definition),
        selected_labels=set(labels_to_execute),
    )
    errors = runtime_code_security_errors(code_blocks)
    if not errors:
        return None

    failure_reason = "Ember runtime blocked unsafe synthesized code before browser dispatch."
    return {
        "ok": False,
        "error": failure_reason,
        "data": {
            "workflow_run_id": None,
            "overall_status": "failed",
            "failure_reason": failure_reason,
            "requested_block_labels": list(block_labels),
            "executed_block_labels": [],
            "planned_block_labels": list(labels_to_execute),
            "frontier_start_label": frontier_start_label,
            "blocks": [],
            "failure_categories": [_code_security_failure_category(error) for error in errors],
            "failure_category": EMBER_CODE_SECURITY_FAILURE_CATEGORY,
        },
    }


_INLINE_SEQUENTIAL_CREDENTIAL_USER_REASON = (
    "This test run uses a credential that is set to be used by one run at a time, and Ember's "
    "in-process test run cannot hold that ordering. The run stopped instead of using the credential "
    "alongside another run."
)


def _inline_sequential_credential_fence_failure(
    *,
    workflow_run_id: str,
    sequential_credential_id: str | None,
    dispatch_to_worker: bool,
    block_labels: list[str],
    labels_to_execute: list[str],
    frontier_start_label: str | None,
) -> dict[str, Any] | None:
    # The copilot inline path runs execute_workflow in-process: the run never queues, never gets a
    # queued_at, and never reaches the Temporal V2 serialization gate, yet setup stamped its
    # sequential_credential_id. The gate filters queued_at IS NOT NULL, so a concurrent run sharing the
    # credential would neither see this run nor be waited on by it. Fail closed before it uses the
    # credential — the same fence the scheduled and sync-trigger paths apply. The dispatch path enqueues
    # through the executor (stamped queued_at, gated), so it is exempt.
    if dispatch_to_worker or not sequential_credential_id:
        return None
    return {
        "ok": False,
        "error": str(EmberInlineSequentialCredentialUnsupported(workflow_run_id)),
        "data": {
            "workflow_run_id": workflow_run_id,
            "overall_status": "failed",
            "failure_reason": _INLINE_SEQUENTIAL_CREDENTIAL_USER_REASON,
            "user_facing_summary": _INLINE_SEQUENTIAL_CREDENTIAL_USER_REASON,
            "requested_block_labels": list(block_labels),
            "executed_block_labels": [],
            "planned_block_labels": list(labels_to_execute),
            "frontier_start_label": frontier_start_label,
            "blocks": [],
        },
    }


def _workflow_definition_blocks_for_code_security(workflow_definition: Any) -> list[Any]:
    if isinstance(workflow_definition, Mapping):
        blocks = workflow_definition.get("blocks")
    else:
        blocks = getattr(workflow_definition, "blocks", None)
    return list(blocks) if isinstance(blocks, list) else []


def _selected_code_security_inputs(
    blocks: list[Any],
    *,
    selected_labels: set[str],
    include_descendants: bool = False,
) -> list[CodeBlockSecurityInput]:
    code_blocks: list[CodeBlockSecurityInput] = []
    for block in blocks:
        if isinstance(block, Mapping):
            label = str(block.get("label") or "")
            selected = include_descendants or label in selected_labels
            block_type = str(block.get("block_type") or "").lower()
            code = block.get("code")
            if block_type == BlockType.CODE.value and selected and isinstance(code, str):
                code_blocks.append(CodeBlockSecurityInput(label=label, code=code))
            code_blocks.extend(
                _selected_code_security_inputs(
                    _mapping_child_blocks(block),
                    selected_labels=selected_labels,
                    include_descendants=selected,
                )
            )
            continue
        label = str(getattr(block, "label", "") or "")
        selected = include_descendants or label in selected_labels
        if isinstance(block, CodeBlock) and selected:
            code_blocks.append(CodeBlockSecurityInput(label=block.label, code=block.code))
        if children := _typed_child_blocks(block):
            code_blocks.extend(
                _selected_code_security_inputs(
                    children,
                    selected_labels=selected_labels,
                    include_descendants=selected,
                )
            )
    return code_blocks


def _selected_blocks_require_sandbox(
    blocks: list[Any],
    *,
    selected_labels: set[str],
    include_descendants: bool = False,
) -> bool:
    for block in blocks:
        if isinstance(block, Mapping):
            label = str(block.get("label") or "")
            block_type = str(block.get("block_type") or "").lower()
            children = _mapping_child_blocks(block)
        else:
            label = str(getattr(block, "label", "") or "")
            block_type = str(getattr(block, "block_type", "") or "").lower()
            children = _typed_child_blocks(block)
        selected = include_descendants or label in selected_labels
        if selected and block_type in _SANDBOX_REQUIRED_BLOCK_TYPES:
            return True
        if children and _selected_blocks_require_sandbox(
            children,
            selected_labels=selected_labels,
            include_descendants=selected,
        ):
            return True
    return False


def _mapping_child_blocks(block: Mapping[str, Any]) -> list[Any]:
    children: list[Any] = []
    for key in ("loop_blocks", "blocks"):
        value = block.get(key)
        if isinstance(value, list):
            children.extend(value)
    for key in ("branch_conditions", "branches", "ordered_branches"):
        branches = block.get(key)
        if not isinstance(branches, list):
            continue
        for branch in branches:
            if isinstance(branch, Mapping):
                children.extend(_mapping_child_blocks(branch))
    return children


def _typed_child_blocks(block: Any) -> list[Any]:
    children: list[Any] = []
    for key in ("loop_blocks", "blocks"):
        value = getattr(block, key, None)
        if isinstance(value, list):
            children.extend(value)
    for key in ("branch_conditions", "branches", "ordered_branches"):
        branches = getattr(block, key, None)
        if not isinstance(branches, list):
            continue
        for branch in branches:
            if isinstance(branch, Mapping):
                children.extend(_mapping_child_blocks(branch))
            else:
                children.extend(_typed_child_blocks(branch))
    return children


def _workflow_output_parameter_indexes(
    workflow: Workflow | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    if workflow is None:
        return {}, {}
    workflow_definition = getattr(workflow, "workflow_definition", None)
    blocks = (
        workflow_definition.get("blocks")
        if isinstance(workflow_definition, Mapping)
        else getattr(workflow_definition, "blocks", None)
    )
    if not isinstance(blocks, list):
        return {}, {}

    by_id: dict[str, dict[str, Any]] = {}
    by_key: dict[str, dict[str, Any]] = {}

    def visit(block: Any) -> None:
        output_parameter = (
            block.get("output_parameter") if isinstance(block, Mapping) else getattr(block, "output_parameter", None)
        )
        output_parameter_id = (
            output_parameter.get("output_parameter_id")
            if isinstance(output_parameter, Mapping)
            else getattr(output_parameter, "output_parameter_id", None)
        )
        output_parameter_key = (
            output_parameter.get("key")
            if isinstance(output_parameter, Mapping)
            else getattr(output_parameter, "key", None)
        )
        label = block.get("label") if isinstance(block, Mapping) else getattr(block, "label", None)
        block_type = block.get("block_type") if isinstance(block, Mapping) else getattr(block, "block_type", None)
        block_type_name = getattr(block_type, "value", getattr(block_type, "name", block_type))
        entry = {
            "block_label": label if isinstance(label, str) and label else None,
            "block_type": str(block_type_name) if block_type_name is not None else None,
            "output_parameter_id": output_parameter_id if isinstance(output_parameter_id, str) else None,
            "output_parameter_key": output_parameter_key if isinstance(output_parameter_key, str) else None,
        }
        if entry["output_parameter_id"]:
            by_id[entry["output_parameter_id"]] = entry
        if entry["output_parameter_key"]:
            by_key[entry["output_parameter_key"]] = entry
        for child in _mapping_child_blocks(block) if isinstance(block, Mapping) else _typed_child_blocks(block):
            visit(child)

    for block in blocks:
        visit(block)
    return by_id, by_key


def _workflow_parameters(workflow: Workflow | None) -> list[Any]:
    if workflow is None:
        return []
    workflow_definition = workflow.workflow_definition
    parameters = (
        workflow_definition.get("parameters")
        if isinstance(workflow_definition, Mapping)
        else getattr(workflow_definition, "parameters", None)
    )
    return parameters if isinstance(parameters, list) else []


ExecutionSnapshotProvenance = Literal["canonical", "staged"]


class _ExecutionSourceFacts(TypedDict):
    source_kind: ExecutionSnapshotProvenance
    workflow_id: str
    block_code_sha256: dict[str, str]


def _execution_source_facts(
    workflow: Workflow,
    *,
    provenance: ExecutionSnapshotProvenance,
) -> _ExecutionSourceFacts:
    return {
        "source_kind": provenance,
        "workflow_id": workflow.workflow_id,
        "block_code_sha256": {
            block.label: hashlib.sha256(block.code.encode("utf-8")).hexdigest()
            for block in get_all_blocks(workflow.workflow_definition.blocks)
            if isinstance(block, CodeBlock)
        },
    }


RunVersionUnavailableReason = Literal["version_missing", "identity_mismatch", "overwritten_after_run_start"]


class _RunVersionSource(TypedDict):
    """The saved version a finished run executed, read from the run's own workflow row."""

    source_kind: Literal["run_version"]
    disposition: Literal["available", "unavailable"]
    workflow_run_id: str
    workflow_id: str | None
    reason: NotRequired[RunVersionUnavailableReason]
    workflow_version: NotRequired[int]
    failed_block_label: NotRequired[str]
    failed_statement: NotRequired[str]
    failed_statement_truncated: NotRequired[bool]
    declared_parameter_keys: NotRequired[list[str]]
    declared_parameter_keys_omitted: NotRequired[int]
    block_code_sha256: NotRequired[dict[str, str]]
    current_draft_code_matches: NotRequired[dict[str, bool]]
    code_block_labels_omitted: NotRequired[int]
    failed_block_code: NotRequired[str]
    failed_block_code_truncated: NotRequired[bool]


_RUN_VERSION_SOURCE_MAX_CHARS = 8000
_RUN_VERSION_STATEMENT_MAX_CHARS = 600
_RUN_VERSION_IDENTIFIER_MAX_CHARS = 120
# Keys and labels stop this far short of the limit, so their omission counts and the code's truncation flag still fit.
_RUN_VERSION_MARKER_RESERVE_CHARS = 256


def _is_run_version_result(data: Mapping[str, Any]) -> bool:
    source = data.get("execution_source")
    return isinstance(source, Mapping) and source.get("source_kind") == "run_version"


def _run_version_rewritten_after_start(run_workflow: Workflow, run_created_at: datetime) -> bool:
    # A saved version can be overwritten in place after the run; a test version is only ever soft-deleted.
    return run_workflow.created_by != EMBER_TEST_WORKFLOW_CREATOR and _as_utc(run_workflow.modified_at) > _as_utc(
        run_created_at
    )


def _run_version_unproven_reason(
    ctx: EmberContext, run: WorkflowRun, run_workflow: Workflow | None
) -> RunVersionUnavailableReason | None:
    if run_workflow is None:
        return "version_missing"
    if run_workflow.workflow_id != run.workflow_id or run_workflow.workflow_permanent_id != ctx.workflow_permanent_id:
        return "identity_mismatch"
    if run.workflow_definition_sha256 is not None:
        current = workflow_definition_sha256(run_workflow.workflow_definition)
        return None if current == run.workflow_definition_sha256 else "overwritten_after_run_start"
    if _run_version_rewritten_after_start(run_workflow, run.created_at):
        return "overwritten_after_run_start"
    return None


def _prompt_safe_text(ctx: EmberContext, text: str) -> str:
    """Exact-match scrubbing has to see the whole string, so this runs before any cut."""
    return redact_raw_secrets_for_prompt(scrub_secrets_from_structure(ctx, text))


def _run_version_source(
    ctx: EmberContext,
    run: WorkflowRun,
    run_workflow: Workflow | None,
    *,
    failed_block_label: str | None,
    failing_line: int | None,
    requested_block_labels: Sequence[str],
) -> _RunVersionSource:
    receipt: _RunVersionSource = {
        "source_kind": "run_version",
        "disposition": "unavailable",
        "workflow_run_id": run.workflow_run_id,
        "workflow_id": run.workflow_id,
    }
    reason = _run_version_unproven_reason(ctx, run, run_workflow)
    if reason is not None or run_workflow is None:
        receipt["reason"] = reason or "version_missing"
        return receipt
    receipt["disposition"] = "available"
    receipt["workflow_version"] = run_workflow.version

    code_inputs = _selected_code_security_inputs(
        _workflow_definition_blocks_for_code_security(run_workflow.workflow_definition),
        selected_labels=set(),
        include_descendants=True,
    )
    safe_code_by_label = {code_input.label: _prompt_safe_text(ctx, code_input.code) for code_input in code_inputs}
    raw_failed_code = next(
        (code_input.code for code_input in code_inputs if code_input.label == failed_block_label), ""
    )
    safe_failed_code = safe_code_by_label.get(failed_block_label) if failed_block_label else None
    if failed_block_label:
        receipt["failed_block_label"] = _cut_to_serialized_chars(
            _prompt_safe_text(ctx, failed_block_label), _RUN_VERSION_IDENTIFIER_MAX_CHARS
        )
    failed_lines = safe_failed_code.splitlines() if safe_failed_code else []
    # Scrubbing a multi-line secret shifts every later line, so the recorded line number would name the wrong statement.
    lines_kept_positions = len(failed_lines) == len(raw_failed_code.splitlines())
    if failing_line is not None and lines_kept_positions and 0 < failing_line <= len(failed_lines):
        statement = failed_lines[failing_line - 1].strip()
        receipt["failed_statement"] = _cut_to_serialized_chars(statement, _RUN_VERSION_STATEMENT_MAX_CHARS)
        if receipt["failed_statement"] != statement:
            receipt["failed_statement_truncated"] = True

    declared_keys = [
        _cut_to_serialized_chars(_prompt_safe_text(ctx, parameter.key), _RUN_VERSION_IDENTIFIER_MAX_CHARS)
        for parameter in _workflow_parameters(run_workflow)
        if not isinstance(parameter, OutputParameter)
    ]
    receipt["declared_parameter_keys"] = []
    for index, key in enumerate(declared_keys):
        receipt["declared_parameter_keys"].append(key)
        if len(json.dumps(receipt)) > _RUN_VERSION_SOURCE_MAX_CHARS - _RUN_VERSION_MARKER_RESERVE_CHARS:
            receipt["declared_parameter_keys"].pop()
            receipt["declared_parameter_keys_omitted"] = len(declared_keys) - index
            break

    draft_yaml = ctx.staged_workflow_yaml or ctx.workflow_yaml or ""
    code_labels = [label for label in dict.fromkeys(requested_block_labels) if label in safe_code_by_label]
    receipt["block_code_sha256"] = {}
    receipt["current_draft_code_matches"] = {}
    labels_omitted = 0
    for index, label in enumerate(code_labels):
        # Hashing scrubbed text keeps the digest from confirming a guessed secret next to the masked code.
        digest = hashlib.sha256(safe_code_by_label[label].encode("utf-8")).hexdigest()
        draft_code = stored_block_code(draft_yaml, label, allow_empty=True)
        shown_label = _cut_to_serialized_chars(_prompt_safe_text(ctx, label), _RUN_VERSION_IDENTIFIER_MAX_CHARS)
        if shown_label in receipt["block_code_sha256"]:
            # Distinct labels can share a cut or scrubbed form; keep the first rather than merge their facts.
            labels_omitted += 1
            continue
        receipt["block_code_sha256"][shown_label] = digest
        receipt["current_draft_code_matches"][shown_label] = (
            draft_code is not None
            and hashlib.sha256(_prompt_safe_text(ctx, draft_code).encode("utf-8")).hexdigest() == digest
        )
        if len(json.dumps(receipt)) > _RUN_VERSION_SOURCE_MAX_CHARS - _RUN_VERSION_MARKER_RESERVE_CHARS:
            del receipt["block_code_sha256"][shown_label]
            del receipt["current_draft_code_matches"][shown_label]
            labels_omitted += len(code_labels) - index
            break
    if labels_omitted:
        receipt["code_block_labels_omitted"] = labels_omitted

    if safe_failed_code:
        receipt["failed_block_code"] = safe_failed_code
        if len(json.dumps(receipt)) > _RUN_VERSION_SOURCE_MAX_CHARS:
            receipt["failed_block_code_truncated"] = True
            low, high = 0, len(safe_failed_code)
            while low < high:
                middle = (low + high + 1) // 2
                receipt["failed_block_code"] = safe_failed_code[:middle]
                if len(json.dumps(receipt)) <= _RUN_VERSION_SOURCE_MAX_CHARS:
                    low = middle
                else:
                    high = middle - 1
            receipt["failed_block_code"] = safe_failed_code[:low]
    return receipt


_LOOP_INPUTS_MAX_LOOPS = 20
_LOOP_VALUES_COUNTS_MAX_ROWS = 10


def loop_selected_input(block: ForLoopBlock) -> LoopSelectedInput:
    """Mirrors ForLoopBlock.get_loop_over_parameter_values: a truthy reference wins over loop_over."""
    if block.loop_variable_reference:
        return "loop_variable_reference"
    if block.loop_over is not None:
        return "loop_over_parameter_key"
    return "none"


def loop_definition_facts(workflow: Workflow) -> LoopInputs | None:
    producers_by_id, producers_by_key = _workflow_output_parameter_indexes(workflow)
    loops: list[LoopInputFact] = []

    def visit(blocks: Sequence[BlockTypeVar], enclosing_loop_label: str | None) -> None:
        for block in blocks:
            if isinstance(block, ForLoopBlock):
                loop_over = block.loop_over
                reference = block.loop_variable_reference
                # The converter replaces loop_over with the parameter a reference names, losing the authored key.
                if loop_over is not None and reference and loop_over.key == reference.strip(" {}"):
                    loop_over = None
                # A loop_over saved by an older version keeps that version's id; the executor resolves it by key.
                producer = (
                    producers_by_id.get(loop_over.output_parameter_id) or producers_by_key.get(loop_over.key, {})
                    if isinstance(loop_over, OutputParameter)
                    else {}
                )
                loops.append(
                    LoopInputFact(
                        block_label=block.label,
                        enclosing_loop_label=enclosing_loop_label,
                        loop_over_parameter_key=loop_over.key if loop_over is not None else None,
                        producer_block_label=producer.get("block_label"),
                        producer_output_parameter_id=producer.get("output_parameter_id"),
                        loop_variable_reference=reference,
                        selected_input=loop_selected_input(block),
                    )
                )
            if isinstance(block, (ForLoopBlock, WhileLoopBlock)):
                visit(block.loop_blocks, block.label)

    visit(workflow.workflow_definition.blocks, None)
    if not loops:
        return None
    return LoopInputs(
        workflow_id=workflow.workflow_id,
        workflow_permanent_id=workflow.workflow_permanent_id,
        version=workflow.version,
        loops=loops[:_LOOP_INPUTS_MAX_LOOPS],
        loops_omitted=len(loops) - _LOOP_INPUTS_MAX_LOOPS if len(loops) > _LOOP_INPUTS_MAX_LOOPS else None,
    )


def with_loop_observations(
    definitions: LoopInputs, workflow_run_id: str, rows: Sequence[WorkflowRunBlock]
) -> LoopInputs:
    """A row whose loop_values was never written reports not_recorded; a loop with no row in this run (never
    reached, or seeded from an earlier run) carries no observations."""
    loops: list[LoopInputFact] = []
    for loop in definitions.loops:
        loop_rows = [row for row in rows if row.block_type == BlockType.FOR_LOOP and row.label == loop.block_label]
        if not loop_rows:
            loops.append(loop)
            continue
        counts: list[int | Literal["not_recorded"]] = [
            len(row.loop_values) if row.loop_values is not None else "not_recorded" for row in loop_rows
        ]
        omitted = len(counts) - _LOOP_VALUES_COUNTS_MAX_ROWS
        loops.append(
            loop.model_copy(
                update={
                    "run_rows": len(loop_rows),
                    "loop_values_counts": counts[-_LOOP_VALUES_COUNTS_MAX_ROWS:],
                    "loop_values_counts_omitted": omitted if omitted > 0 else None,
                }
            )
        )
    return definitions.model_copy(update={"workflow_run_id": workflow_run_id, "loops": loops})


def _loop_definitions_or_unavailable(workflow: Workflow) -> LoopInputs | LoopInputsUnavailable | None:
    try:
        return loop_definition_facts(workflow)
    except Exception:
        LOG.warning("Loop input definition facts unavailable", workflow_id=workflow.workflow_id, exc_info=True)
        return LoopInputsUnavailable()


def _observed_loop_inputs(
    definitions: LoopInputs | LoopInputsUnavailable, workflow_run_id: str, rows: Sequence[WorkflowRunBlock]
) -> tuple[LoopInputs | LoopInputsUnavailable, list[str]]:
    if isinstance(definitions, LoopInputsUnavailable):
        return definitions, []
    notices: list[str] = []
    try:
        return bounded_loop_inputs(with_loop_observations(definitions, workflow_run_id, rows), notices), notices
    except Exception:
        LOG.warning("Loop input observations unavailable", workflow_run_id=workflow_run_id, exc_info=True)
        return LoopInputsUnavailable(), []


def _attach_loop_inputs(
    data: dict[str, Any], execution: _RunExecution, workflow_run_id: str, rows: Sequence[WorkflowRunBlock]
) -> None:
    if execution.loop_definitions is None:
        return
    loop_inputs, notices = _observed_loop_inputs(execution.loop_definitions, workflow_run_id, rows)
    data[LOOP_INPUTS_KEY] = loop_inputs.model_dump(mode="json", exclude_none=True)
    if notices:
        data["loop_inputs_omission_notices"] = notices


def _read_run_loop_inputs(
    run_workflow: Workflow | None, workflow_run_id: str, rows: Sequence[WorkflowRunBlock]
) -> tuple[LoopInputs | LoopInputsUnavailable | None, list[str]]:
    if run_workflow is None:
        ran_loop = any(row.block_type == BlockType.FOR_LOOP for row in rows)
        return (LoopInputsUnavailable() if ran_loop else None), []
    loop_definitions = _loop_definitions_or_unavailable(run_workflow)
    if loop_definitions is None:
        return None, []
    return _observed_loop_inputs(loop_definitions, workflow_run_id, rows)


@dataclass(frozen=True)
class EmberExecutionSnapshot:
    """One provenance-closed workflow definition and the rows a run binds against."""

    provenance: ExecutionSnapshotProvenance
    workflow: Workflow
    workflow_parameters: tuple[WorkflowParameter, ...]
    output_parameters: tuple[OutputParameter, ...]
    workflow_yaml: str | None = None
    # The stored candidate bytes a prior-draft run was parsed from; only the proposal bind compares them.
    proposal_bind_yaml: str | None = None


@dataclass
class _RunExecution:
    """Call-owned source and observations; never serialized as tool data."""

    snapshot: EmberExecutionSnapshot
    workflow_yaml: str
    metadata: dict[str, Any]
    associations: dict[str, Any]
    source_at_start: Workflow | None
    unbound_keys: list[str]
    explicit_blank: bool
    selected_output_sources: dict[str, SelectedOutputSource] = dataclass_field(default_factory=dict, repr=False)
    dispatched_output_parameter_ids: dict[str, str] = dataclass_field(default_factory=dict, repr=False)
    reused_origin_input_keys: list[str] = dataclass_field(default_factory=list)
    reused_origin_output_labels: list[str] = dataclass_field(default_factory=list)
    origin_workflow_run_id: str | None = None
    origin_output_not_reused: OriginOutputRefusalDetail | None = None
    named_output_not_reused: OriginOutputRefusalDetail | None = None
    output_refusals: dict[str, OriginOutputRefusalDetail] = dataclass_field(default_factory=dict)
    outputs_not_supplied: list[UpstreamOutputNotSupplied] = dataclass_field(default_factory=list)
    holds_saved_profile: bool = False
    # The steps that expect an open page, when the test started on an empty one.
    empty_page_steps: list[str] = dataclass_field(default_factory=list)
    saved_profile_not_loaded: SavedProfileNotLoaded | None = None
    workflow_proxy_not_used: SavedProfileNotLoaded | None = None
    earlier_steps_not_run: str | None = None
    state_used_by: list[str] = dataclass_field(default_factory=list)
    browser_used_by: list[str] = dataclass_field(default_factory=list)
    proposal_owner_turn_id: str | None = None
    proposal_revision: int | None = None
    outcome: RecordedRunOutcome | None = None
    build_outcome: RecordedBuildTestOutcome | None = None
    parameter_values: dict[str, Any] | None = dataclass_field(default=None, repr=False)
    browser_seed_source: BrowserSeedSource | None = None
    # None: the fixed IP was asked for but the browser's IP could not be confirmed.
    missed_fixed_ip: bool | None = False
    dispatched_to_worker: bool = False
    dispatched_input_values: dict[str, Any] = dataclass_field(default_factory=dict, repr=False)
    recorded_settings: OriginExecutionSettings | None = dataclass_field(default=None, repr=False)
    browser_settings: OriginExecutionSettings | None = dataclass_field(default=None, repr=False)
    loop_definitions: LoopInputs | LoopInputsUnavailable | None = None

    def __post_init__(self) -> None:
        # Runtime blocks render templates in place. The receipt must keep the authored
        # definition that produced the run, including its unrendered code and parameters.
        self.snapshot = copy.deepcopy(self.snapshot)
        self.source_at_start = copy.deepcopy(self.source_at_start)

    def source_is_current(self, ctx: AgentContext) -> bool:
        return ctx.staged_workflow == self.source_at_start


_TEST_START_NOT_RECORDED = (
    "the run's record does not say whether a test started without the saved profile, its page or earlier outputs. Only "
    "the result of the test call does."
)
_UNCONFIRMED_FIXED_IP = "Could not confirm whether this test's browser used the saved login's fixed IP address."


class _ExecutionResult(dict[str, Any]):
    def __init__(self, result: Mapping[str, Any], execution: _RunExecution):
        super().__init__(result)
        self.execution = execution
        data = self.setdefault("data", {})
        data["execution_source"] = _execution_source_facts(
            execution.snapshot.workflow,
            provenance=execution.snapshot.provenance,
        )
        if execution.missed_fixed_ip:
            data["fixed_ip"] = MISSED_FIXED_IP
        elif execution.missed_fixed_ip is None:
            data["fixed_ip"] = _UNCONFIRMED_FIXED_IP
        if execution.browser_seed_source is not None:
            data["browser_start"] = {
                "kind": "separate_saved_profile_context",
                "restored_saved_profile": True,
                "inherited_browser_state": False,
                "seed_source": execution.browser_seed_source.value,
            }
        elif execution.explicit_blank:
            data["browser_start"] = {
                "kind": "separate_blank_context",
                "restored_saved_profile": False,
                "inherited_browser_state": False,
            }
        if execution.holds_saved_profile or execution.saved_profile_not_loaded is not None:
            data["browser_start"] = {
                **data.get("browser_start", {}),
                "restored_saved_profile": (
                    None
                    if execution.saved_profile_not_loaded == SavedProfileNotLoaded.NOT_CONFIRMED
                    else execution.holds_saved_profile
                ),
            }
        if execution.saved_profile_not_loaded is not None:
            data["browser_start"]["saved_profile_not_loaded"] = execution.saved_profile_not_loaded.value
            # A timed-out run has its kind already; every other run gets it later, in _attach_run_session_facts.
            if (
                execution.saved_profile_not_loaded == SavedProfileNotLoaded.NOT_CONFIRMED
                and data["browser_start"].get("kind") == "separate_blank_context"
            ):
                data["browser_start"]["kind"] = "separate_context"
        if execution.empty_page_steps:
            data["browser_start"] = {
                **data.get("browser_start", {}),
                "started_on_empty_page": True,
                "page_expected_by": execution.empty_page_steps,
            }
        if execution.workflow_proxy_not_used is not None:
            data["browser_start"] = {
                **data.get("browser_start", {}),
                "workflow_proxy_not_used": execution.workflow_proxy_not_used.value,
            }
        if execution.earlier_steps_not_run is not None:
            data["browser_start"] = {
                **data.get("browser_start", {}),
                "earlier_steps_not_run": execution.earlier_steps_not_run,
                "state_used_by": execution.state_used_by,
            }
        if execution.saved_profile_not_loaded or execution.workflow_proxy_not_used or execution.missed_fixed_ip:
            data["browser_start"] = {**data.get("browser_start", {}), "browser_used_by": execution.browser_used_by}


def _record_completed_run_outputs(
    ctx: AgentContext,
    execution: _RunExecution,
    workflow_run_id: str,
    created_at: datetime,
    rows: list[WorkflowRunBlock],
    output_rows: list[WorkflowRunOutputParameter],
    seeded_only_labels: frozenset[str],
) -> None:
    definition = execution.snapshot.workflow.workflow_definition
    source_ids = {
        execution.dispatched_output_parameter_ids.get(
            block.label, block.output_parameter.output_parameter_id
        ): block.output_parameter.output_parameter_id
        for block in definition.blocks
    }
    ctx.repair_origin_outputs = bank_completed_outputs(
        ctx.repair_origin_outputs,
        workflow_run_id=workflow_run_id,
        created_at=created_at,
        definition=definition,
        run_blocks=rows,
        output_parameter_rows=[
            row.model_copy(update={"output_parameter_id": source_ids[row.output_parameter_id]})
            for row in output_rows
            if row.output_parameter_id in source_ids
        ],
        seeded_only_labels=seeded_only_labels,
        input_values=execution.dispatched_input_values,
        settings=execution.recorded_settings,
        browser_settings=execution.browser_settings,
    )


async def _observe_completed_run_outputs(
    ctx: EmberContext,
    execution: _RunExecution,
    run: WorkflowRun,
    rows: list[WorkflowRunBlock],
    seeded_only_labels: frozenset[str],
) -> None:
    if not rows:
        return
    if run.failure_reason == SCRUBBED_VALUE:
        return
    try:
        output_rows = await app.DATABASE.workflow_runs.get_workflow_run_output_parameters(
            workflow_run_id=run.workflow_run_id
        )
    except Exception as exc:  # noqa: BLE001 - receipt collection can use block rows when the output-row read fails.
        LOG.info("ember_completed_output_rows_unavailable", error_type=type(exc).__name__)
        output_rows = []
    _record_completed_run_outputs(
        ctx, execution, run.workflow_run_id, run.created_at, rows, output_rows, seeded_only_labels
    )


def _declared_execution_snapshot(workflow: Workflow) -> EmberExecutionSnapshot:
    workflow = workflow.model_copy(deep=True)
    parameters = _workflow_parameters(workflow)
    return EmberExecutionSnapshot(
        provenance="staged",
        workflow=workflow,
        workflow_parameters=tuple(parameter for parameter in parameters if isinstance(parameter, WorkflowParameter)),
        output_parameters=tuple(parameter for parameter in parameters if isinstance(parameter, OutputParameter)),
    )


async def _select_execution_snapshot(
    ctx: EmberContext,
    requested_labels: Sequence[str],
    *,
    allow_prior_draft: bool = True,
) -> EmberExecutionSnapshot | None:
    """Select staged bytes or one exact committed version; never combine their declarations."""
    if ctx.staged_workflow is not None:
        return replace(_declared_execution_snapshot(ctx.staged_workflow), workflow_yaml=ctx.staged_workflow_yaml)

    workflow = await app.DATABASE.workflows.get_workflow(
        workflow_id=ctx.workflow_id,
        organization_id=ctx.organization_id,
    )
    if allow_prior_draft and not _workflow_has_blocks(workflow):
        prior_draft = await _workflow_from_prior_draft(ctx, list(requested_labels))
        if prior_draft is not None:
            snapshot = _declared_execution_snapshot(prior_draft)
            settings_match = await prior_draft_settings_match_stored_candidate(ctx)
            if settings_match:
                snapshot = replace(snapshot, proposal_bind_yaml=ctx.prior_ember_workflow_yaml)
            elif (
                settings_match is False and ctx.proposal_owner_turn_id is not None and ctx.proposal_revision is not None
            ):
                ctx.settings_diverged_proposal_token = (ctx.proposal_owner_turn_id, ctx.proposal_revision)
            return snapshot
    if workflow is None:
        return None

    workflow_parameters, output_parameters = await asyncio.gather(
        app.WORKFLOW_SERVICE.get_workflow_parameters(workflow_id=workflow.workflow_id),
        app.DATABASE.workflow_params.get_workflow_output_parameters(workflow_id=workflow.workflow_id),
    )
    return EmberExecutionSnapshot(
        provenance="canonical",
        workflow=workflow.model_copy(deep=True),
        workflow_parameters=tuple(workflow_parameters),
        output_parameters=tuple(output_parameters),
    )


def _materialized_execution_snapshot(source: EmberExecutionSnapshot, workflow: Workflow) -> EmberExecutionSnapshot:
    """Replace a staged source with the immutable version returned by normal persistence."""
    parameters = _workflow_parameters(workflow)
    return EmberExecutionSnapshot(
        provenance=source.provenance,
        workflow=workflow,
        workflow_parameters=tuple(parameter for parameter in parameters if isinstance(parameter, WorkflowParameter)),
        output_parameters=tuple(parameter for parameter in parameters if isinstance(parameter, OutputParameter)),
    )


def _merge_registered_output_parameter_values_into_blocks(data: dict[str, Any]) -> None:
    """Mutate ``data["blocks"]`` so registered output parameters share the block-output evidence path."""

    registered = data.get("registered_output_parameter_values")
    if not isinstance(registered, list) or not registered:
        return
    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        blocks = []
        data["blocks"] = blocks
    by_label: dict[str, dict[str, Any]] = {
        block["label"]: block
        for block in blocks
        if isinstance(block, dict) and isinstance(block.get("label"), str) and block.get("label")
    }
    for item in registered:
        if not isinstance(item, Mapping):
            continue
        label = item.get("block_label")
        key = item.get("output_parameter_key")
        if not isinstance(label, str) or not label or not isinstance(key, str) or not key:
            continue
        value = item.get("value")
        block = by_label.get(label)
        if block is None:
            block = {
                "label": label,
                "block_type": item.get("block_type") or "CODE",
            }
            blocks.append(block)
            by_label[label] = block
        extracted = block.get("extracted_data")
        if isinstance(extracted, dict):
            extracted.setdefault(key, value)
        elif extracted is None:
            block["extracted_data"] = {key: value}


async def _attach_registered_output_parameter_values(
    *,
    workflow_run_id: str,
    workflow: Workflow | None,
    data: dict[str, Any],
    persisted_output_parameters: list[Any] | None = None,
    excluded_block_labels: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    try:
        registered_rows = await app.DATABASE.workflow_runs.get_workflow_run_output_parameters(
            workflow_run_id=workflow_run_id
        )
    except Exception:
        LOG.warning(
            "Failed to read workflow run output parameters for ember run evidence; "
            "deterministic graders lose authoritative output-parameter evidence",
            workflow_run_id=workflow_run_id,
            organization_id=getattr(workflow, "organization_id", None),
            exc_info=True,
        )
        data["registered_output_values_omission"] = "persisted registered output values were unavailable"
        return {}
    if not registered_rows:
        data["registered_output_parameter_values"] = []
        return {}

    index_by_id, index_by_key = _workflow_output_parameter_indexes(workflow)
    persisted_key_by_id = {
        output_parameter_id: key
        for parameter in persisted_output_parameters or []
        if isinstance((output_parameter_id := getattr(parameter, "output_parameter_id", None)), str)
        and isinstance((key := getattr(parameter, "key", None)), str)
    }
    normalized: list[dict[str, Any]] = []
    values_by_label: dict[str, Any] = {}
    for row in registered_rows:
        output_parameter_id = getattr(row, "output_parameter_id", None)
        if not isinstance(output_parameter_id, str) or not output_parameter_id:
            continue
        block_info = dict(index_by_id.get(output_parameter_id, {}))
        output_parameter_key = block_info.get("output_parameter_key")
        if not isinstance(output_parameter_key, str) or not output_parameter_key:
            output_parameter_key = persisted_key_by_id.get(output_parameter_id)
            if isinstance(output_parameter_key, str):
                block_info["output_parameter_key"] = output_parameter_key
        if output_parameter_key and not block_info.get("block_label"):
            block_info.update(index_by_key.get(output_parameter_key, {}))
        if block_info.get("block_label") in excluded_block_labels:
            continue
        value = _screened_failure_output(without_output_only_labels(getattr(row, "value", None)))
        item = {
            "workflow_run_id": workflow_run_id,
            "output_parameter_id": output_parameter_id,
            "output_parameter_key": block_info.get("output_parameter_key"),
            "block_label": block_info.get("block_label"),
            "block_type": block_info.get("block_type"),
            "value": value,
        }
        normalized.append(item)
        label = item.get("block_label")
        key = item.get("output_parameter_key")
        if isinstance(label, str) and label and isinstance(key, str) and key:
            values_by_label.setdefault(label, {})[key] = value

    data["registered_output_parameter_values"] = normalized
    _merge_registered_output_parameter_values_into_blocks(data)
    return values_by_label


def _requested_output_parameter_definitions(*, workflow_run_id: str, workflow: Workflow) -> list[dict[str, str | None]]:
    index_by_id, _ = _workflow_output_parameter_indexes(workflow)
    definitions: list[dict[str, str | None]] = []
    for parameter in _workflow_parameters(workflow):
        if not isinstance(parameter, OutputParameter):
            continue
        block_info = index_by_id.get(parameter.output_parameter_id, {})
        definitions.append(
            {
                "workflow_run_id": workflow_run_id,
                "output_parameter_id": parameter.output_parameter_id,
                "output_parameter_key": parameter.key,
                "description": parameter.description,
                "block_label": block_info.get("block_label"),
                "block_type": block_info.get("block_type"),
            }
        )
    return definitions


def _pin_pre_run_page_reference(ctx: EmberContext, run_id: str) -> None:
    evidence = ctx.composition_page_evidence
    if not isinstance(evidence, Mapping):
        return
    text = page_evidence_prose_text(without_authoring_facts(evidence)).strip()
    if not text:
        return
    ctx.pre_run_page_reference = PreRunPageReference(text=text, workflow_run_id=run_id)


def _runs_this_turn(ember_ctx: AgentContext) -> int:
    count = ember_ctx.block_run_calls_this_turn
    return count if isinstance(count, int) else 0


def _recorded_fresh_run_session_fact(result: Mapping[str, Any]) -> bool | None:
    data = result.get("data")
    fact = data.get("used_fresh_run_session") if isinstance(data, dict) else None
    return fact if isinstance(fact, bool) else None


def _terminal_challenge_kind(ember_ctx: AgentContext, result: Mapping[str, Any]) -> ChallengeKind | None:
    data = result.get("data")
    run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
    return same_run_typed_challenge_kind(ember_ctx.composition_page_evidence, run_id)


def _attach_run_session_facts(
    data: dict[str, Any],
    *,
    used_fresh_run_session: bool,
    run_detached_from_chat: bool,
    chat_browser_opened_for_run: bool,
    continued_earlier_test: bool,
    run_ok: bool,
    page_evidence: Mapping[str, Any] | None,
    on_desktop_machine: bool = False,
) -> None:
    """Stamp the run-session facts onto a result envelope built after the fresh-session
    decision. ``challenge_stalled_fresh_session`` is omitted rather than set False when no
    structured page packet exists, so absent reads as unknown."""
    data["used_fresh_run_session"] = used_fresh_run_session
    # A carried resume browser is also not the chat's, so detachment is the honest fact for
    # "can I look at this run's page from here", not whether the session was minted.
    data["run_detached_from_chat"] = run_detached_from_chat
    # Say which browser the run started in, so code that needed a signed-in state reads as started
    # somewhere else rather than as broken, and the next request can bring the blocks it needs.
    if on_desktop_machine:
        browser_start_kind = "desktop_machine"
    elif used_fresh_run_session:
        browser_start_kind = (
            "separate_context"
            if saved_profile_not_loaded(data.get("browser_start")) == SavedProfileNotLoaded.NOT_CONFIRMED
            else "separate_blank_context"
        )
    elif run_detached_from_chat:
        browser_start_kind = "separate_context_continued_from_earlier_test"
    elif chat_browser_opened_for_run:
        browser_start_kind = "chat_browser_context_opened_for_this_run"
    elif continued_earlier_test:
        browser_start_kind = "chat_browser_context_continued_from_earlier_test"
    else:
        browser_start_kind = "chat_browser_context"
    data["browser_start"] = {
        "kind": browser_start_kind,
        "restored_saved_profile": False,
        "inherited_browser_state": not (on_desktop_machine or used_fresh_run_session or chat_browser_opened_for_run),
        **data.get("browser_start", {}),
    }
    if not isinstance(page_evidence, Mapping):
        return
    data["challenge_stalled_fresh_session"] = (
        used_fresh_run_session and not run_ok and composition_challenge_carrier(page_evidence) is not None
    )


def _same_run_page_evidence_for_result(ctx: EmberContext, run_id: str) -> dict[str, Any] | None:
    evidence = ctx.composition_page_evidence
    if not isinstance(evidence, dict):
        return None
    if not post_run_inspection_cleanly_matches(evidence, run_id):
        return None
    redacted = _redact_codeblock_value(ctx, evidence)
    return dict(redacted) if isinstance(redacted, dict) else None


def _artifact_file_name(artifact: Artifact) -> str:
    return artifact_filename_from_uri(artifact.uri) or artifact.artifact_id


def _artifact_suffix(artifact: Artifact) -> str:
    return os.path.splitext(_artifact_file_name(artifact))[1].lower()


def _parquet_shape(content: bytes) -> tuple[int, tuple[str, ...] | None]:
    """The row count and the columns with no value in any row, from the file's footer alone."""
    metadata = pq.read_metadata(io.BytesIO(content))
    if not metadata.num_rows:
        return 0, None
    filled = {
        column.path_in_schema
        for group in map(metadata.row_group, range(metadata.num_row_groups))
        for column in map(group.column, range(metadata.num_columns))
        if (stats := column.statistics) is None or not stats.has_null_count or stats.null_count < column.num_values
    }
    # A list or object column is stored as one path per leaf, each under the column's own name.
    empty = tuple(
        name
        for name in metadata.schema.to_arrow_schema().names
        if not any(path == name or path.startswith(f"{name}.") for path in filled)
    )
    return metadata.num_rows, empty or None


async def _read_registered_download_text(suffix: str, content: bytes) -> DocumentText | RegisteredDownloadTextError:
    if suffix != ".pdf":
        try:
            text = content.removeprefix(codecs.BOM_UTF8).decode("utf-8")
        except UnicodeDecodeError:
            return "not_utf8"
        return {
            "text": text,
            "page_count": None,
            "char_count": len(text),
            "truncated": False,
            "text_layer_problem": None,
        }
    stats = PdfExtractStats()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "document.pdf"
        await asyncio.to_thread(path.write_bytes, content)
        try:
            text, problem = await read_pdf_text_layer(
                _REGISTERED_DOWNLOAD_PARSE_IDENTIFIER,
                str(path),
                stats=stats,
                executor=_REGISTERED_DOWNLOAD_PARSE_EXECUTOR,
            )
        except PDFParsingError:
            return "parse_failed"
    return {
        "text": text,
        "page_count": stats.page_count,
        "char_count": len(text),
        "truncated": stats.truncated,
        "text_layer_problem": problem,
    }


def _collect_downloaded_artifact_ids(
    block_outputs_by_label: Mapping[str, Any], *, generated: frozenset[str]
) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for output in block_outputs_by_label.values():
        if not isinstance(output, dict):
            continue
        raw = output.get("downloaded_file_artifact_ids")
        if not isinstance(raw, list):
            continue
        for artifact_id in raw:
            if (
                isinstance(artifact_id, str)
                and artifact_id
                and artifact_id not in seen
                and artifact_id not in generated
            ):
                seen.add(artifact_id)
                ordered.append(artifact_id)
    return ordered


async def _fetch_registered_download_artifacts(
    *,
    run_id: str,
    organization_id: str,
    downloaded_artifact_ids: Sequence[str] | None,
    generated_artifact_ids: frozenset[str],
) -> list[Artifact]:
    # The run's own download artifact ids are same-run by construction, so keying off them
    # avoids depending on the DOWNLOAD row's workflow_run_id stamp across repair-iteration run ids.
    if downloaded_artifact_ids:
        artifacts = await app.DATABASE.artifacts.get_artifacts_by_ids(
            list(dict.fromkeys(downloaded_artifact_ids)),
            organization_id=organization_id,
        )
        by_id = {
            artifact.artifact_id: artifact
            for artifact in artifacts
            if artifact.artifact_type == ArtifactType.DOWNLOAD and artifact.artifact_id not in generated_artifact_ids
        }
        return [by_id[artifact_id] for artifact_id in dict.fromkeys(downloaded_artifact_ids) if artifact_id in by_id]
    result = await app.DATABASE.artifacts.get_artifacts_for_run(
        run_id,
        organization_id=organization_id,
        artifact_types=[ArtifactType.DOWNLOAD],
    )
    if not isinstance(result, list):
        return []
    return [artifact for artifact in result if artifact.artifact_id not in generated_artifact_ids]


async def _capture_registered_artifact_evidence(
    ctx: EmberContext,
    *,
    run_id: str,
    organization_id: str,
    downloaded_artifact_ids: Sequence[str] | None = None,
    generated_artifact_ids: frozenset[str] = frozenset(),
    withhold_text: bool = False,
) -> None:
    try:
        artifacts = await _fetch_registered_download_artifacts(
            run_id=run_id,
            organization_id=organization_id,
            downloaded_artifact_ids=downloaded_artifact_ids,
            generated_artifact_ids=generated_artifact_ids,
        )
    except Exception:
        LOG.debug("Registered-artifact evidence fetch failed", run_id=run_id, exc_info=True)
        artifacts = []
    entries: list[RegisteredArtifactEntry] = []
    notices: list[str] = []
    documents = [artifact for artifact in artifacts if _artifact_suffix(artifact) in SUPPORTED_DOCUMENT_EXTENSIONS]
    parquet_files = [artifact for artifact in artifacts if _artifact_suffix(artifact) == ".parquet"]
    if len(documents) > _MAX_REGISTERED_ARTIFACTS:
        notices.append(DOWNLOAD_TEXT_PAST_FILE_LIMIT)
    readable_ids = {
        artifact.artifact_id
        for artifact in (*documents[:_MAX_REGISTERED_ARTIFACTS], *parquet_files[:_MAX_REGISTERED_ARTIFACTS])
    }
    total_chars = 0
    stopped: str | None = None
    for artifact in artifacts:
        suffix = _artifact_suffix(artifact)
        is_parquet = suffix == ".parquet"
        entry = RegisteredArtifactEntry(artifact_id=artifact.artifact_id, file_name=_artifact_file_name(artifact))
        if artifact.artifact_id not in readable_ids:
            entries.append(entry)
            continue
        if withhold_text and not is_parquet:
            append_omission_notice(notices, DOWNLOAD_TEXT_WITHHELD)
            entries.append(entry)
            continue
        if stopped is None and ctx.ember_total_timeout_exceeded:
            stopped = DOWNLOAD_TEXT_AFTER_TIME_LIMIT
        skipped = stopped
        if skipped is None and not is_parquet and total_chars >= _MAX_REGISTERED_ARTIFACT_TEXT_CHARS:
            skipped = DOWNLOAD_TEXT_PAST_CHAR_LIMIT
        if (
            skipped is None
            and isinstance(artifact.file_size, int)
            and artifact.file_size > _MAX_REGISTERED_ARTIFACT_BYTES
        ):
            skipped = DOWNLOAD_TEXT_OVER_SIZE_LIMIT
        if skipped is not None:
            append_omission_notice(notices, skipped)
            entries.append(entry)
            continue
        try:
            artifact_bytes = await app.ARTIFACT_MANAGER.retrieve_artifact(artifact)
        except Exception:
            LOG.debug("Registered-artifact retrieve failed", artifact_id=artifact.artifact_id, exc_info=True)
            artifact_bytes = None
        if artifact_bytes is None:
            entries.append(replace(entry, error="unavailable"))
            continue
        if len(artifact_bytes) > _MAX_REGISTERED_ARTIFACT_BYTES:
            append_omission_notice(notices, DOWNLOAD_TEXT_OVER_SIZE_LIMIT)
            entries.append(entry)
            continue
        try:
            if is_parquet:
                row_count, empty_columns = _parquet_shape(artifact_bytes)
                entries.append(replace(entry, row_count=row_count, empty_columns=empty_columns))
                continue
            read = await _read_registered_download_text(suffix, artifact_bytes)
        except FileParseTimeout:
            # ponytail: the timed-out parse thread keeps running, so later files are not parsed behind it.
            entries.append(replace(entry, error="parse_timeout"))
            stopped = DOWNLOAD_TEXT_AFTER_PARSE_TIMEOUT
            continue
        except Exception as exc:
            LOG.warning(
                "Registered-download text read failed",
                artifact_id=artifact.artifact_id,
                error_type=type(exc).__name__,
            )
            read = "parse_failed"
        if not isinstance(read, dict):
            entries.append(replace(entry, error=read))
            continue
        text = scrub_secrets_from_text(ctx, read["text"])
        char_count = len(text)
        truncated = read["truncated"]
        remaining = _MAX_REGISTERED_ARTIFACT_TEXT_CHARS - total_chars
        if len(text) > remaining:
            append_omission_notice(notices, DOWNLOAD_TEXT_PAST_CHAR_LIMIT)
            text = text[:remaining]
            truncated = True
        total_chars += len(text)
        entries.append(
            replace(
                entry,
                text=text,
                page_count=read["page_count"],
                char_count=char_count,
                truncated=truncated,
                text_layer_problem=read["text_layer_problem"],
            )
        )
    if downloaded_artifact_ids:
        entries_by_id = {entry.artifact_id: entry for entry in entries}
        entries = [
            entries_by_id.get(artifact_id)
            or RegisteredArtifactEntry(artifact_id=artifact_id, file_name=None, error="unavailable")
            for artifact_id in dict.fromkeys(downloaded_artifact_ids)
            if artifact_id not in generated_artifact_ids
        ]
    if entries or notices:
        ctx.registered_artifact_evidence = RegisteredArtifactEvidence(
            entries=tuple(entries), workflow_run_id=run_id, omission_notices=tuple(notices)
        )


# The failure this enrichment describes is often a wedged page, so its own reads need a
# ceiling: page.evaluate has no action timeout, and hanging here would cancel the whole tool
# and lose the run failure that was already recorded.
_OBSERVED_LOCATOR_BUDGET_SECONDS = 8.0


class AuthoredLocatorObservationRow(TypedDict):
    authored_selector: str
    match_count: NotRequired[int]
    match_index: NotRequired[Literal[0]]
    observed_candidates: NotRequired[list[str]]
    unobserved_reason: NotRequired[BuildTestPacketLocatorUnobservedReason]


def _unobserved_locator_row(
    selector: str,
    reason: BuildTestPacketLocatorUnobservedReason,
) -> AuthoredLocatorObservationRow:
    return {"authored_selector": selector, "unobserved_reason": reason}


def _failed_block_code(workflow: Workflow, failed_result: Mapping[str, Any] | None) -> str | None:
    """The selected failed row's authored code, read from the definition rather than the run row.

    ``run_blocks`` works with workflow_run_block rows, which carry status and output but no code.
    A missing label cannot be correlated to definition code, so it must not fall through to a
    later failed row whose locators belong to a different failure.
    """
    if failed_result is None:
        return None
    failed_label = failed_result.get("label")
    if not isinstance(failed_label, str) or not failed_label:
        return None
    code_inputs = _selected_code_security_inputs(
        _workflow_definition_blocks_for_code_security(workflow.workflow_definition),
        selected_labels={failed_label},
    )
    return next((code_input.code for code_input in code_inputs if code_input.code), None)


def _authored_literal_locator_selectors(code: str) -> list[str]:
    """Every literal ``page.locator("...")`` the block names, ordered by source position.

    ``ast.walk`` is breadth-first, so a nested locator would otherwise surface after a later
    shallow one and the observations would not read in the order the block does.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    found: dict[str, tuple[int, int]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        selector = _literal_locator_selector(node)
        if selector and selector not in found:
            found[selector] = (node.lineno, node.col_offset)
    return sorted(found, key=lambda selector: found[selector])


async def _observe_authored_locators(
    ctx: AgentContext,
    *,
    run_session_id: str | None,
    failed_block_code: str | None,
    worker_owned: bool = False,
    observation_deadline_exceeded: bool = False,
) -> list[AuthoredLocatorObservationRow] | None:
    """Resolve the failed block's own literal locators against the page the run ended on.

    Reports the count and the identities the page carried. It does not rank them or pick a
    replacement; the repair remains the model's.
    """
    if not failed_block_code:
        return None
    selectors = _authored_literal_locator_selectors(failed_block_code)
    if not selectors:
        return []
    if worker_owned:
        return [_unobserved_locator_row(selector, "worker_owned_run") for selector in selectors]
    if observation_deadline_exceeded:
        return [_unobserved_locator_row(selector, "observation_deadline_exceeded") for selector in selectors]
    if run_session_id is None:
        return [_unobserved_locator_row(selector, "run_browser_unavailable") for selector in selectors]

    collected: dict[str, AuthoredLocatorObservationRow] = {}

    async def _observe() -> BuildTestPacketLocatorUnobservedReason | None:
        try:
            browser_state = await resolve_persistent_browser_state(
                session_id=run_session_id,
                organization_id=ctx.organization_id,
            )
        except Exception:
            LOG.debug("Run browser was unavailable for authored-locator observation", exc_info=True)
            return "run_browser_unavailable"
        if browser_state is None:
            return "run_browser_unavailable"
        record_attached_browser_driver(ctx, run_session_id, browser_state)
        # Creating one would count every authored selector against a blank page, so a run whose
        # page has since closed would report as a dead locator rather than an unobserved one.
        try:
            page = await browser_state.get_working_page()
        except Exception:
            LOG.debug("Run page was unavailable for authored-locator observation", exc_info=True)
            return "run_page_unavailable"
        if page is None:
            return "run_page_unavailable"
        for selector in selectors:
            try:
                # Playwright's own engines (text=, :has-text, >> nth=) are exactly the locators most
                # likely to be the failure, and querySelectorAll cannot parse them.
                locator = page.locator(selector)
                match_count = await locator.count()
            except Exception:  # noqa: BLE001 - optional locator evidence must not replace the run failure
                # This is optional enrichment after the run failure was recorded. Preserve that
                # failure across browser/transport errors; cancellation and control flow inherit
                # from BaseException and still propagate.
                collected[selector] = _unobserved_locator_row(selector, "locator_resolution_failed")
                continue
            if not isinstance(match_count, int) or isinstance(match_count, bool) or match_count < 0:
                collected[selector] = _unobserved_locator_row(selector, "locator_resolution_failed")
                continue
            if match_count == 0:
                collected[selector] = {"authored_selector": selector, "match_count": 0}
                continue
            try:
                raw_candidates = await locator.nth(0).evaluate(
                    resolved_locator_selector_candidates_expression(selector)
                )
            except Exception:  # noqa: BLE001 - optional identity evidence must not replace the run failure
                # Identity collection is the same optional seam as resolution above: an ordinary
                # read failure is typed absence, while cancellation still escapes this handler.
                collected[selector] = _unobserved_locator_row(selector, "identity_read_failed")
                continue
            candidates: list[str] = []
            for candidate in raw_candidates if isinstance(raw_candidates, list) else []:
                if not isinstance(candidate, Mapping):
                    continue
                candidate_selector = candidate.get("selector")
                if isinstance(candidate_selector, str) and candidate_selector and candidate_selector not in candidates:
                    candidates.append(candidate_selector)
            if not candidates:
                collected[selector] = _unobserved_locator_row(selector, "identity_read_failed")
                continue
            collected[selector] = {
                "authored_selector": selector,
                "match_count": match_count,
                "match_index": 0,
                "observed_candidates": candidates,
            }
        return None

    incomplete_reason: BuildTestPacketLocatorUnobservedReason | None = None
    try:
        incomplete_reason = await asyncio.wait_for(_observe(), timeout=_OBSERVED_LOCATOR_BUDGET_SECONDS)
    except TimeoutError:
        # Partial results are kept: a timeout or a wedged browser is itself a fact about the page,
        # and discarding what was already read would report the attempt as never made.
        LOG.debug("Observing authored locators after the run did not finish", exc_info=True)
        incomplete_reason = "observation_deadline_exceeded"
    return [
        collected.get(selector) or _unobserved_locator_row(selector, incomplete_reason or "locator_resolution_failed")
        for selector in selectors
    ]


async def _capture_and_store_post_run_page(
    ctx: EmberContext,
    *,
    run_session_id: str,
    run_id: str,
    current_url: str,
) -> BuildTestPacketPageCapture:
    """A failed or hollow capture neutralizes stale evidence to None only when it would not cleanly match
    this run_id, so the matcher's destructive clear cannot fire on the pending failure-string context."""
    evidence, observed_session_id, _, captured_frame = await _read_run_session_page_evidence(
        ctx, run_session_id=run_session_id, current_url=current_url
    )
    if evidence is not None and repair_page_evidence_is_admissible(evidence):
        # Scrubbing is keyed to the values themselves, not to who ran: a run that fills no
        # credential can still read a page an earlier run filled one into.
        evidence = scrub_secrets_from_structure(ctx, evidence)
        _, preserved_stored_evidence = store_post_run_page_evidence(
            ctx,
            evidence,
            run_id=run_id,
            current_url=current_url,
            source_browser_session_id=observed_session_id,
            run_browser_session_id=run_session_id,
        )
        same_run_stored_evidence = _same_run_page_evidence_for_result(ctx, run_id)
        if captured_frame is not None and not preserved_stored_evidence and same_run_stored_evidence is not None:
            enqueue_screenshot(
                ctx,
                captured_frame.b64,
                provenance=ScreenshotProvenance(
                    source_tool="post_run_page_capture",
                    captured_url=captured_frame.captured_url,
                    observation_step=None,
                    browser_session_id=captured_frame.browser_session_id,
                    workflow_run_id=run_id,
                    action_relation=ScreenshotActionRelation.WORKFLOW_RUN_RESULT,
                    dispatch_url=captured_frame.dispatch_url,
                    dispatch_browser_session_id=captured_frame.dispatch_browser_session_id,
                    producer_browser_session_id=captured_frame.producer_browser_session_id,
                    session_binding=captured_frame.session_binding,
                    viewport_css_px=captured_frame.viewport_css_px,
                ),
                captured_at=captured_frame.captured_at,
            )
        stored_capture = post_run_page_capture_from_result(
            {"workflow_run_id": run_id, "browser_session_id": run_session_id},
            same_run_stored_evidence,
        )
        return stored_capture or BuildTestPacketPageCapture(status="unavailable", omission="page_capture_unavailable")
    if not post_run_inspection_cleanly_matches(ctx.composition_page_evidence, run_id):
        ctx.composition_page_evidence = None
    return BuildTestPacketPageCapture(status="unavailable", omission="page_capture_unavailable")


def _pre_run_baseline_is_provenance_valid(evidence: Mapping[str, Any] | None) -> bool:
    """Pre-dispatch scout evidence carries no run stamp; post-run evidence from a prior turn does.
    Pinning the latter as this run's baseline would let a stale page launder a confirm, so reject it."""
    if not isinstance(evidence, Mapping):
        return False
    if evidence.get("observed_after_workflow_run") is True:
        return False
    return not evidence.get("workflow_run_id")


def _select_terminal_page_artifact(artifacts: Sequence[Artifact]) -> Artifact | None:
    for artifact_type in _POST_RUN_PAGE_HTML_ARTIFACT_TYPES:
        family = [artifact for artifact in artifacts if artifact.artifact_type == artifact_type]
        if family:
            return max(family, key=lambda artifact: (artifact.created_at, artifact.artifact_id))
    return None


def _workflow_requires_terminal_artifact_redaction(workflow: Workflow | None) -> bool:
    if workflow is None:
        return True
    return any(is_sensitive_workflow_parameter(parameter) for parameter in _workflow_parameters(workflow))


def _origin_registry_contains_sensitive_values(
    registry: OriginRunRedactionRegistry | None,
    workflow_run_id: str,
) -> bool:
    return registry is not None and registry.workflow_run_id == workflow_run_id and registry.contains_sensitive_values


def _origin_run_secrets_unregistered(registry: OriginRunRedactionRegistry | None, workflow_run_id: str) -> bool:
    """Whether the run carried secrets the scrubber has not been given, which is the case until the
    worker's terminal handoff arrives."""
    return (
        registry is not None
        and registry.workflow_run_id == workflow_run_id
        and registry.contains_sensitive_values
        and not registry.contains_all_sensitive_values
    )


def _unmark_leavable_run(ctx: EmberContext, workflow_run_id: str) -> None:
    marks = ctx.budget_expiry_state.leavable_run_ids
    marks[:] = [run_id for run_id in marks if run_id != workflow_run_id]


def _backstop_may_leave_run_running(
    turn_deadline: asyncio.Timeout | None, budget_state: BudgetExpiryState, workflow_run_id: str
) -> bool:
    """Whether the turn's own backstop, not a Stop, ended the wait on the run the poll marked leavable."""
    return turn_deadline is not None and turn_deadline.expired() and workflow_run_id in budget_state.leavable_run_ids


def _sensitive_parameter_keys_requiring_resolved_values(workflow: Workflow) -> list[str]:
    return [
        parameter.key
        for parameter in _workflow_parameters(workflow)
        if is_sensitive_workflow_parameter(parameter)
        and not (
            isinstance(parameter, WorkflowParameter)
            and parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
        )
    ]


def _mutable_redaction_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _mutable_redaction_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_mutable_redaction_value(item) for item in value]
    if isinstance(value, frozenset):
        return [_mutable_redaction_value(item) for item in value]
    return value


async def _fetch_dispatched_terminal_page_evidence(
    *,
    run_id: str,
    organization_id: str,
    current_url: str,
    workflow: Workflow | None,
    origin_redaction_registry: OriginRunRedactionRegistry | None,
) -> dict[str, Any] | None:
    # Persisted HTML is untrusted. A sensitive workflow requires the active producer's serialized
    # parameter registry, structurally bound to this exact run, before artifact bytes are read.
    matching_registry = (
        origin_redaction_registry
        if origin_redaction_registry is not None and origin_redaction_registry.workflow_run_id == run_id
        else None
    )
    origin_redaction_parameters = matching_registry.parameters if matching_registry is not None else None
    artifact_redaction_parameters = None
    if matching_registry is not None:
        artifact_redaction_parameters = matching_registry.artifact_parameters or matching_registry.parameters
    if workflow is None or (
        _workflow_requires_terminal_artifact_redaction(workflow)
        and (
            not origin_redaction_parameters
            or matching_registry is None
            or not matching_registry.contains_all_sensitive_values
        )
    ):
        return None
    try:
        result = await app.DATABASE.artifacts.get_artifacts_for_run(
            run_id,
            organization_id=organization_id,
            artifact_types=list(_POST_RUN_PAGE_HTML_ARTIFACT_TYPES),
        )
    except Exception:
        LOG.debug("Dispatched terminal page artifact fetch failed", run_id=run_id, exc_info=True)
        return None
    artifacts = result if isinstance(result, list) else []
    latest = _select_terminal_page_artifact(artifacts)
    if latest is None:
        return None
    file_size = latest.file_size
    if isinstance(file_size, int) and file_size > _MAX_REGISTERED_ARTIFACT_BYTES:
        return None
    try:
        artifact_bytes = await app.ARTIFACT_MANAGER.retrieve_artifact(latest)
    except Exception:
        LOG.debug("Dispatched terminal page retrieve failed", artifact_id=latest.artifact_id, exc_info=True)
        return None
    if not artifact_bytes or len(artifact_bytes) > _MAX_REGISTERED_ARTIFACT_BYTES:
        return None
    if artifact_bytes.startswith(_ZIP_MAGIC_PREFIXES):
        return None
    # Cut before redaction: a registered value whose first 1-7 characters land on the cut is not caught, because
    # the redactor only recognises a dangling prefix of 8 or more characters.
    raw_html = artifact_bytes.decode("utf-8", errors="ignore")[:_MAX_POST_RUN_PAGE_HTML_CHARS]
    scrubbed_html = (
        app.AGENT_FUNCTION.redact_codeblock_parameter_values(
            raw_html,
            _mutable_redaction_value(artifact_redaction_parameters),
            max_disclosure_chars=_MAX_POST_RUN_PAGE_HTML_CHARS,
        )
        if artifact_redaction_parameters
        else raw_html
    )
    if not isinstance(scrubbed_html, str) or not scrubbed_html:
        # The HTML is cut to the budget before redaction, so a refusal here is never about size. The size is not
        # logged because the refused parameters cannot vouch that it differs from a registered value.
        LOG.warning(
            "ember_model_facing_result_withheld",
            tool_name="post_run_page_html",
            reason="redaction_unavailable",
        )
        return None
    try:
        evidence = await asyncio.wait_for(
            asyncio.to_thread(
                parse_composition_html,
                scrubbed_html,
                inspected_url=current_url,
                current_url=current_url,
            ),
            timeout=_POST_RUN_PAGE_PARSE_TIMEOUT_SECONDS,
        )
    except Exception:
        LOG.debug("Dispatched terminal page parse failed", run_id=run_id, exc_info=True)
        return None
    return evidence if isinstance(evidence, dict) else None


async def _capture_dispatched_terminal_page_evidence(
    ctx: EmberContext,
    *,
    workflow: Workflow | None = None,
    run_id: str,
    run_session_id: str,
    organization_id: str,
    current_url: str,
    origin_redaction_registry: OriginRunRedactionRegistry | None = None,
) -> None:
    """Read the run's own browser session first; the worker HTML artifact is only a fallback because
    its presence never proved the run had reached its terminal page."""
    if _pre_run_baseline_is_provenance_valid(ctx.composition_page_evidence):
        _pin_pre_run_page_reference(ctx, run_id)
    source = "cdp_run_session"
    evidence, source_session_id, _, captured_frame = await _read_run_session_page_evidence(
        ctx, run_session_id=run_session_id, current_url=current_url
    )
    # A capture that landed on a substituted session can still look usable (a blank replacement page
    # satisfies the schema check), and stamping it honestly would then refuse it, leaving the run with
    # nothing. The worker artifact is the run's own page, so prefer it over any foreign-session read.
    if (
        evidence is None
        or source_session_id != run_session_id
        or not _dispatched_terminal_page_evidence_is_usable(evidence)
    ):
        source = "worker_artifact"
        captured_frame = None
        source_session_id = run_session_id
        evidence = await _fetch_dispatched_terminal_page_evidence(
            run_id=run_id,
            organization_id=organization_id,
            current_url=current_url,
            workflow=workflow or ctx.last_workflow,
            origin_redaction_registry=origin_redaction_registry,
        )
    if evidence is None or not _dispatched_terminal_page_evidence_is_usable(evidence):
        return
    evidence = scrub_secrets_from_structure(ctx, evidence)
    _, preserved_stored_evidence = store_post_run_page_evidence(
        ctx,
        evidence,
        run_id=run_id,
        current_url=current_url,
        source_browser_session_id=source_session_id,
        run_browser_session_id=run_session_id,
    )
    if captured_frame is not None and not preserved_stored_evidence:
        enqueue_screenshot(
            ctx,
            captured_frame.b64,
            provenance=ScreenshotProvenance(
                source_tool="dispatched_terminal_page_capture",
                captured_url=captured_frame.captured_url,
                observation_step=None,
                browser_session_id=captured_frame.browser_session_id,
                workflow_run_id=run_id,
                action_relation=ScreenshotActionRelation.WORKFLOW_RUN_RESULT,
                dispatch_url=captured_frame.dispatch_url,
                dispatch_browser_session_id=captured_frame.dispatch_browser_session_id,
                producer_browser_session_id=captured_frame.producer_browser_session_id,
                session_binding=captured_frame.session_binding,
                viewport_css_px=captured_frame.viewport_css_px,
            ),
            captured_at=captured_frame.captured_at,
        )
    LOG.info(
        "ember_dispatched_terminal_page_evidence_captured",
        workflow_run_id=run_id,
        dispatch_to_worker=True,
        bounded_page_schema=has_bounded_page_schema(evidence),
        source=source,
        source_browser_session_id=source_session_id,
        stored=not preserved_stored_evidence,
    )


def _dispatched_terminal_page_evidence_is_usable(evidence: dict[str, Any]) -> bool:
    return has_bounded_page_schema(evidence) or bool(page_evidence_prose_text(evidence).strip())


def _ephemeral_input_values_by_parameter_key(
    code_artifact_metadata: object,
    scout_trajectory: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Resolve private scout values only through an explicit model-submitted identity binding."""
    metadata_rows = code_artifact_metadata.values() if isinstance(code_artifact_metadata, Mapping) else ()
    values_by_input_id = {
        str(interaction.get("input_id") or "").strip(): interaction.get("input_value")
        for interaction in scout_trajectory
        if str(interaction.get("input_id") or "").strip() and isinstance(interaction.get("input_value"), str)
    }
    resolved: dict[str, Any] = {}
    for metadata in metadata_rows:
        if not isinstance(metadata, Mapping):
            continue
        bindings = metadata.get("input_bindings")
        if not isinstance(bindings, list):
            continue
        for binding in bindings:
            if not isinstance(binding, Mapping):
                continue
            parameter_key = str(binding.get("parameter_key") or "").strip()
            input_id = str(binding.get("input_id") or "").strip()
            if parameter_key and input_id in values_by_input_id and parameter_key not in resolved:
                resolved[parameter_key] = values_by_input_id[input_id]
    return resolved


def _origin_by_key(
    origin_parameters: Sequence[tuple[WorkflowParameter, WorkflowRunParameter]],
) -> dict[str, tuple[WorkflowParameter, WorkflowRunParameter]]:
    return {parameter.key: (parameter, run_parameter) for parameter, run_parameter in origin_parameters}


def _reusable_origin_value(
    wp: WorkflowParameter,
    origin_by_key: Mapping[str, tuple[WorkflowParameter, WorkflowRunParameter]],
    *,
    origin_is_copilot_run: bool,
) -> bool | int | float | str | dict | list | None:
    origin = origin_by_key.get(wp.key)
    if origin is None or wp.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID:
        return None
    origin_parameter, origin_run_parameter = origin
    if origin_parameter.workflow_parameter_type != wp.workflow_parameter_type:
        return None
    value = origin_run_parameter.value
    # The origin's own default is not a value anyone supplied, and must not override the current one.
    if value in ("", SCRUBBED_VALUE) or value == origin_parameter.default_value:
        return None
    # A Copilot test run stores the placeholder it ran with; reusing it would hide an unbound input.
    if origin_is_copilot_run and value == _placeholder_for_parameter_type(wp.workflow_parameter_type):
        return None
    return value


async def reusable_origin_input_keys(ctx: EmberContext) -> list[str]:
    if not ctx.repair_origin_input_values:
        return []
    try:
        snapshot = await _select_execution_snapshot(ctx, [], allow_prior_draft=False)
    except Exception as exc:
        LOG.warning(
            "ember_reusable_origin_input_keys_unavailable",
            workflow_id=ctx.workflow_id,
            error_type=type(exc).__name__,
        )
        return []
    if snapshot is None:
        return []
    origin_by_key = _origin_by_key(ctx.repair_origin_input_values)
    return [
        wp.key
        for wp in snapshot.workflow_parameters
        if _reusable_origin_value(wp, origin_by_key, origin_is_copilot_run=ctx.repair_origin_is_copilot_run) is not None
    ]


def _resolve_run_data_and_unbound_keys(
    all_workflow_params: Sequence[WorkflowParameter],
    user_params: Mapping[str, Any],
    *,
    ephemeral_input_values: Mapping[str, Any] | None = None,
    origin_parameters: Sequence[tuple[WorkflowParameter, WorkflowRunParameter]] = (),
    origin_is_copilot_run: bool = False,
) -> tuple[dict[str, Any], list[str], list[str], list[EmberTestInput]]:
    data: dict[str, Any] = {}
    unbound: list[str] = []
    reused: list[str] = []
    sources: list[EmberTestInput] = []
    origin_by_key = _origin_by_key(origin_parameters)
    for wp in all_workflow_params:
        if wp.key in user_params:
            value = user_params[wp.key]
            data[wp.key] = value
            # Labels follow what prepare_workflow stores for this value, not the request shape.
            if value is None and wp.default_value is not None:
                sources.append({"key": wp.key, "source": "default"})
            elif WorkflowService._is_optional_credential_parameter(wp) and WorkflowService._is_missing_required_value(
                wp, value
            ):
                sources.append({"key": wp.key, "source": "placeholder"})
            else:
                sources.append({"key": wp.key, "source": "copilot"})
            continue
        if ephemeral_input_values is not None and wp.key in ephemeral_input_values:
            data[wp.key] = ephemeral_input_values[wp.key]
            sources.append({"key": wp.key, "source": "page"})
            continue
        origin_value = _reusable_origin_value(wp, origin_by_key, origin_is_copilot_run=origin_is_copilot_run)
        if origin_value is not None:
            data[wp.key] = origin_value
            reused.append(wp.key)
            sources.append(
                {"key": wp.key, "source": "earlier_run", "sourceRunId": origin_by_key[wp.key][1].workflow_run_id}
            )
            continue
        if wp.default_value is not None and wp.default_value != "":
            data[wp.key] = wp.default_value
            sources.append({"key": wp.key, "source": "default"})
            continue
        sources.append({"key": wp.key, "source": "placeholder"})
        # An at-will credential is optional for the test run, so it gets neither a placeholder nor an unbound marker.
        if WorkflowService._is_optional_credential_parameter(wp):
            continue
        placeholder = _placeholder_for_parameter_type(wp.workflow_parameter_type)
        if placeholder is not None:
            data[wp.key] = placeholder
            LOG.info(
                "Auto-filled missing workflow parameter for ember test run",
                parameter_key=wp.key,
                parameter_type=str(wp.workflow_parameter_type),
            )
        unbound.append(wp.key)
    return data, unbound, reused, sources


def _credential_secret_field_values(
    credential: PasswordCredential | CreditCardCredential | SecretCredential,
) -> list[str]:
    # Username, holder name, brand, expiry, billing fields and secret label stay out: they are not secret fields.
    if isinstance(credential, SecretCredential):
        return [credential.secret_value]
    if isinstance(credential, PasswordCredential):
        values = [credential.password, credential.totp]
    else:
        values = [credential.card_number, credential.card_cvv]
    values.extend((credential.metadata or {}).values())
    return [value for value in values if value]


async def _bind_origin_run_redaction_registry(
    ctx: EmberContext,
    *,
    workflow_run_id: str,
    parameter_values: Mapping[str, Any],
    credential_ids: Sequence[str],
    sensitive_parameter_keys: Sequence[str],
    run_session_id: str | None = None,
    can_make_password: bool = False,
) -> OriginRunRedactionRegistry:
    # The model-disclosure registry is a sensitive-value scrub set, not a copy of the run request.
    # Persisted worker HTML retains the pre-existing, broader all-parameter redaction set without
    # registering capability references as hidden values.
    serialized_artifact_parameters = app.AGENT_FUNCTION.serialize_codeblock_parameters(dict(parameter_values))
    sensitive_parameter_values = {
        key: parameter_values[key] for key in sensitive_parameter_keys if key in parameter_values
    }
    serialized = app.AGENT_FUNCTION.serialize_codeblock_parameters(sensitive_parameter_values)
    secret_field_values = list(string_leaves(sensitive_parameter_values))
    sensitive_values_complete = all(key in parameter_values and key in serialized for key in sensitive_parameter_keys)
    awaiting_runtime_secret_values = False
    credential_parameters: dict[str, Any] = {}
    for index, credential_id in enumerate(credential_ids):
        if credential_id.startswith(LEGACY_BITWARDEN_PARAM_ID_PREFIX):
            # The worker reads a Bitwarden item itself, so its values arrive with the terminal handoff.
            sensitive_values_complete = False
            continue
        await app.AGENT_FUNCTION.enforce_credential_use(
            ctx.organization_id,
            credential_id,
            workflow_run_id=workflow_run_id,
        )
        try:
            db_credential = await app.DATABASE.credentials.get_credential(
                credential_id,
                organization_id=ctx.organization_id,
            )
            if db_credential is None:
                sensitive_values_complete = False
                continue
            vault_type = db_credential.vault_type or CredentialVaultType.BITWARDEN
            credential_service = app.CREDENTIAL_VAULT_SERVICES.get(vault_type)
            if credential_service is None:
                sensitive_values_complete = False
                continue
            credential_item = await credential_service.get_credential_item(db_credential)
            credential_item = await app.AGENT_FUNCTION.process_registered_credential_item(
                workflow_run_id=workflow_run_id,
                db_credential=db_credential,
                credential_item=credential_item,
            )
            credential = credential_item.credential
            secret_field_values.extend(_credential_secret_field_values(credential))
            # TOTP routing metadata identifies a retrieval capability; it is not the runtime OTP.
            # Registering it as a hidden value would hide ordinary text such as an identifier named ``totp_input``.
            credential_parameters[f"copilot_run_credential_{index}"] = credential.model_dump(
                exclude_none=True,
                exclude={"totp_identifier", "totp_type"},
            )
            # A code block can mint or poll an OTP after parameter binding. Keep disclosure closed
            # until the terminal run context has supplied the exact values it actually generated.
            awaiting_runtime_secret_values = awaiting_runtime_secret_values or bool(
                getattr(db_credential, "totp_identifier", None)
                or getattr(credential, "totp", None)
                or getattr(credential, "totp_identifier", None)
            )
        except Exception:
            sensitive_values_complete = False
            LOG.warning(
                "Origin-run credential redaction registry could not be completed",
                workflow_run_id=workflow_run_id,
                credential_id=credential_id,
                exc_info=True,
            )
    if credential_parameters:
        serialized_credentials = app.AGENT_FUNCTION.codeblock_credential_redaction_parameters(
            app.AGENT_FUNCTION.serialize_codeblock_parameters(credential_parameters), set(credential_parameters)
        )
        if set(serialized_credentials) != set(credential_parameters):
            sensitive_values_complete = False
        serialized.update(serialized_credentials)
        serialized_artifact_parameters.update(serialized_credentials)
    # Secrets the worker resolves itself (an aws_secret, a vault credential) are never in the dispatch
    # data; the terminal handoff carries them, so an incomplete registry waits for it.
    awaiting_runtime_secret_values = awaiting_runtime_secret_values or not sensitive_values_complete
    registry = OriginRunRedactionRegistry(
        workflow_run_id=workflow_run_id,
        parameters=dict(serialized),
        contains_sensitive_values=bool(sensitive_parameter_keys or credential_ids),
        contains_all_sensitive_values=not awaiting_runtime_secret_values,
        # A password that the run makes for an account is known only from the handoff.
        awaiting_runtime_secret_values=awaiting_runtime_secret_values or can_make_password,
        artifact_parameters=dict(serialized_artifact_parameters),
        secret_field_values=tuple(dict.fromkeys(secret_field_values)),
        browser_session_id=run_session_id,
    )
    ctx.origin_run_redaction_registry = registry
    if registry.contains_sensitive_values:
        register_secret_scrub_values_from_structure(ctx, registry.parameters)
    for value in registry.secret_field_values:
        register_secret_field_value(ctx, value, session_id=run_session_id)
    return registry


async def _complete_origin_run_redaction_registry_from_runtime(
    ctx: EmberContext,
    workflow_run_id: str,
    registry: OriginRunRedactionRegistry | None = None,
) -> OriginRunRedactionRegistry | None:
    """Import the terminal run's exact runtime secrets before admitting structured page reads."""
    registry = registry or getattr(ctx, "origin_run_redaction_registry", None)
    if registry is None or registry.workflow_run_id != workflow_run_id or not registry.awaiting_runtime_secret_values:
        return registry

    runtime_secret_values = await consume_ember_runtime_secret_values(
        organization_id=ctx.organization_id,
        workflow_run_id=workflow_run_id,
    )
    if runtime_secret_values is None:
        # The run still owes these values, so tool calls on its browser stay withheld.
        LOG.warning("Ember origin-run runtime secret handoff missing", workflow_run_id=workflow_run_id)
        return registry

    parameters = dict(registry.parameters)
    artifact_parameters = dict(registry.artifact_parameters or registry.parameters)
    if runtime_secret_values:
        parameters["copilot_run_runtime_secret_values"] = tuple(sorted(runtime_secret_values))
        artifact_parameters["copilot_run_runtime_secret_values"] = tuple(sorted(runtime_secret_values))
        if registry.browser_session_id:
            # A run that got no secret carries one all the same once it made a password for an account.
            ctx.secret_run_browser_session_ids.add(registry.browser_session_id)
    for value in registry.secret_field_values:
        register_secret_field_value(ctx, value, session_id=registry.browser_session_id)
    # The payload names no fields and repeats values already hidden and pieces derived from them, so a string
    # equal to or inside one already hidden keeps what earlier writers decided.
    register_secret_scrub_values_from_structure(ctx, registry.parameters)
    hidden_values = registered_scrub_values(ctx)
    worker_only_values = [
        value for value in sorted(runtime_secret_values) if not any(value in hidden for hidden in hidden_values)
    ]
    completed = OriginRunRedactionRegistry(
        workflow_run_id=registry.workflow_run_id,
        parameters=parameters,
        contains_sensitive_values=registry.contains_sensitive_values,
        contains_all_sensitive_values=True,
        awaiting_runtime_secret_values=False,
        artifact_parameters=artifact_parameters,
        secret_field_values=tuple(dict.fromkeys((*registry.secret_field_values, *worker_only_values))),
        browser_session_id=registry.browser_session_id,
    )
    if getattr(ctx, "origin_run_redaction_registry", None) is registry:
        ctx.origin_run_redaction_registry = completed
    register_secret_scrub_values_from_structure(ctx, completed.parameters)
    for value in worker_only_values:
        register_secret_field_value(ctx, value, session_id=completed.browser_session_id)
    # The handoff can be consumed once, so a retry bound to an older copy of this registry would never settle.
    for owed in [owed for owed in ctx.awaited_run_secret_handoffs if owed[1] == workflow_run_id]:
        del ctx.awaited_run_secret_handoffs[owed]
    return completed


async def _settle_awaited_run_secrets(ctx: EmberContext, registry: OriginRunRedactionRegistry, session_id: str) -> None:
    workflow_run_id = registry.workflow_run_id
    # The handoff can be consumed once, and get_run_results may already have completed the context's copy.
    current = ctx.origin_run_redaction_registry
    if current is not None and current.workflow_run_id == workflow_run_id:
        registry = current
    completed = await _complete_origin_run_redaction_registry_from_runtime(ctx, workflow_run_id, registry)
    if not _origin_run_secrets_unregistered(completed, workflow_run_id):
        ctx.awaited_run_secret_handoffs.pop((session_id, workflow_run_id), None)


def _withhold_browser_until_run_secrets_arrive(
    ctx: EmberContext, registry: OriginRunRedactionRegistry, session_id: str | None
) -> None:
    if session_id and _origin_run_secrets_unregistered(registry, registry.workflow_run_id):
        ctx.awaited_run_secret_handoffs[(session_id, registry.workflow_run_id)] = partial(
            _settle_awaited_run_secrets, ctx, registry, session_id
        )
    elif session_id and registry.awaiting_runtime_secret_values:
        # Only a password that the run made can be missing, and its saved outputs name it.
        hide_new_account_passwords_before_browser_calls(ctx, session_id, registry.workflow_run_id)


async def _run_in_a_minted_browser_is_still_live(session_id: str, run_id: str, organization_id: str) -> bool:
    """Whether a run dispatched into a minted browser, or a descendant that inherited it, is still going.

    A fire-and-forget child outlives its parent, so a terminal parent is not on its own proof that
    the browser is free. The run row is terminal before workflow cleanup releases its session lease.
    Anything unreadable counts as live: closing a browser under a running test is worse than a
    browser closed late.
    """
    try:
        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(session_id, organization_id)
        if session is not None and session.runnable_id:
            return True
        pending_run_ids = [run_id]
        seen_run_ids: set[str] = set()
        while pending_run_ids:
            current_run_id = pending_run_ids.pop()
            if current_run_id in seen_run_ids:
                continue
            seen_run_ids.add(current_run_id)
            run = await app.DATABASE.workflow_runs.get_workflow_run(current_run_id, organization_id)
            if run is None or not run.status.is_final():
                return True
            children = await app.DATABASE.workflow_runs.get_workflow_runs_by_parent_workflow_run_id(
                parent_workflow_run_id=current_run_id,
                organization_id=organization_id,
            )
            pending_run_ids.extend(child.workflow_run_id for child in children)
        return False
    except Exception:
        LOG.warning(
            "Could not read a minted browser's run or lease; keeping the browser open",
            workflow_run_id=run_id,
            exc_info=True,
        )
        return True


async def _renew_kept_browser_activity(session_id: str) -> None:
    # Ends when the deferred close cancels it, which waits out descendant runs too, or at the cap.
    try:
        try:
            await app.BROWSER_MANAGER.begin_session_activity_renewal(session_id)
        except Exception:
            LOG.warning(
                "Failed to start activity renewal for a kept browser", browser_session_id=session_id, exc_info=True
            )
        await asyncio.sleep(_KEPT_RUN_ACTIVITY_RENEWAL_CAP_SECONDS)
    finally:
        app.BROWSER_MANAGER.end_session_activity_renewal(session_id)


async def _close_minted_browser(
    ctx: EmberContext, session_id: str, run_id: str | None, *, reason: BrowserSessionCloseReason
) -> None:
    if run_id is not None and await _run_in_a_minted_browser_is_still_live(session_id, run_id, ctx.organization_id):
        LOG.info("ember_minted_browser_kept_for_live_run", browser_session_id=session_id, run_id=run_id, reason=reason)

        async def _close_when_idle() -> None:
            renewal = asyncio.create_task(_renew_kept_browser_activity(session_id))
            try:
                while await _run_in_a_minted_browser_is_still_live(session_id, run_id, ctx.organization_id):
                    await asyncio.sleep(RUN_BLOCKS_POLL_INTERVAL_SECONDS)
            finally:
                renewal.cancel()
            if reason is BrowserSessionCloseReason.test_superseded:
                await _close_superseded_minted_browser(ctx, session_id, None)
            else:
                await _close_minted_browser(ctx, session_id, None, reason=reason)

        task = asyncio.create_task(_close_when_idle())
        _DETACHED_CLEANUP_TASKS.add(task)
        task.add_done_callback(_DETACHED_CLEANUP_TASKS.discard)
        task.add_done_callback(_log_detached_cleanup_failure)
        return
    closed = await close_browser_session_quietly(ctx.organization_id, session_id, reason=reason)
    LOG.info("ember_minted_browser_closed", browser_session_id=session_id, run_id=run_id, closed=closed, reason=reason)


async def _hand_off_last_test_browser(ctx: EmberContext, session_id: str, run_id: str) -> bool:
    """True when a Studio debug session names the browser or may name it, so it must stay open."""
    try:
        if await _run_in_a_minted_browser_is_still_live(session_id, run_id, ctx.organization_id):
            LOG.info(
                "ember_studio_browser_handoff_skipped",
                reason="run_live",
                old_session_id=ctx.browser_session_id,
                new_session_id=session_id,
                test_workflow_run_id=run_id,
            )
            return False
        run = await app.DATABASE.workflow_runs.get_workflow_run(run_id, ctx.organization_id)
        outcome = await hand_off_browser_to_studio(
            ctx,
            session_id,
            run_id=run_id,
            run_status=run.status if run is not None else None,
            blocked=studio_browser_in_use,
        )
    except Exception:
        LOG.warning(
            "ember_studio_browser_handoff_skipped",
            reason="error",
            old_session_id=ctx.browser_session_id,
            new_session_id=session_id,
            test_workflow_run_id=run_id,
            exc_info=True,
        )
        return False
    return outcome != "skipped"


async def close_minted_browser_sessions(ctx: EmberContext, after: Iterable[asyncio.Task[None]] = ()) -> None:
    """Close the browsers this turn minted once the driver releases in after finish, unless the last test's browser
    became the Studio browser: no later turn can reach one otherwise, so it would bill until its timeout (SKY-18904).
    A run that outlived the turn keeps its browser until its session lease and inherited child runs are done."""
    minted = list(ctx.minted_browser_sessions.items())
    ctx.minted_browser_sessions.clear()
    await wait_for_driver_releases(after)
    last_run_session_id = ctx.last_run_blocks_browser_session_id
    last_run_id = dict(minted).get(last_run_session_id) if last_run_session_id else None
    if (
        last_run_session_id is not None
        and last_run_id is not None
        and last_run_session_id != ctx.browser_session_id
        and await _hand_off_last_test_browser(ctx, last_run_session_id, last_run_id)
    ):
        minted = [(session_id, run_id) for session_id, run_id in minted if session_id != last_run_session_id]
    if minted:
        await asyncio.gather(
            *(
                _close_minted_browser(ctx, session_id, run_id, reason=BrowserSessionCloseReason.turn_ended)
                for session_id, run_id in minted
            )
        )


_SUPERSEDED_LAST_RUN_REASON = (
    "The browser of the last test run was released because a newer test started; that test's own browser "
    "becomes `last_run` when it returns."
)


async def _close_superseded_minted_browser(ctx: EmberContext, session_id: str, run_id: str | None) -> None:
    async with browser_session_lock(ctx, session_id=session_id):
        attached = ctx.attached_browser_drivers.pop(session_id, None)
        if attached is not None:
            # Off the turn, so no time bound: closing before an admitted browser call unwinds would cut it off.
            await asyncio.shield(
                start_browser_driver_release(
                    ctx.organization_id,
                    attached,
                    unwinding_operations=ctx.admitted_browser_operations.get(session_id),
                )
            )
        await _close_minted_browser(ctx, session_id, run_id, reason=BrowserSessionCloseReason.test_superseded)


def start_superseded_minted_browser_close(
    ctx: EmberContext, run_session_id: str | None, debug_session_id: str | None
) -> None:
    """Close earlier tests' browsers once a newer test's run is submitted, after any browser call on them ends.
    An entry still None, or one a call still claims to resume, belongs to a call in flight, so neither qualifies."""
    kept = {run_session_id, ctx.browser_session_id, debug_session_id}
    superseded = [
        (session_id, run_id)
        for session_id, run_id in ctx.minted_browser_sessions.items()
        if run_id is not None and session_id not in kept and session_id not in ctx.minted_browser_claims
    ]
    for session_id, run_id in superseded:
        ctx.minted_browser_sessions.pop(session_id)
        ctx.superseded_minted_browser_sessions.add(session_id)
        end_minted_browser_renewal(ctx, session_id)
        if ctx.last_run_blocks_browser_session_id == session_id:
            ctx.last_run_blocks_browser_session_id = None
            ctx.last_run_binding_unavailable_reason = _SUPERSEDED_LAST_RUN_REASON

        task = asyncio.create_task(_close_superseded_minted_browser(ctx, session_id, run_id))
        _DETACHED_CLEANUP_TASKS.add(task)
        task.add_done_callback(_DETACHED_CLEANUP_TASKS.discard)
        task.add_done_callback(_log_detached_cleanup_failure)


def start_minted_browser_session_close(
    ctx: EmberContext, after: Iterable[asyncio.Task[None]] = ()
) -> asyncio.Task[None]:
    """Run the close as a tracked task so a cancelled turn — the likeliest time nobody comes back for
    the browser — still finishes it after the caller's await is interrupted."""
    task = asyncio.ensure_future(close_minted_browser_sessions(ctx, after))
    _DETACHED_CLEANUP_TASKS.add(task)
    task.add_done_callback(_DETACHED_CLEANUP_TASKS.discard)
    task.add_done_callback(_log_detached_cleanup_failure)
    return task


def terminal_ready_for_latch(
    *,
    current_workflow_labels: list[str],
    planned_block_labels: list[str],
    completed_block_labels: list[str],
    all_run_blocks_completed: bool,
    unverified: list[str],
    composition_unverified: list[str],
    artifact_reason: object | None,
    structured_blocker: object | None,
    empty_data_blocks: bool,
) -> bool:
    """A current-workflow run is tested when its anchored execution completed cleanly."""
    current_labels = set(current_workflow_labels)
    planned_labels = set(planned_block_labels)
    completed_labels = set(completed_block_labels)
    return (
        bool(current_labels)
        and bool(completed_labels)
        and bool(planned_labels)
        and planned_labels.issubset(current_labels)
        and planned_labels.issubset(completed_labels)
        and all_run_blocks_completed
        and not unverified
        and not composition_unverified
        and not empty_data_blocks
        and artifact_reason is None
        and structured_blocker is None
    )


def _credit_composition_verified_labels(
    ctx: AgentContext,
    labels_to_execute: list[str],
    start_provenance: FrontierStartProvenance,
) -> None:
    """Passing is not anchoring: credit only a run that started from a provable composition state
    and executed exactly the workflow labels following the credit already earned."""
    if start_provenance == "unanchored":
        return
    # A block a conditional routed around holds no place in the chain it took.
    settled = set(ctx.untaken_branch_labels)
    workflow_labels = [label for label in _current_executable_workflow_block_labels(ctx) if label not in settled]
    if not workflow_labels:
        return
    # A full run carries the finally block in its label list while the workflow's own order leaves
    # it out, so comparing the two unfiltered would reject the very run that proves the body.
    finally_label = _current_finally_block_label(ctx)
    labels_to_execute = [label for label in labels_to_execute if label != finally_label and label not in settled]
    credited = list(ctx.composition_verified_labels or [])
    # Credit is an ordered contiguous prefix, so a workflow that no longer opens with it has to
    # re-earn the whole chain rather than keep set membership that says nothing about order.
    if credited != workflow_labels[: len(credited)]:
        ctx.composition_verified_labels = []
        return
    if not labels_to_execute:
        return
    # Starting before the credited boundary is more evidence, not less: a walk-back replay or a
    # full re-run proves the chain from further back, so credit it rather than demanding the plan
    # begin exactly where the previous credit stopped.
    try:
        start_index = workflow_labels.index(labels_to_execute[0])
    except ValueError:
        return
    if start_index > len(credited):
        return
    end = start_index + len(labels_to_execute)
    if labels_to_execute != workflow_labels[start_index:end]:
        return
    ctx.composition_verified_labels = workflow_labels[: max(end, len(credited))]


async def acquire_build_test_browser_session(
    ctx: EmberContext,
    *,
    fresh: bool,
    seed: BuildTestBrowserSeed | None = None,
    proxy_location: ProxyLocationInput = None,
) -> dict[str, Any] | None:
    """The single initial-acquisition seam used by every build-test run."""
    # Executed-source promotion holds this lock through persistence. Build-test acquisition can retire a
    # fixed-deadline browser, so it must not replace that source's session while the write is in flight.
    async with browser_session_recovery(ctx):
        if fresh:
            return await ensure_build_test_browser_session(ctx, seed=seed, proxy_location=proxy_location)
        return await verify_build_test_browser_session_by_attaching(
            ctx,
            ember_chat_id=ctx.workflow_copilot_chat_id,
            copilot_turn_id=ctx.turn_id,
        )


async def browser_execution_settings(
    workflow: Workflow, ctx: AgentContext, session_id: str | None, fixed_ip: str | None = None
) -> OriginExecutionSettings | None:
    """Actual session settings; absent or unreadable session facts remain unproven."""
    if session_id is None:
        return None
    return await browser_session_settings(workflow, ctx.organization_id, session_id, fixed_ip=fixed_ip)


async def _holds_profile(organization_id: str, session_id: str, browser_profile_id: str) -> bool | None:
    try:
        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(session_id, organization_id)
    except Exception:
        LOG.warning("Could not confirm the build-test browser loaded its saved profile", exc_info=True)
        return None
    if session is None:
        return None
    return session.browser_profile_id == browser_profile_id and session.browser_profile_loaded


@dataclass(frozen=True)
class _WholeRequestRefusal:
    """Why a later-step test's whole request could not start. The text can name accounts, so only the code is logged."""

    code: str
    text: str
    browser_lacks: SavedProfileNotLoaded | None = None


async def _missed_fixed_ip(organization_id: str, session_id: str, proxy_session_id: str) -> bool | None:
    try:
        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(session_id, organization_id)
    except Exception:
        LOG.warning("Could not confirm the build-test browser's fixed IP", exc_info=True)
        return None
    if session is None:
        return None
    return session.proxy_session_id != proxy_session_id


@dataclass(frozen=True)
class _SavedProfile:
    """The profile a saved run of this workflow would load, and why this test may not load it."""

    profile_id: str | None = None
    source: BrowserSeedSource | None = None
    not_loaded: SavedProfileNotLoaded | None = None
    approval_error: str | None = None

    @property
    def loadable_id(self) -> str | None:
        return self.profile_id if self.not_loaded is None else None


async def _saved_profile_for_test(
    ctx: EmberContext, workflow: Workflow, data: dict[str, Any], *, to_load: bool
) -> _SavedProfile:
    """Without ``to_load`` the profile is only looked up to report on, so no saved login counts as chosen."""
    # Previewed on the authored workflow, before the copy that turns off saving, so the profile is the
    # one a normal run of this workflow would load.
    try:
        preview = await app.WORKFLOW_SERVICE.preview_run_seed(
            workflow=workflow,
            workflow_run=build_test_preview_run(workflow, ctx.organization_id),
            parameter_values=data,
            explicit_request_browser_profile_id=None,
            engine_enabled=await app.AGENT_FUNCTION.is_browser_memory_engine_enabled_for_org(ctx.organization_id),
        )
        if preview is None:
            return _SavedProfile()
        profile_id, source = preview
        # A profile row with nothing stored boots blank in a normal run too.
        if not await app.STORAGE.browser_profile_exists(ctx.organization_id, profile_id):
            return _SavedProfile(profile_id, source, SavedProfileNotLoaded.NOTHING_STORED)
        if not to_load:
            return _SavedProfile(profile_id, source)
        owner_ids = (
            [
                owner.credential_id
                for owner in await app.DATABASE.credentials.get_credentials_by_browser_profile_id(
                    browser_profile_id=profile_id, organization_id=ctx.organization_id
                )
            ]
            if source == BrowserSeedSource.credential
            else []
        )
    except Exception:
        LOG.warning("Could not resolve the build test's saved browser profile", exc_info=True)
        return _SavedProfile(not_loaded=SavedProfileNotLoaded.LOOKUP_FAILED)
    if source == BrowserSeedSource.credential:
        # A credential's saved sign-in carries the credential's authority, so it needs the same run approval.
        if not owner_ids:
            return _SavedProfile(profile_id, source, SavedProfileNotLoaded.LOOKUP_FAILED)
        await choose_saved_credentials(ctx, owner_ids)
        approval_error = _credential_run_approval_error(owner_ids, ctx.request_policy)
        if approval_error is not None:
            return _SavedProfile(profile_id, source, SavedProfileNotLoaded.NEEDS_RUN_APPROVAL, approval_error)
    if source == BrowserSeedSource.picked:
        # A draft can name any profile in the org; only the saved workflow's pick at turn start, or the
        # profile the user's own sign-in saved on this turn's card, is settled.
        policy = ctx.request_policy
        settled_picks = (
            {policy.persisted_workflow_browser_profile_id, policy.credential_pause_signed_in_profile_id}
            if policy
            else set()
        )
        if profile_id not in settled_picks:
            return _SavedProfile(profile_id, source, SavedProfileNotLoaded.UNSAVED_PROFILE_PICK)
    return _SavedProfile(profile_id, source)


async def _saved_profile_for_later_step(ctx: EmberContext, workflow: Workflow, data: dict[str, Any]) -> _SavedProfile:
    try:
        return await _saved_profile_for_test(ctx, workflow, data, to_load=True)
    except Exception:
        LOG.warning("Could not approve the build test's saved browser profile", exc_info=True)
        return _SavedProfile(not_loaded=SavedProfileNotLoaded.LOOKUP_FAILED)


async def _has_workflow_proxy(
    ctx: EmberContext, workflow: Workflow, session_id: str, actual: ProxyLocationInput
) -> bool | None:
    """None when the lookup fails, which must not stop the test."""
    actual = isp_geo_target_as_location(actual)
    wanted = isp_geo_target_as_location(OriginExecutionSettings.of(workflow).proxy_location)
    if actual == wanted:
        return True
    try:
        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(session_id, ctx.organization_id)
        if session is None:
            return None
        # The platform can store a more exact location than the workflow names. None: it cannot tell which one.
        stored = await app.PERSISTENT_SESSIONS_MANAGER.resolve_session_proxy_location(
            session, wanted, workflow_permanent_id=ctx.workflow_permanent_id
        )
    except Exception:
        LOG.warning("Could not compare a test browser's proxy with the workflow's", exc_info=True)
        return None
    return stored is None or actual == isp_geo_target_as_location(stored)


async def _chat_browser_is_gone(ctx: EmberContext) -> bool:
    """Whether this chat has no browser that a test could still start in."""
    session_id = ctx.browser_session_id
    if session_id is None or await ending_browser_seconds_left(ctx) is not None:
        return True
    try:
        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(session_id, ctx.organization_id)
    except Exception:
        LOG.warning("Could not read the chat browser's status", exc_info=True)
        return False
    return session is not None and is_final_status(session.status)


async def _chat_page_is_empty(ctx: EmberContext) -> bool:
    if await _chat_browser_is_gone(ctx):
        return True
    url, _ = await _fallback_page_info(ctx, session_id_override=ctx.browser_session_id, read_title=False)
    # No URL at all means the page could not be read.
    return bool(url) and _blank_runtime_page_url(url)


async def _chat_browser_matches(
    ctx: EmberContext, workflow: Workflow, profile_id: str | None, fixed_ip: str | None
) -> bool:
    session_id = ctx.browser_session_id
    if session_id is None or await _chat_browser_is_gone(ctx):
        return False
    actual = await browser_execution_settings(workflow, ctx, session_id, fixed_ip)
    return (
        actual is not None
        and (profile_id is None or actual.browser_profile_id == profile_id)
        and (
            workflow.proxy_location is None
            or await _has_workflow_proxy(ctx, workflow, session_id, actual.proxy_location) is True
        )
        and (fixed_ip is None or await _missed_fixed_ip(ctx.organization_id, session_id, fixed_ip) is False)
    )


async def _mint_build_test_browser(
    ctx: EmberContext, seed: BuildTestBrowserSeed | None, proxy_location: ProxyLocationInput
) -> tuple[str | None, dict[str, Any] | None]:
    if seed is not None:
        discard_build_test_prestart(ctx, "seeded")
    elif (prestarted := await claim_build_test_prestart(ctx, proxy_location)) is not None:
        return prestarted, None
    acquisition_ctx = replace(
        ctx, browser_session_id=None, running_browser_pin=None, running_browser_lease_generation=None
    )
    error = await acquire_build_test_browser_session(
        acquisition_ctx, fresh=True, seed=seed, proxy_location=proxy_location
    )
    return (acquisition_ctx.browser_session_id, None) if error is None else (None, error)


async def _try_later_step_browser(
    ctx: EmberContext, profile_id: str | None, fixed_ip: str | None, proxy_location: ProxyLocationInput
) -> tuple[str | None, SavedProfileNotLoaded | None]:
    """A new browser not known to lack what was asked of it, or why there is none. One that lacks it is closed here."""
    seed = BuildTestBrowserSeed(profile_id, fixed_ip) if profile_id is not None or fixed_ip is not None else None
    try:
        session_id, error = await _mint_build_test_browser(ctx, seed, proxy_location)
    except Exception:
        LOG.warning("Could not start a later-step test's browser", exc_info=True)
        return None, SavedProfileNotLoaded.BROWSER_NOT_STARTED
    if session_id is None:
        failure = ((error or {}).get("data") or {}).get("build_test_connect_failure") or {}
        fixed_ip_refused = failure.get("state") == "fixed_ip_incompatible"
        return None, (
            SavedProfileNotLoaded.FIXED_IP_INCOMPATIBLE
            if fixed_ip_refused
            else SavedProfileNotLoaded.BROWSER_NOT_STARTED
        )
    lacks: SavedProfileNotLoaded | None = None
    if profile_id is not None and await _holds_profile(ctx.organization_id, session_id, profile_id) is False:
        lacks = SavedProfileNotLoaded.NOT_LOADED
    elif fixed_ip is not None and await _missed_fixed_ip(ctx.organization_id, session_id, fixed_ip):
        lacks = SavedProfileNotLoaded.FIXED_IP_INCOMPATIBLE
    if lacks is None:
        return session_id, None
    LOG.info(
        "Closing a later-step test's new browser that lacks what was asked of it",
        reason=lacks.value,
        browser_session_id=session_id,
        organization_id=ctx.organization_id,
    )
    await close_browser_session_quietly(ctx.organization_id, session_id)
    return None, lacks


def _saved_profile_start_failure(
    state: BuildTestConnectFailureState, *, requested_block_labels: Sequence[str]
) -> dict[str, Any]:
    return _with_build_test_acquisition_context(
        _build_test_connect_failure_result(BuildTestConnectFailure(state=state, retry_action=None)),
        requested_block_labels=requested_block_labels,
    )


def _with_build_test_acquisition_context(
    result: dict[str, Any], *, requested_block_labels: Sequence[str]
) -> dict[str, Any]:
    data = result.get("data")
    if not isinstance(data, dict):
        data = {}
        result["data"] = data
    data["requested_block_labels"] = list(requested_block_labels)
    data["executed_block_labels"] = []
    # Nothing was minted when acquisition fails, whichever route was attempted.
    data["used_fresh_run_session"] = False
    acquisition_failure = data.get("browser_session_acquisition_failure")
    if data.get("build_test_connect_failure") is None and isinstance(acquisition_failure, dict):
        try:
            failure = BuildTestConnectFailure.model_validate(acquisition_failure)
        except ValueError:
            return result
        data["build_test_connect_failure"] = failure.model_dump(mode="json", exclude_none=True)
    return result


def _test_start_unavailable_result(ctx: EmberContext) -> dict[str, Any]:
    unavailable = EmberCanonicalWorkflowUnavailableError(ctx.workflow_permanent_id)
    return {
        **canonical_workflow_unavailable_result(ctx, unavailable, refused="test_start"),
        "data": {"run_dispatched": False, _PROPOSAL_BIND_REFUSED_KEY: True},
    }


def _file_inputs_not_read(snapshot: EmberExecutionSnapshot, labels: Collection[str]) -> list[str]:
    """File inputs that nothing in this run reads. A failed scan names none, so a missing file still stops the run."""
    keys = [
        parameter.key
        for parameter in snapshot.workflow_parameters
        if parameter.workflow_parameter_type == WorkflowParameterType.FILE_URL
    ]
    if not keys:
        return []
    try:
        read = file_inputs_read(snapshot.workflow, labels, keys)
    except Exception as exc:
        LOG.warning(
            "ember_file_input_scan_failed",
            workflow_permanent_id=snapshot.workflow.workflow_permanent_id,
            error_type=type(exc).__name__,
        )
        return []
    return [key for key in keys if key not in read]


_UNCONFIRMED_LOGIN_REASON = "The test needs a saved login you haven't confirmed in this chat yet."


def _refused_before_dispatch(ctx: EmberContext, error: str, *, user_reason: str | None = None) -> dict[str, Any]:
    # The reply guards and the diagnosis read the latest attempt's facts; only the run outcome is withheld.
    # `error` is written for the model, so a refusal that has a user-facing sentence gives the reply that instead.
    result: dict[str, Any] = {"ok": False, "error": error, "data": {"run_dispatched": False}}
    _record_run_blocks_result(ctx, result, record_outcome=False)
    if user_reason:
        ctx.last_test_failure_reason = user_reason
    return result


async def _canonical_workflow_unavailable_refusal(ctx: EmberContext) -> dict[str, Any] | None:
    if not ctx.workflow_copilot_chat_id:
        return None
    try:
        await require_active_canonical_workflow(ctx)
    except EmberCanonicalWorkflowUnavailableError:
        return _test_start_unavailable_result(ctx)
    return None


async def run_workflow_end_to_end(
    ctx: EmberContext,
    workflow_yaml: str | None = None,
    parameters: dict[str, Any] | None = None,
    *,
    seed_like_normal_run: bool = False,
    run_every_loop_iteration: bool = False,
    approved_by_test_click: bool = False,
    desktop_machine: str | None = None,
) -> dict[str, Any]:
    """Run every block of a candidate workflow, frontier bypassed, in one browser minted for this run so a
    clean result earns composition credit for the whole chain. ``seed_like_normal_run`` loads the saved
    profile a normal run would load; otherwise the browser starts blank. ``approved_by_test_click`` is set only by
    the server's handling of the user's Test action, never by a model tool."""
    authority_error = _authority_tool_error(ctx, "run_blocks_and_collect_debug")
    if authority_error:
        return {"ok": False, "error": authority_error}
    unavailable = await _canonical_workflow_unavailable_refusal(ctx)
    if unavailable is not None:
        return unavailable

    if workflow_yaml is not None:
        # The UI still submits its candidate; the model tool selects it without resubmitting code.
        workflow = await _process_workflow_yaml(
            workflow_id=ctx.workflow_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
            workflow_yaml=workflow_yaml,
            settings_fallback_yaml=ctx.staged_workflow_yaml or ctx.persisted_workflow_yaml,
            settings_fallback_workflow=ctx.staged_workflow,
            private_workflow_settings=ctx.private_workflow_settings,
            prefer_live_title=isinstance(ctx, EmberContext) and ctx.agent_named_title is not None,
        )
        if not _workflow_definition_block_labels(workflow.workflow_definition):
            return {"ok": False, "error": "This workflow has no blocks to run."}
        ctx.runner_code_block_associations_by_label = runner_code_block_associations(
            workflow_yaml, prior_associations=ctx.runner_code_block_associations_by_label, preserve_existing=True
        )
        ctx.staged_workflow = workflow
        ctx.staged_workflow_yaml = workflow_yaml
        ctx.has_staged_proposal = True
        ctx.workflow_yaml = workflow_yaml
        ctx.last_workflow = workflow
        ctx.last_workflow_yaml = workflow_yaml
    snapshot = await _select_execution_snapshot(ctx, [], allow_prior_draft=False)
    if snapshot is None:
        return {"ok": False, "error": "Workflow not found."}
    workflow = snapshot.workflow
    # Checked before anything is staged: a blockless candidate would otherwise replace the good
    # in-memory workflow on its way to returning an error.
    labels = _workflow_definition_block_labels(workflow.workflow_definition)
    if not labels:
        return {"ok": False, "error": "This workflow has no blocks to run."}

    result = await _run_blocks_and_collect_debug(
        {
            "block_labels": labels,
            "parameters": parameters or {},
            "run_every_loop_iteration": run_every_loop_iteration,
            **({"desktop_machine": desktop_machine} if desktop_machine else {}),
        },
        ctx,
        labels_to_execute=labels,
        frontier_start_label=(_executable_workflow_block_labels(workflow.workflow_definition) or labels)[0],
        force_fresh_session=True,
        execution_snapshot=snapshot,
        explicit_blank=True,
        seed_like_normal_run=seed_like_normal_run,
        use_ephemeral_inputs=workflow_yaml is not None,
        approved_by_test_click=approved_by_test_click,
    )
    recorded_outcome = await _verify_and_record_run_blocks_result(ctx, result, time.monotonic())
    finalized = finalize_build_test_result(
        ctx,
        source_tool="run_blocks_and_collect_debug",
        result=result,
        recorded_outcome=recorded_outcome,
    )
    _carry_prior_attempt_change_identity_into_result(ctx, finalized, "test_end_to_end")
    return finalized


async def _attach_post_run_browser_enrichment(
    ctx: EmberContext,
    result_data: dict[str, Any],
    *,
    workflow: Workflow | None,
    workflow_run_id: str,
    run_block_rows: list[WorkflowRunBlock],
    results: list[dict[str, Any]],
    block_outputs_by_label: Mapping[str, Any],
    failed_block_code: str | None,
    run_session_id: str | None,
    dispatch_to_worker: bool,
    run_ok: bool,
    used_fresh_run_session: bool,
    run_detached_from_chat: bool,
    chat_browser_opened_for_run: bool,
    continued_earlier_test: bool,
    origin_registry: OriginRunRedactionRegistry | None = None,
    on_desktop_machine: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Probe the browser for post-run facts and stamp them onto an already-recorded run result.
    The outcome is what is protected, not these awaits: it is committed before this runs, so a probe
    the deadline cancels costs enrichment and never the record. Only the screenshot capture is
    guarded here; every other await propagates and fails the tool call."""
    # A run still owed its handoff has secrets the scrubber cannot catch, so none of these read its page.
    secrets_unregistered = _origin_run_secrets_unregistered(origin_registry, workflow_run_id)
    # Dispatched runs: the worker owns the run session; do not touch it over CDP from the API.
    # The frontier's anchors and the page the run ended on both come from the rows the worker
    # persisted instead. A dispatched run has no page title to report.
    current_url, page_title, dispatched_end_url = (
        ("", "", None)
        if secrets_unregistered
        else await _resolve_post_run_page_info(
            ctx,
            run_block_rows=run_block_rows,
            dispatch_to_worker=dispatch_to_worker,
            run_session_id=run_session_id,
            on_desktop_machine=on_desktop_machine,
        )
    )

    screenshot_b64: str | None = None
    # Dispatched runs: the worker owns the persistent browser session, so the API side must not
    # grab the live page over CDP. Their at-failure frames come from worker-persisted artifacts.
    if not dispatch_to_worker and not run_ok and run_session_id:
        try:
            browser_state = await resolve_persistent_browser_state(
                session_id=run_session_id,
                organization_id=ctx.organization_id,
            )
            if browser_state:
                record_attached_browser_driver(ctx, run_session_id, browser_state)
                page = await browser_state.get_or_create_page()
                if SettingsManager.get_settings().BROWSER_CURSOR_VISUALIZATION:
                    try:
                        await SkyvernFrame.hide_cursor_overlay(page)
                    except Exception:
                        pass
                try:
                    screenshot_bytes = await page.screenshot(type="png")
                finally:
                    if SettingsManager.get_settings().BROWSER_CURSOR_VISUALIZATION:
                        try:
                            await SkyvernFrame.show_cursor_overlay(page)
                        except Exception:
                            pass
                screenshot_b64 = base64.b64encode(screenshot_bytes).decode("utf-8")
        except Exception:
            LOG.debug("Failed to capture post-run screenshot", exc_info=True)

    locator_observations: list[AuthoredLocatorObservationRow] | None = None
    post_run_page_capture: BuildTestPacketPageCapture | None = None
    if (
        not dispatch_to_worker
        and run_session_id
        and _ember_authoring_capability(ctx).code_blocks
        and not ctx.ember_total_timeout_exceeded
    ):
        _pin_pre_run_page_reference(ctx, workflow_run_id)
        post_run_page_capture = (
            BuildTestPacketPageCapture(status="unavailable", omission="page_capture_unavailable")
            if secrets_unregistered
            else await _capture_and_store_post_run_page(
                ctx,
                run_session_id=run_session_id,
                run_id=workflow_run_id,
                current_url=current_url,
            )
        )

    if not secrets_unregistered:
        locator_observations = await _observe_authored_locators(
            ctx,
            run_session_id=run_session_id,
            failed_block_code=failed_block_code,
            worker_owned=dispatch_to_worker,
            observation_deadline_exceeded=ctx.ember_total_timeout_exceeded,
        )

    # Past the copilot deadline the capture still lists the run's downloads but reads no file, so each
    # supported one reports that its text was skipped.
    generated = generated_file_artifact_ids([*(row.output for row in run_block_rows), *block_outputs_by_label.values()])
    await _capture_registered_artifact_evidence(
        ctx,
        run_id=workflow_run_id,
        organization_id=ctx.organization_id,
        downloaded_artifact_ids=_collect_downloaded_artifact_ids(block_outputs_by_label, generated=generated),
        generated_artifact_ids=generated,
        withhold_text=secrets_unregistered,
    )

    # Dispatched runs are worker-owned, so the API cannot CDP-capture the terminal page; read the
    # worker-persisted terminal HTML artifact instead and route it through the same post-run sink.
    if dispatch_to_worker and run_session_id and not ctx.ember_total_timeout_exceeded and not secrets_unregistered:
        await _capture_dispatched_terminal_page_evidence(
            ctx,
            workflow=workflow,
            run_id=workflow_run_id,
            run_session_id=run_session_id,
            organization_id=ctx.organization_id,
            current_url=current_url,
            origin_redaction_registry=origin_registry or ctx.origin_run_redaction_registry,
        )

    result_data["current_url"] = current_url
    result_data["page_title"] = scrub_secrets_from_text(ctx, page_title)
    if locator_observations is not None:
        result_data["authored_locator_observations"] = locator_observations
    if not dispatch_to_worker and current_url:
        result_data["current_url_live_observed"] = True
    if dispatch_to_worker and dispatched_end_url is None and not secrets_unregistered:
        result_data["current_url_evidence"] = NO_PERSISTED_END_URL
    post_run_page_evidence = _same_run_page_evidence_for_result(ctx, workflow_run_id)
    if post_run_page_evidence is not None:
        result_data["post_run_page_evidence"] = model_visible_composition_evidence(
            post_run_page_evidence, authoring_facts=True
        )
    if post_run_page_capture is not None:
        result_data["post_run_page_capture"] = post_run_page_capture.model_dump(mode="json")
    _attach_run_session_facts(
        result_data,
        used_fresh_run_session=used_fresh_run_session,
        run_detached_from_chat=run_detached_from_chat,
        chat_browser_opened_for_run=chat_browser_opened_for_run,
        continued_earlier_test=continued_earlier_test,
        on_desktop_machine=on_desktop_machine,
        run_ok=run_ok,
        page_evidence=post_run_page_evidence,
    )
    resolved_screenshot_b64 = _resolve_run_screenshot_b64(live_capture=screenshot_b64, results=results, run_ok=run_ok)
    if resolved_screenshot_b64 is not None:
        result_data["screenshot_base64"] = resolved_screenshot_b64
    return current_url, post_run_page_evidence


async def _halt_turn_if_superseded(
    ctx: EmberContext,
    run: WorkflowRun | None,
    *,
    workflow_run_id: str,
) -> None:
    """A run this turn dispatched that a newer test in the same chat cancelled is not a repairable
    failure, so the turn drains instead of handing the model a result to retry.

    The run row's reason is the fast path. Copilot's own record is consulted when it does not
    match, because the superseded run's finalizer can overwrite that reason with its own.
    """
    if run is None or workflow_run_id not in ctx.dispatched_run_ids_this_turn:
        return
    if run.failure_reason != SUPERSEDED_BY_NEWER_TEST_REASON:
        # A run that ended without a failure reason was never superseded, so the fallback read is
        # reserved for the one case that can have lost the marker: a run that ended badly.
        if not run.failure_reason or not ctx.workflow_copilot_chat_id:
            return
        if not await app.DATABASE.workflow_params.build_test_run_was_superseded(
            organization_id=ctx.organization_id,
            workflow_copilot_chat_id=ctx.workflow_copilot_chat_id,
            workflow_run_id=workflow_run_id,
        ):
            return
    stash_build_test_superseded_halt(ctx, workflow_run_id=workflow_run_id)


def _attach_reused_origin_outputs(data: dict[str, Any], execution: _RunExecution) -> None:
    if execution.selected_output_sources:
        data["reused_block_outputs"] = [
            source.as_payload(execution.browser_settings) for source in execution.selected_output_sources.values()
        ]
    if execution.reused_origin_output_labels:
        data["reused_origin_output_labels"] = list(execution.reused_origin_output_labels)
        data["origin_workflow_run_id"] = execution.origin_workflow_run_id
    if execution.origin_output_not_reused is not None:
        data["origin_output_not_reused"] = execution.origin_output_not_reused.as_payload()
    if (
        execution.named_output_not_reused is not None
        and execution.named_output_not_reused != execution.origin_output_not_reused
    ):
        data["named_output_not_reused"] = execution.named_output_not_reused.as_payload()
    if execution.outputs_not_supplied:
        data[UPSTREAM_OUTPUTS_NOT_SUPPLIED_KEY] = [
            item.model_dump(mode="json", exclude_none=True) for item in execution.outputs_not_supplied
        ]


def _take_rechecked_outputs(
    ctx: EmberContext,
    execution: _RunExecution,
    seed: dict[str, Any],
    rechecked: SuffixOutputs,
    rejected: RejectedOutputSources,
) -> dict[str, Any]:
    execution.selected_output_sources = rechecked.selected
    execution.reused_origin_output_labels = rechecked.origin_labels
    execution.origin_workflow_run_id = ctx.repair_origin_outputs_run_id if rechecked.origin_labels else None
    if ctx.repair_origin_outputs is not None:
        execution.origin_output_not_reused = rechecked.origin_refusal or execution.origin_output_not_reused
    execution.named_output_not_reused = rechecked.named_refusal or execution.named_output_not_reused
    rejected_labels = {label for label, _ in rejected}
    # The planner's reasons stay for every label that this recheck did not refuse itself.
    kept_refusals = {label: item for label, item in execution.output_refusals.items() if label not in rejected_labels}
    execution.output_refusals = {**rechecked.refusal_by_label, **kept_refusals}
    return {**{label: value for label, value in seed.items() if label not in rejected_labels}, **rechecked.seed}


def _claim_minted_browser(ctx: EmberContext, session_id: str | None, claim: set[str]) -> None:
    if session_id is None or session_id in claim:
        return
    run_id = ctx.minted_browser_sessions.get(session_id)
    held = ctx.minted_browser_claims.get(session_id)
    if held is not None:
        # A claimant that submitted may have put a newer run id in the ledger while others still hold the browser.
        ctx.minted_browser_claims[session_id] = (run_id or held[0], held[1] + 1)
    elif run_id is not None:
        ctx.minted_browser_claims[session_id] = (run_id, 1)
    else:
        return
    if run_id is not None:
        ctx.minted_browser_sessions[session_id] = None
    claim.add(session_id)


def _release_minted_browser_claim(ctx: EmberContext, claim: set[str], *, restore: bool = True) -> None:
    # Parallel calls can resume one browser; the earlier run id comes back only when the last of them lets go.
    for session_id in claim:
        earlier_run_id, claimants = ctx.minted_browser_claims.pop(session_id)
        if claimants > 1:
            ctx.minted_browser_claims[session_id] = (earlier_run_id, claimants - 1)
        elif restore and session_id in ctx.minted_browser_sessions and ctx.minted_browser_sessions[session_id] is None:
            ctx.minted_browser_sessions[session_id] = earlier_run_id
    claim.clear()


async def _run_blocks_and_collect_debug(
    params: dict[str, Any],
    ctx: EmberContext,
    *,
    labels_to_execute: list[str] | None = None,
    block_outputs_to_seed: dict[str, Any] | None = None,
    frontier_start_label: str | None = None,
    force_fresh_session: bool = False,
    execution_snapshot: EmberExecutionSnapshot | None = None,
    explicit_blank: bool = False,
    seed_like_normal_run: bool = False,
    use_ephemeral_inputs: bool = True,
    new_exit: bool = False,
    verified_new_exit: FreshExitReceipt | None = None,
    chat_browser_opened_before_retry: bool = False,
    frontier_request: FrontierRequest | None = None,
    approved_by_test_click: bool = False,
    use_chat_browser_page: bool = False,
    rejected_output_sources: RejectedOutputSources | None = None,
    opened_browser: list[str] | None = None,
) -> dict[str, Any]:
    """With ``new_exit``, run in a browser whose network exit is verified to differ from the most recent build
    test's; the model cannot choose or verify an exit, so the platform supplies it or says why it cannot.
    A re-entry that must start gives ``opened_browser``: the browser started for it, if any, which the run takes out."""
    # The browser this call resumes holds a None ledger entry until its run takes the entry over, so a sibling
    # call's superseded close skips it; every exit before that hands the earlier run id back.
    minted_browser_claim: set[str] = set()
    machine_used: list[EmberTestMachine] = []
    try:
        result = await _run_blocks_with_minted_browser_claim(
            params,
            ctx,
            minted_browser_claim,
            machine_used,
            labels_to_execute=labels_to_execute,
            block_outputs_to_seed=block_outputs_to_seed,
            frontier_start_label=frontier_start_label,
            force_fresh_session=force_fresh_session,
            execution_snapshot=execution_snapshot,
            explicit_blank=explicit_blank,
            seed_like_normal_run=seed_like_normal_run,
            use_ephemeral_inputs=use_ephemeral_inputs,
            new_exit=new_exit,
            verified_new_exit=verified_new_exit,
            chat_browser_opened_before_retry=chat_browser_opened_before_retry,
            frontier_request=frontier_request,
            approved_by_test_click=approved_by_test_click,
            use_chat_browser_page=use_chat_browser_page,
            rejected_output_sources=dict(rejected_output_sources or {}),
            opened_browser=opened_browser,
        )
    finally:
        _release_minted_browser_claim(ctx, minted_browser_claim)
    data = result.get("data")
    if machine_used and isinstance(data, dict):
        used = machine_used[0]
        data["desktop_machine"] = {
            "id": used.machine_id,
            "name": used.name,
            **({"note": used.note} if used.note else {}),
        }
    return result


async def _run_blocks_with_minted_browser_claim(
    params: dict[str, Any],
    ctx: EmberContext,
    minted_browser_claim: set[str],
    machine_used: list[EmberTestMachine],
    *,
    labels_to_execute: list[str] | None,
    block_outputs_to_seed: dict[str, Any] | None,
    frontier_start_label: str | None,
    force_fresh_session: bool,
    execution_snapshot: EmberExecutionSnapshot | None,
    explicit_blank: bool,
    seed_like_normal_run: bool,
    use_ephemeral_inputs: bool,
    new_exit: bool,
    verified_new_exit: FreshExitReceipt | None,
    chat_browser_opened_before_retry: bool,
    frontier_request: FrontierRequest | None,
    approved_by_test_click: bool,
    use_chat_browser_page: bool,
    rejected_output_sources: RejectedOutputSources,
    opened_browser: list[str] | None,
) -> dict[str, Any]:
    if new_exit and use_chat_browser_page:
        return {
            "ok": False,
            "error": "new_exit runs in a new browser and use_chat_browser_page runs in this chat's; pass only one.",
            "data": {"run_dispatched": False, "new_exit": None},
        }
    new_exit_prior_session_id = ctx.last_run_blocks_browser_session_id
    if new_exit and new_exit_prior_session_id is None:
        return {
            "ok": False,
            "error": "new_exit needs an earlier build test in this chat to compare exits against.",
            "data": {"run_dispatched": False, "new_exit": None},
        }
    source_at_start = ctx.staged_workflow.model_copy(deep=True) if ctx.staged_workflow is not None else None

    async def run_restored_request(
        outputs: SuffixOutputs,
        run_snapshot: EmberExecutionSnapshot,
        new_exit_browser: FreshExitReceipt | None,
        chat_browser_opened: bool,
        *,
        browser_refused: bool,
        browser: list[str] | None = None,
    ) -> dict[str, Any]:
        definition = run_snapshot.workflow.workflow_definition
        runtime_page_url = frontier_request.runtime_page_url if frontier_request is not None else None
        if browser_refused:
            outputs = whole_request_outputs(ctx, outputs, definition, list(block_labels), rejected_output_sources)
            # Without its page the planner cannot name the refused run's browser again.
            runtime_page_url = None
        ctx.frontier_named_output_refusal = execution.named_output_not_reused
        restored_labels, restored_seed, restored_start, _ = plan_restored_request(
            ctx, outputs, definition, runtime_page_url
        )
        if planner_needs_whole_request and ctx.frontier_resume_session_id is None:
            ctx.frontier_requires_own_browser = True
        _release_minted_browser_claim(ctx, minted_browser_claim)
        LOG.info(
            "A later-step test runs its whole request",
            added_labels=[label for label in restored_labels if label not in (labels_to_execute or [])],
            labels_to_execute=restored_labels,
            organization_id=ctx.organization_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
        )
        try:
            return await _run_blocks_and_collect_debug(
                params,
                ctx,
                labels_to_execute=restored_labels,
                block_outputs_to_seed=restored_seed,
                frontier_start_label=restored_start,
                force_fresh_session=force_fresh_session,
                execution_snapshot=run_snapshot,
                explicit_blank=explicit_blank,
                seed_like_normal_run=seed_like_normal_run,
                use_ephemeral_inputs=use_ephemeral_inputs,
                new_exit=new_exit,
                verified_new_exit=new_exit_browser,
                chat_browser_opened_before_retry=chat_browser_opened,
                frontier_request=frontier_request,
                approved_by_test_click=approved_by_test_click,
                use_chat_browser_page=use_chat_browser_page,
                rejected_output_sources=rejected_output_sources,
                opened_browser=browser,
            )
        finally:
            for session_id in browser or []:
                await close_browser_session_quietly(ctx.organization_id, session_id)

    # Older drafts predate server-owned block associations. Associate their current raw snapshot
    # once before outcome collection without adding anything to model-controlled YAML.
    if not ctx.runner_code_block_associations_by_label:
        ctx.runner_code_block_associations_by_label = runner_code_block_associations(
            ctx.staged_workflow_yaml or ctx.workflow_yaml or ""
        )

    # Read the planner's session choice before any exit path, so a run that bails cannot leave it
    # set for a later run whose frontier was never proven against that browser.
    resume_session_id = None if explicit_blank else ctx.frontier_resume_session_id
    _claim_minted_browser(ctx, resume_session_id, minted_browser_claim)
    planner_requires_own_browser = not explicit_blank and ctx.frontier_requires_own_browser
    planner_needs_whole_request = not explicit_blank and ctx.frontier_needs_whole_request
    start_provenance: FrontierStartProvenance = (
        "initial" if explicit_blank else ctx.frontier_start_provenance or "unanchored"
    )
    origin_output_refusal = None if explicit_blank else ctx.frontier_origin_output_refusal
    named_output_refusal = None if explicit_blank else ctx.frontier_named_output_refusal
    selected_output_sources = {} if explicit_blank else dict(ctx.frontier_selected_output_sources)
    output_refusals = {} if explicit_blank else dict(ctx.frontier_output_refusals)
    reused_origin_output_labels = [] if explicit_blank else list(ctx.frontier_origin_reused_labels)
    if not explicit_blank:
        ctx.frontier_resume_session_id = None
        ctx.frontier_requires_own_browser = False
        ctx.frontier_needs_whole_request = False
        ctx.frontier_start_provenance = None
        ctx.frontier_origin_output_refusal = None
        ctx.frontier_named_output_refusal = None
        ctx.frontier_output_refusals = {}
        ctx.frontier_origin_reused_labels = []
        ctx.frontier_selected_output_sources = {}

    unavailable = await _canonical_workflow_unavailable_refusal(ctx)
    if unavailable is not None:
        if verified_new_exit is not None and verified_new_exit.new_browser_session_id:
            # A re-entry inherits the verified new-exit browser; nothing else will close it.
            await close_browser_session_quietly(ctx.organization_id, verified_new_exit.new_browser_session_id)
        return unavailable

    block_labels = params["block_labels"]
    if not block_labels:
        return _refused_before_dispatch(ctx, "block_labels must not be empty")

    labels_to_execute = list(labels_to_execute) if labels_to_execute else list(block_labels)
    block_outputs_to_seed = copy.deepcopy(block_outputs_to_seed or {})
    if frontier_start_label is None:
        frontier_start_label = labels_to_execute[0] if labels_to_execute else None

    ctx.last_requested_block_labels = list(block_labels)
    ctx.last_executed_block_labels = list(labels_to_execute)
    ctx.last_frontier_start_label = frontier_start_label
    ctx.last_run_blocks_block_ids = []
    ctx.last_run_outcome_block_ids = []
    ctx.last_run_blocks_block_labels = []
    # Only a dispatched run sets this below; cleared here so a turn that bails before dispatch
    # cannot label its recorded failure with the previous run's proxy.
    ctx.last_run_proxy_location = None
    ctx.last_run_proxy_from_session = False
    # Verified state is NOT invalidated pre-run. On a failed / partial run we
    # want the prior verified prefix preserved so the next edit can still use
    # the optimization. YAML-diff-based invalidation for edited/downstream
    # labels happens in update_and_run_blocks_tool at edit time, which is the
    # right moment to drop stale outputs. Full success at the end of this
    # function updates verified state in place (overwriting re-run labels).

    snapshot = execution_snapshot or await _select_execution_snapshot(ctx, block_labels)
    if snapshot is None:
        return _refused_before_dispatch(ctx, f"Workflow not found: {ctx.workflow_permanent_id}")
    workflow = snapshot.workflow
    execution = _RunExecution(
        snapshot=snapshot,
        workflow_yaml=snapshot.workflow_yaml or workflow_to_authoring_yaml(workflow),
        metadata=copy.deepcopy(ctx.code_artifact_metadata),
        associations=copy.deepcopy(ctx.runner_code_block_associations_by_label),
        source_at_start=(
            (snapshot.workflow if snapshot.provenance == "staged" else None)
            if execution_snapshot is not None
            else source_at_start
        ),
        proposal_owner_turn_id=ctx.proposal_owner_turn_id if snapshot.provenance == "staged" else None,
        proposal_revision=ctx.proposal_revision if snapshot.provenance == "staged" else None,
        unbound_keys=[],
        explicit_blank=explicit_blank,
        selected_output_sources=selected_output_sources,
        reused_origin_output_labels=reused_origin_output_labels,
        origin_workflow_run_id=ctx.repair_origin_outputs_run_id if reused_origin_output_labels else None,
        origin_output_not_reused=origin_output_refusal,
        named_output_not_reused=named_output_refusal,
        output_refusals=output_refusals,
    )
    # Same check as an edit's, synchronous with the token capture above: the labels and parameters were chosen
    # against the draft an unseen adoption replaced.
    if (adoption := unseen_adoption(ctx)) is not None:
        LOG.info("ember candidate run refused", reason="token_changed", adoption=adoption)
        return {
            **proposal_conflict_result(ctx, lost="The test was not run.", reason="token_changed", adoption=adoption),
            "data": {"run_dispatched": False, _PROPOSAL_BIND_REFUSED_KEY: True},
        }
    if ctx.settings_diverged_proposal_token == (execution.proposal_owner_turn_id, execution.proposal_revision):
        LOG.info(
            "ember candidate run refused",
            reason="settings_diverged",
            proposal_owner_turn_id=execution.proposal_owner_turn_id,
            proposal_revision=execution.proposal_revision,
        )
        return _refused_before_dispatch(ctx, EMBER_PROPOSAL_SETTINGS_CHANGED_ERROR)

    if explicit_blank and snapshot.provenance == "canonical" and execution.source_is_current(ctx):
        # Existing verification consumers need the same source this full test selected.
        ctx.last_workflow = snapshot.workflow
        ctx.last_workflow_yaml = execution.workflow_yaml
        ctx.saved_workflows_under_test.append(snapshot.workflow)

    for label in block_labels:
        if not workflow.get_output_parameter(label):
            return _refused_before_dispatch(ctx, f"Block label not found in saved workflow: {label!r}")

    # Resolved once: the origin-input check must compare exactly what gets dispatched.
    origin_checked_resolution: tuple[dict[str, Any], list[str], list[str], list[EmberTestInput]] | None = None
    origin_checked_parameter_keys: set[str] = set()
    # What the planner left out of the request has to run too, if the whole request can start.
    shortened = not set(block_labels) <= set(labels_to_execute)
    refused_resume_outputs: SuffixOutputs | None = None
    if block_outputs_to_seed or resume_session_id is not None:
        given_inputs = params.get("parameters") or {}
        origin_checked_parameter_keys = {parameter.key for parameter in snapshot.workflow_parameters}
        origin_checked_resolution = _resolve_run_data_and_unbound_keys(
            snapshot.workflow_parameters,
            given_inputs,
            ephemeral_input_values=(
                _ephemeral_input_values_by_parameter_key(execution.metadata, ctx.scout_trajectory)
                if use_ephemeral_inputs
                else {}
            ),
            origin_parameters=ctx.repair_origin_input_values,
            origin_is_copilot_run=ctx.repair_origin_is_copilot_run,
        )
        rechecked = recheck_suffix_outputs(
            ctx,
            block_outputs_to_seed,
            selected_output_sources,
            workflow,
            origin_checked_resolution[0],
            labels_to_execute,
            list(block_labels),
            rejected_output_sources,
            execution_settings=None,
            check_settings=False,
        )
        browser_refused = resume_session_id is not None and (
            refused_verified_source(ctx, rejected_output_sources)
            or resumes_with_other_inputs(
                ctx,
                labels_to_execute[0],
                workflow,
                given_inputs,
                origin_checked_resolution[0],
                selected_output_sources,
            )
        )
        if (browser_refused and not shortened) or (rechecked is not None and rechecked.labels != labels_to_execute):
            return await run_restored_request(
                rechecked or SuffixOutputs(labels_to_execute),
                snapshot,
                verified_new_exit,
                chat_browser_opened_before_retry,
                browser_refused=browser_refused,
            )
        if browser_refused:
            refused_resume_outputs = rechecked or SuffixOutputs(labels_to_execute)
            _release_minted_browser_claim(ctx, minted_browser_claim)
            resume_session_id, planner_requires_own_browser = None, True
            start_provenance = "unanchored"
        if rechecked is not None:
            block_outputs_to_seed = _take_rechecked_outputs(
                ctx, execution, block_outputs_to_seed, rechecked, rejected_output_sources
            )

    workflow_definition = workflow.workflow_definition
    finally_block_label = (
        workflow_definition.get("finally_block_label")
        if isinstance(workflow_definition, Mapping)
        else getattr(workflow_definition, "finally_block_label", None)
    )
    labels_that_may_execute = list(labels_to_execute)
    # The executor schedules finally itself after the body, regardless of its stored position.
    executor_labels = (
        [label for label in labels_to_execute if label != finally_block_label] if explicit_blank else labels_to_execute
    )
    if (
        isinstance(finally_block_label, str)
        and finally_block_label
        and finally_block_label not in labels_that_may_execute
    ):
        # WorkflowService executes this top-level block after every non-canceled
        # body, independently of the partial-run block whitelist. Admission,
        # runtime code security, and credential replay checks must all see it.
        labels_that_may_execute.append(finally_block_label)

    runtime_security_failure = _runtime_code_security_failure_for_selected_labels(
        workflow,
        block_labels=list(block_labels),
        labels_to_execute=labels_that_may_execute,
        frontier_start_label=frontier_start_label,
    )
    if runtime_security_failure is not None:
        ctx.last_executed_block_labels = []
        return runtime_security_failure

    requires_sandbox = _selected_blocks_require_sandbox(
        _workflow_definition_blocks_for_code_security(workflow_definition),
        selected_labels=set(labels_that_may_execute),
    )

    credential_gate = await run_credential_gate(
        ctx,
        workflow.workflow_definition,
        labels=labels_that_may_execute,
        run_parameters=params.get("parameters"),
        narrow_agent_step_accounts=True,
    )
    if credential_gate.blocker is not None:
        stash_turn_halt_from_blocker_signal(ctx, credential_gate.blocker, source="run_execution")
    if credential_gate.error is not None:
        user_reason = (
            credential_gate.blocker.user_facing_reason
            if credential_gate.blocker is not None
            else _UNCONFIRMED_LOGIN_REASON
        )
        return _refused_before_dispatch(ctx, credential_gate.error, user_reason=user_reason)
    credential_error = await _credential_ids_validation_error(list(credential_gate.definition_credential_ids), ctx)
    if credential_error is not None:
        return _refused_before_dispatch(ctx, credential_error)
    placement_error = await run_input_vault_placement_error(workflow.workflow_definition, params.get("parameters"), ctx)
    if placement_error is not None:
        return _refused_before_dispatch(ctx, placement_error)

    from skyvern.forge.sdk.schemas.organizations import Organization
    from skyvern.forge.sdk.workflow.models.workflow import WorkflowRequestBody
    from skyvern.services import workflow_service

    org = await app.DATABASE.organizations.get_organization(organization_id=ctx.organization_id)
    if not org:
        return _refused_before_dispatch(ctx, "Organization not found")

    organization = Organization.model_validate(org)
    # Retain the per-org rollout, but never use its negative decision as permission to execute
    # workflow code in the API process.
    dispatch_to_worker = await app.AGENT_FUNCTION.should_dispatch_ember_block_run_to_worker(
        organization_id=ctx.organization_id,
        workflow_permanent_id=ctx.workflow_permanent_id,
    )
    dispatch_to_worker, allow_inline_code_execution = resolve_ember_run_lane(
        rollout_dispatches=dispatch_to_worker,
        # Compared against the literal True so anything other than an explicit opt-in — including a
        # test double that auto-mocks the hook into a truthy object — still fails closed.
        inline_opt_in=app.AGENT_FUNCTION.allow_ember_inline_code_execution() is True,
    )
    if requires_sandbox and not dispatch_to_worker and not allow_inline_code_execution:
        return _ember_sandbox_unavailable_result(
            organization_id=ctx.organization_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
        )
    execution.dispatched_to_worker = dispatch_to_worker

    starts_at_workflow_head = _run_starts_at_workflow_head(
        frontier_start_label, _executable_workflow_block_labels(workflow.workflow_definition)
    )
    machine: EmberTestMachine | None = None
    selected_labels = set(labels_that_may_execute)
    top_level_blocks = [
        block
        for block in _workflow_definition_blocks_for_code_security(workflow_definition)
        if isinstance(block, Block)
    ]
    # A selected label may name a block nested in a loop; selecting a container runs its whole subtree.
    executing_blocks = [block for block in get_all_blocks(top_level_blocks) if block.label in selected_labels]
    if any(isinstance(block, ComputerUseBlock) for block in get_all_blocks(executing_blocks)):
        if new_exit:
            return {
                "ok": False,
                "error": "new_exit picks a browser's network exit, but computer_use blocks run on a desktop machine.",
                "data": {"run_dispatched": False, "new_exit": None},
            }
        if resume_session_id is not None and not starts_at_workflow_head:
            return _refused_before_dispatch(
                ctx,
                "This run would continue from the browser an earlier test left open, but computer_use blocks "
                "run on a desktop machine that does not hold that browser's state; include the blocks from "
                "the start of the workflow.",
            )
        picked = await app.AGENT_FUNCTION.ember_test_machine(
            organization_id=ctx.organization_id,
            workflow=workflow,
            requested=params.get("desktop_machine"),
            preferred=ctx.preferred_desktop_machine_id,
            labels=selected_labels,
        )
        if isinstance(picked, str):
            return _refused_before_dispatch(ctx, picked)
        machine = picked
        # The run acts on the machine's own desktop and browser, never on a browser this chat holds.
        resume_session_id = None

    runs_on_chat_page = (
        use_chat_browser_page
        and not starts_at_workflow_head
        and machine is None
        and not explicit_blank
        and ctx.running_browser_pin is None
    )
    # The page open there is no proof of what the steps before this one leave.
    starts_on_unproven_chat_page = runs_on_chat_page and resume_session_id is None
    if starts_on_unproven_chat_page:
        start_provenance = "unanchored"

    runtime_workflow = _workflow_with_runtime_block_goal_context(workflow, ctx)
    # The page the verified prefix ended on exists only in the browser the planner named for this
    # run; a run without one starts from wherever its own browser is, not from that page.
    runtime_frontier_anchor_url: str | None = None
    if resume_session_id is not None:
        runtime_workflow, runtime_frontier_anchor_url = _workflow_with_runtime_frontier_anchor(
            runtime_workflow,
            ctx,
            labels_to_execute=labels_to_execute,
            frontier_start_label=frontier_start_label,
            block_outputs_to_seed=block_outputs_to_seed,
        )
    runtime_frontier_starter_url_seeded = False

    user_params: dict[str, Any] = params.get("parameters") or {}

    # Short-circuit before a wasted workflow execution when the definition
    # JSON has drifted from the persisted parameter rows that runtime reads.
    invariant_error = (
        None
        if snapshot.provenance == "staged"
        else _parameter_binding_invariant_error(
            workflow,
            list(snapshot.workflow_parameters),
            list(snapshot.output_parameters),
        )
    )
    if invariant_error is not None:
        summary, missing_persisted, missing_from_definition = invariant_error
        return {
            "ok": False,
            "error": summary,
            "data": {
                "workflow_run_id": None,
                "overall_status": "failed",
                "failure_reason": summary,
                "requested_block_labels": list(block_labels),
                "executed_block_labels": [],
                "frontier_start_label": None,
                "blocks": [],
                "failure_categories": [
                    {
                        "category": "PARAMETER_BINDING_ERROR",
                        "confidence_float": 0.99,
                        "reasoning": "Pre-run invariant: workflow_definition and persisted parameter rows disagree",
                    }
                ],
                "missing_persisted": missing_persisted,
                "missing_from_definition": missing_from_definition,
            },
        }

    # A resume proven against another browser has to run in that browser; minting or falling back
    # to the chat's would drop the very state the resume was authorised against.
    if new_exit and resume_session_id is not None:
        return {
            "ok": False,
            "error": (
                "new_exit runs in a new browser, but this run would resume the browser an earlier test left open; "
                "include the blocks from the start of the workflow to run them on a new exit."
            ),
            "data": {"run_dispatched": False, "new_exit": None},
        }
    # A run in the user's selected browser would fail on this turn's own lease, and would act in their browser.
    runs_beside_selected_browser = ctx.running_browser_pin is not None and resume_session_id in (
        None,
        ctx.browser_session_id,
    )
    use_fresh_session = (
        machine is None
        and not runs_on_chat_page
        and (
            new_exit
            or runs_beside_selected_browser
            or (
                resume_session_id is None
                and (force_fresh_session or planner_requires_own_browser or starts_at_workflow_head)
            )
        )
    )
    if use_fresh_session and starts_at_workflow_head:
        # The planner reads a head block that establishes no state as unanchored because it would
        # meet whatever page authoring left open. A browser minted for this run is that proof.
        start_provenance = "initial"
    ephemeral_input_values = (
        _ephemeral_input_values_by_parameter_key(execution.metadata, ctx.scout_trajectory)
        if use_ephemeral_inputs
        else {}
    )
    data, unbound_required_parameter_keys, reused_origin_input_keys, test_input_sources = (
        origin_checked_resolution
        or _resolve_run_data_and_unbound_keys(
            list(snapshot.workflow_parameters),
            user_params,
            ephemeral_input_values=ephemeral_input_values,
            origin_parameters=ctx.repair_origin_input_values,
            origin_is_copilot_run=ctx.repair_origin_is_copilot_run,
        )
    )
    reports_saved_profile = machine is None and ctx.turn_origin != TurnOrigin.code_block_ai_fallback
    # The browser the later steps start in is a guess either way, so nothing about it may stop the test.
    picks_later_step_browser = reports_saved_profile and (
        (opened_browser is not None and starts_at_workflow_head)
        or (
            not starts_at_workflow_head
            and not explicit_blank
            and not runs_on_chat_page
            and (use_fresh_session or resume_session_id is None)
        )
    )
    loads_saved_profile = reports_saved_profile and (
        picks_later_step_browser
        or (use_fresh_session and starts_at_workflow_head and (not explicit_blank or seed_like_normal_run))
    )
    saved_profile = _SavedProfile()
    if picks_later_step_browser:
        saved_profile = await _saved_profile_for_later_step(ctx, snapshot.workflow, data)
    elif reports_saved_profile:
        saved_profile = await _saved_profile_for_test(ctx, snapshot.workflow, data, to_load=loads_saved_profile)
    if loads_saved_profile and not picks_later_step_browser:
        if saved_profile.not_loaded == SavedProfileNotLoaded.LOOKUP_FAILED:
            return _saved_profile_start_failure("saved_profile_unresolved", requested_block_labels=block_labels)
        if saved_profile.approval_error is not None:
            return _refused_before_dispatch(ctx, saved_profile.approval_error, user_reason=_UNCONFIRMED_LOGIN_REASON)
        if saved_profile.not_loaded == SavedProfileNotLoaded.UNSAVED_PROFILE_PICK:
            return _saved_profile_start_failure("unsaved_browser_profile_pick", requested_block_labels=block_labels)
    seed_profile_id = saved_profile.loadable_id if loads_saved_profile else None
    fixed_ip = None
    if reports_saved_profile:
        fixed_ip = await app.WORKFLOW_SERVICE.preview_run_proxy_pin(
            workflow=snapshot.workflow,
            workflow_run=build_test_preview_run(snapshot.workflow, ctx.organization_id),
            parameter_values=data,
        )
    profile_not_loaded = saved_profile.not_loaded
    if explicit_blank and not loads_saved_profile and profile_not_loaded == SavedProfileNotLoaded.LOOKUP_FAILED:
        profile_not_loaded = SavedProfileNotLoaded.BLANK_BROWSER_REQUESTED
    run_proxy_location: ProxyLocationInput = snapshot.workflow.proxy_location
    if run_proxy_location is None and settings.RUNTIME_PROXY_DEFAULT_NONE_ENABLED:
        run_proxy_location = runtime_proxy_location(None)
    asks_for_browser_settings = (
        seed_profile_id is not None or fixed_ip is not None or snapshot.workflow.proxy_location is not None
    )
    leaves_chat_browser = picks_later_step_browser and (
        use_fresh_session
        or (
            asks_for_browser_settings
            and not await _chat_browser_matches(ctx, snapshot.workflow, seed_profile_id, fixed_ip)
        )
    )
    left_out_blocks = get_all_blocks(
        [
            block
            for block in get_all_blocks(top_level_blocks)
            if block.label in block_labels and block.label not in labels_to_execute
        ]
    )
    left_out_state = {run_state_used(block, snapshot.workflow) for block in left_out_blocks} - {None}
    state_used = {
        block.label: used
        for block in get_all_blocks(executing_blocks)
        if (used := run_state_used(block, snapshot.workflow))
    }
    execution.browser_used_by = [label for label, used in state_used.items() if used == "browser"]
    page_expected: bool | None = None
    page_steps: dict[str, bool] = {}
    if not starts_at_workflow_head:
        finally_page_step = first_steps_on_the_page(
            [finally_block_label] if isinstance(finally_block_label, str) else [], workflow_definition
        )
        if usual_first := first_steps_on_the_page(labels_to_execute, workflow_definition) or finally_page_step:
            page_expected = any(usual_first.values())
        page_steps = first_steps_on_the_page(labels_to_execute, workflow_definition, loops_can_be_empty=True)
        if page_steps.keys().isdisjoint(labels_to_execute[:1]):
            # A step that fails before the first one on the page leaves the finally block as the first.
            page_steps = {**page_steps, **finally_page_step}
    chat_page_is_empty = (
        any(page_steps.values())
        and reports_saved_profile
        and not explicit_blank
        and not use_fresh_session
        and not leaves_chat_browser
        and resume_session_id is None
        and await _chat_page_is_empty(ctx)
    )
    # A new browser without a saved profile also lacks a sign-in that a left-out step did in the chat's browser.
    loses_sign_in = page_expected is False and not use_fresh_session and seed_profile_id is None
    # The planner shortens a request to its later steps for a browser that holds their page. Without that page the
    # steps it left out have to run too.
    needs_whole_request = refused_resume_outputs is not None or (
        shortened
        and resume_session_id is None
        and (
            planner_needs_whole_request
            or (page_expected is True and (starts_on_unproven_chat_page or chat_page_is_empty or leaves_chat_browser))
            or (leaves_chat_browser and loses_sign_in)
        )
    )

    async def start_whole_request() -> list[str] | _WholeRequestRefusal:
        """The browser the whole request runs in, empty when that run picks its own."""
        whole_labels = list(block_labels)
        if isinstance(finally_block_label, str) and finally_block_label not in whole_labels:
            whole_labels.append(finally_block_label)
        # A refusal of steps this test can do without must not stop the turn.
        gate_ctx = replace(
            ctx,
            request_policy=copy.deepcopy(ctx.request_policy),
            tool_blocker_signals=list(ctx.tool_blocker_signals),
        )
        gate = await run_credential_gate(
            gate_ctx,
            workflow_definition,
            labels=whole_labels,
            run_parameters=params.get("parameters"),
            narrow_agent_step_accounts=True,
        )
        login_error = gate.error or await _credential_ids_validation_error(
            list(gate.definition_credential_ids), gate_ctx
        )
        if login_error is not None:
            return _WholeRequestRefusal("login", login_error)
        unsafe_code = _runtime_code_security_failure_for_selected_labels(
            workflow,
            block_labels=list(block_labels),
            labels_to_execute=whole_labels,
            frontier_start_label=block_labels[0],
        )
        if unsafe_code is not None:
            return _WholeRequestRefusal("code_security", unsafe_code["error"])
        if (
            _selected_blocks_require_sandbox(top_level_blocks, selected_labels=set(whole_labels))
            and not dispatch_to_worker
            and not allow_inline_code_execution
        ):
            return _WholeRequestRefusal("sandbox", EMBER_SANDBOX_UNAVAILABLE_ERROR)
        whole_blocks = [block for block in get_all_blocks(top_level_blocks) if block.label in whole_labels]
        if any(isinstance(block, ComputerUseBlock) for block in get_all_blocks(whole_blocks)):
            picked = await app.AGENT_FUNCTION.ember_test_machine(
                organization_id=ctx.organization_id,
                workflow=workflow,
                requested=params.get("desktop_machine"),
                preferred=ctx.preferred_desktop_machine_id,
                labels=set(whole_labels),
            )
            if isinstance(picked, str):
                return _WholeRequestRefusal("desktop_machine", picked)
            if new_exit:
                return _WholeRequestRefusal("new_exit", "new_exit can't be used with a step on a desktop machine.")
            return []
        if not _run_starts_at_workflow_head(
            block_labels[0], _executable_workflow_block_labels(workflow.workflow_definition)
        ):
            if (
                refused_resume_outputs is None
                and not planner_needs_whole_request
                and not runs_on_chat_page
                and not any(map(can_open_a_page, left_out_blocks))
                # A step that opens its own page can still need a file that one of them leaves.
                and (page_expected or "files" not in left_out_state)
            ):
                # They would repeat their effects without giving the later steps a page.
                return _WholeRequestRefusal(
                    "page_left_out", "it starts on an empty page and none of the steps left out opens another."
                )
            return []
        # A test from the first step does not start without the workflow's profile and fixed IP.
        profile = saved_profile
        if reports_saved_profile and not loads_saved_profile:
            profile = await _saved_profile_for_later_step(ctx, execution.snapshot.workflow, data)
        if profile.not_loaded not in (None, SavedProfileNotLoaded.NOTHING_STORED):
            text = profile.approval_error or f"the workflow's saved profile was not loaded ({profile.not_loaded})"
            return _WholeRequestRefusal(str(profile.not_loaded), text)
        if new_exit:
            # A new exit keeps the earlier browser's profile and never has the fixed IP.
            holds_it = profile.loadable_id is None or (
                new_exit_prior_session_id is not None
                and await _holds_profile(ctx.organization_id, new_exit_prior_session_id, profile.loadable_id)
            )
            if holds_it and fixed_ip is None:
                return []
            return _WholeRequestRefusal("new_exit", "a new exit lacks the workflow's saved profile or fixed IP.")
        await _send_test_browser_starting_update(ctx)
        session_id, lacks = await _try_later_step_browser(ctx, profile.loadable_id, fixed_ip, run_proxy_location)
        if session_id is not None:
            return [session_id]
        return _WholeRequestRefusal(str(lacks), f"no browser with the workflow's settings ({lacks})", lacks)

    proxy_browser_failure: SavedProfileNotLoaded | None = None
    tries_proxy_browser = fixed_ip is not None or snapshot.workflow.proxy_location is not None
    if needs_whole_request:
        whole = await start_whole_request()
        if isinstance(whole, list):
            return await run_restored_request(
                refused_resume_outputs or SuffixOutputs(labels_to_execute),
                snapshot,
                verified_new_exit,
                chat_browser_opened_before_retry,
                browser_refused=True,
                browser=whole,
            )
        left_out = ", ".join(label for label in block_labels if label not in labels_to_execute)
        reason = whole.text.rstrip(".")
        execution.earlier_steps_not_run = f"The whole request could not start: {reason}. Steps left out: {left_out}"
        if left_out_state:
            execution.state_used_by = list(state_used)
        # What passes without the steps before it proves nothing about the whole workflow.
        start_provenance = "unanchored"
        lacks = whole.browser_lacks
        if lacks is not None and seed_profile_id is not None:
            profile_not_loaded, seed_profile_id = lacks, None
        elif lacks is not None:
            tries_proxy_browser = False
            if snapshot.workflow.proxy_location is not None:
                proxy_browser_failure = lacks
        LOG.info(
            "A later-step test keeps its shortened request, because the whole one could not start",
            reason=whole.code,
            labels_to_execute=labels_to_execute,
            requested_block_labels=block_labels,
            organization_id=ctx.organization_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
        )
    later_step_session_id = opened_browser[0] if opened_browser else None
    if later_step_session_id is None and leaves_chat_browser and asks_for_browser_settings and not new_exit:
        requested_profile_ids: list[str | None] = [seed_profile_id] if seed_profile_id is not None else []
        # A test that gets its own browser anyway starts one with the proxy and fixed IP below.
        if not use_fresh_session and tries_proxy_browser:
            requested_profile_ids.append(None)
        if requested_profile_ids:
            await _send_test_browser_starting_update(ctx)
        for requested_profile_id in requested_profile_ids:
            later_step_session_id, lacks = await _try_later_step_browser(
                ctx, requested_profile_id, fixed_ip, run_proxy_location
            )
            if later_step_session_id is not None:
                use_fresh_session = True
                break
            if requested_profile_id is not None:
                profile_not_loaded, seed_profile_id = lacks, None
            elif snapshot.workflow.proxy_location is not None:
                proxy_browser_failure = lacks
    if leaves_chat_browser and not use_fresh_session:
        # No new browser started, so the test runs in the chat's after all.
        chat_page_is_empty = any(page_steps.values()) and await _chat_page_is_empty(ctx)
    browser_seed = None
    if use_fresh_session and (seed_profile_id is not None or fixed_ip is not None):
        browser_seed = BuildTestBrowserSeed(browser_profile_id=seed_profile_id, proxy_session_id=fixed_ip)
    resumes_a_build_test_browser = resume_session_id is not None and resume_session_id != ctx.browser_session_id
    if explicit_blank or use_fresh_session or resumes_a_build_test_browser:
        # Keep the authored profile configured, but never save a build test's browser over it: the
        # workflow's stored state is the thing that would be replaced, by a browser that exists to
        # be thrown away. Every route out of the chat's browser is one — minted here, resumed from
        # a build test that minted it earlier, or the explicitly blank diagnostic run.
        runtime_workflow = runtime_workflow.model_copy(update={"persist_browser_session": False})
    # Reported as run evidence, so it stays literal: a browser minted for this run. A carried
    # browser is not one, and reporting it as such would misattribute a challenge that stalled.
    used_fresh_run_session = False
    # Whether the run executed outside the chat's browser at all, by either route. This is what
    # gates the post-run rebind and the pane association, neither of which cares which route.
    run_detached_from_chat = False
    # The chat held no usable browser, so acquiring one opened it blank for this run.
    chat_browser_opened_for_run = False
    debug_session_id: str | None = None
    run_session_id: str | None
    new_exit_receipt: FreshExitReceipt | None = None
    asked_for_profile = False
    holds_profile: bool | None = None
    if not use_fresh_session:
        discard_build_test_prestart(ctx, "resume" if resumes_a_build_test_browser else "chat_browser")
    elif new_exit:
        discard_build_test_prestart(ctx, "new_exit")

    # Without a session, the workflow service launches the browser in-process,
    # which only works in worker pods (the API image does not ship the browser runs use).
    if machine is not None:
        run_session_id = None
        run_detached_from_chat = True
        LOG.info(
            "ember_build_test_desktop_machine",
            labels_to_execute=labels_to_execute,
            desktop_machine_id=machine.machine_id,
        )
    elif use_fresh_session:
        if later_step_session_id is None:
            await _send_test_browser_starting_update(ctx)
        # The chat's browser holds whatever page scouting left open, so a run from the head is
        # given its own; the chat keeps its session and the minted id is threaded in explicitly.
        debug_session_id = ctx.browser_session_id
        if later_step_session_id is not None:
            run_session_id = later_step_session_id
        elif new_exit and verified_new_exit is not None:
            new_exit_receipt = verified_new_exit
            run_session_id = verified_new_exit.new_browser_session_id
        elif new_exit and new_exit_prior_session_id is not None:
            acquired = await acquire_fresh_exit_browser_session(
                ctx,
                prior_browser_session_id=new_exit_prior_session_id,
                proxy_location=runtime_proxy_location(snapshot.workflow.proxy_location),
                browser_profile_id=seed_profile_id,
            )
            if (
                picks_later_step_browser
                and seed_profile_id is not None
                and isinstance(acquired, FreshExitReceipt)
                and acquired.reason == NoAlternateReason.scope_mismatch
            ):
                # A new exit keeps the earlier browser's profile, so this succeeds only when that browser had none.
                profile_not_loaded, seed_profile_id = SavedProfileNotLoaded.EARLIER_TEST_HAD_NO_PROFILE, None
                acquired = await acquire_fresh_exit_browser_session(
                    ctx,
                    prior_browser_session_id=new_exit_prior_session_id,
                    proxy_location=runtime_proxy_location(snapshot.workflow.proxy_location),
                    browser_profile_id=None,
                )
            if not isinstance(acquired, FreshExitReceipt):
                acquired.setdefault("data", {}).update({"run_dispatched": False, "new_exit": None})
                return _with_build_test_acquisition_context(acquired, requested_block_labels=block_labels)
            new_exit_receipt = acquired
            if (
                new_exit_receipt.outcome != FreshExitOutcome.distinct_verified
                or new_exit_receipt.new_browser_session_id is None
            ):
                return {
                    "ok": False,
                    "error": "No different network exit was available, so nothing was run.",
                    "data": {"run_dispatched": False, "new_exit": new_exit_receipt.model_dump(mode="json")},
                }
            run_session_id = new_exit_receipt.new_browser_session_id
        else:
            run_session_id, session_err = await _mint_build_test_browser(ctx, browser_seed, run_proxy_location)
            if session_err is not None and picks_later_step_browser and browser_seed is not None:
                run_session_id, session_err = await _mint_build_test_browser(ctx, None, run_proxy_location)
            if session_err is not None:
                return _with_build_test_acquisition_context(session_err, requested_block_labels=block_labels)
        if seed_profile_id is not None:
            asked_for_profile = True
            holds_profile = (
                await _holds_profile(ctx.organization_id, run_session_id, seed_profile_id) if run_session_id else False
            )
            if holds_profile:
                execution.browser_seed_source = saved_profile.source
            elif picks_later_step_browser:
                profile_not_loaded = (
                    SavedProfileNotLoaded.NOT_CONFIRMED
                    if holds_profile is None
                    # Planned again on a new exit, which keeps the earlier browser's profile.
                    else SavedProfileNotLoaded.EARLIER_TEST_HAD_NO_PROFILE
                    if verified_new_exit is not None
                    else SavedProfileNotLoaded.NOT_LOADED
                )
                seed_profile_id = None
            else:
                if run_session_id:
                    await close_browser_session_quietly(ctx.organization_id, run_session_id)
                return _saved_profile_start_failure("saved_profile_not_applied", requested_block_labels=block_labels)
        if explicit_blank and (
            not isinstance(run_session_id, str) or not run_session_id or run_session_id == debug_session_id
        ):
            return {"ok": False, "error": "A separate browser was not acquired; execution was not started."}
        used_fresh_run_session = True
        run_detached_from_chat = True
        LOG.info(
            "ember_build_test_fresh_session_minted",
            labels_to_execute=labels_to_execute,
            frontier_start_label=frontier_start_label,
            run_session_id=run_session_id,
            debug_session_id=debug_session_id,
        )
    elif resume_session_id is not None and resume_session_id != ctx.browser_session_id:
        # Never superseded: the holder is normally the run that produced this browser's verified state.
        held = await _build_test_session_occupancy_stop(
            ctx,
            session_id=resume_session_id,
            ember_chat_id=ctx.workflow_copilot_chat_id,
            copilot_turn_id=ctx.turn_id,
            supersede=False,
        )
        if held is not None:
            if ctx.verified_prefix_block_end_session_id == resume_session_id:
                _forget_browser_position(ctx)
            refused = _build_test_connect_failure_result(held)
            refused["data"]["run_dispatched"] = False
            return _with_build_test_acquisition_context(refused, requested_block_labels=block_labels)
        # Treated like a minted session from here: whatever browser the chat holds stays its own,
        # and the pane follows this run through the same association a minted one publishes.
        debug_session_id = ctx.browser_session_id
        run_session_id = resume_session_id
        run_detached_from_chat = True
        LOG.info(
            "ember_frontier_resume_session_carried",
            labels_to_execute=labels_to_execute,
            frontier_start_label=frontier_start_label,
            run_session_id=run_session_id,
            debug_session_id=debug_session_id,
        )
    else:
        # This id is dispatched into a workflow run without ever being attached here, so an
        # unverified session cannot be discovered later and must fail now instead.
        chat_session_id_before_acquisition = ctx.browser_session_id
        session_err = await acquire_build_test_browser_session(ctx, fresh=False)
        if session_err is not None:
            return _with_build_test_acquisition_context(session_err, requested_block_labels=block_labels)
        run_session_id = ctx.browser_session_id
        chat_browser_opened_for_run = (
            chat_browser_opened_before_retry or run_session_id != chat_session_id_before_acquisition
        )

    if saved_profile.profile_id is not None and run_session_id:
        if not asked_for_profile:
            holds_profile = await _holds_profile(ctx.organization_id, run_session_id, saved_profile.profile_id)
        execution.holds_saved_profile = holds_profile is True
        if holds_profile is not True:
            execution.saved_profile_not_loaded = profile_not_loaded or (
                SavedProfileNotLoaded.BLANK_BROWSER_REQUESTED
                if explicit_blank
                else SavedProfileNotLoaded.NOT_CONFIRMED
                if holds_profile is None
                else SavedProfileNotLoaded.EARLIER_TEST_BROWSER_USED
                if resumes_a_build_test_browser
                else SavedProfileNotLoaded.CHAT_BROWSER_USED
            )
    else:
        execution.saved_profile_not_loaded = profile_not_loaded

    dispatch_draft_workflow_id: str | None = None
    # run_task is the in-process inline execution task, only ever set on the dev-only inline path.
    # For dispatched runs it stays None: the worker owns execution and the watchdog observes purely
    # via DB polling.
    run_task: asyncio.Task | None = None
    secret_run_session_lock: asyncio.Lock | None = None
    interim_run_id: str | None = None
    prepared_run_id: str | None = None
    # Set only where the run may already be executing, so an unwind before either executor call
    # can still retract the run-start record.
    run_submission_attempted = False
    # Set before a re-entry of this call, which owns the minted browser from then on.
    keep_run_session = False
    if opened_browser and run_session_id in opened_browser:
        opened_browser.remove(run_session_id)
    # Put back if setup raises before submission: no result is recorded then, so `last_run` still names
    # the earlier run, and its page must be scrubbed with that run's values.
    prior_origin_registry = ctx.origin_run_redaction_registry
    # Held, not re-read later: the turn clears it from the context as its stream unwinds, which can
    # happen before this call's own cancellation is delivered.
    turn_deadline = ctx.model_stream_deadline
    try:
        if fixed_ip is not None and run_session_id is not None:
            execution.missed_fixed_ip = await _missed_fixed_ip(ctx.organization_id, run_session_id, fixed_ip)
            # A browser minted for a run from the first step must carry the fixed IP. Any other runs and reports it.
            if execution.missed_fixed_ip and used_fresh_run_session and not picks_later_step_browser:
                return _saved_profile_start_failure("fixed_ip_incompatible", requested_block_labels=block_labels)
        execution.browser_settings = await browser_execution_settings(workflow, ctx, run_session_id, fixed_ip)
        if (
            proxy_browser_failure is not None
            and run_session_id is not None
            and execution.browser_settings is not None
            and await _has_workflow_proxy(ctx, workflow, run_session_id, execution.browser_settings.proxy_location)
            is False
        ):
            execution.workflow_proxy_not_used = proxy_browser_failure

        seeded_runtime_workflow = await _workflow_with_runtime_frontier_starter_url_seed(
            runtime_workflow,
            ctx,
            labels_to_execute=labels_to_execute,
            runtime_frontier_anchor_url=runtime_frontier_anchor_url,
            session_id_override=run_session_id,
        )
        runtime_frontier_starter_url_seeded = seeded_runtime_workflow is not runtime_workflow
        runtime_workflow = seeded_runtime_workflow
        if (
            used_fresh_run_session or chat_browser_opened_for_run or chat_page_is_empty
        ) and not runtime_frontier_starter_url_seeded:
            execution.empty_page_steps = [label for label, needs_open_page in page_steps.items() if needs_open_page]

        # Snapshot version persisted for a worker-dispatched run or an inline run of a definition that
        # was never persisted. The run is created against its exact workflow_id so prepare_workflow
        # reads parameter rows from the same definition execute_workflow receives. Without the inline
        # snapshot, newly drafted parameters exist only in memory and are omitted from the
        # WorkflowRunParameter rows, causing block execution to fail before it reaches the browser.
        # The snapshot is soft-deleted once the run resolves so it never lingers as the latest version.
        # The persisted dispatch version (its own regenerated parameter ids) used for post-run output
        # mapping on the dispatch path; runtime_workflow / ctx.staged_workflow is left unmutated.
        # The test run uses everything its definition names, so it gets the same reference check as a saved workflow.
        # Its browser session is judged here too: only this live request knows who asked for the run.
        try:
            await app.AGENT_FUNCTION.enforce_folder_access_for_references(
                get_request_principal(),
                "workflow.run",
                {
                    **runtime_workflow.model_dump(exclude={"folder_id", "workflow_id", "workflow_permanent_id"}),
                    "browser_session_id": run_session_id,
                },
            )
        except HTTPException:
            return {
                "ok": False,
                "error": EMBER_FOLDER_REFERENCE_ERROR,
                "data": {"workflow_run_id": None, "failure_reason": EMBER_FOLDER_REFERENCE_ERROR, "blocks": []},
            }
        dispatch_workflow: Workflow | None = None
        if dispatch_to_worker or snapshot.provenance == "staged" or runtime_workflow != snapshot.workflow:
            # Persist the wrapped runtime workflow as a real new version (with its own parameter /
            # output-parameter rows) through the normal create machinery. The run is then created
            # against this version so the worker resolves it by run.workflow_id and registers block
            # outputs from the version's own rows.
            try:
                dispatch_workflow = await app.WORKFLOW_SERVICE.create_ember_dispatch_draft_version(
                    runtime_workflow=runtime_workflow,
                    organization_id=ctx.organization_id,
                    approved_by=requesting_user_id(ctx.organization_id) if approved_by_test_click else None,
                )
                dispatch_draft_workflow_id = dispatch_workflow.workflow_id
            except WorkflowNotFound:
                # The version write re-reads the active row under the lock deletion takes, so this is the
                # agent becoming unavailable after the earlier check, not a persistence failure.
                return _test_start_unavailable_result(ctx)
            except Exception:
                LOG.warning(
                    "Failed to persist ember run snapshot; blocking execution",
                    organization_id=ctx.organization_id,
                    workflow_permanent_id=ctx.workflow_permanent_id,
                    dispatch_to_worker=dispatch_to_worker,
                    snapshot_provenance=snapshot.provenance,
                    exc_info=True,
                )
                return {
                    "ok": False,
                    "error": EMBER_SNAPSHOT_PREPARATION_ERROR,
                    "data": {
                        "workflow_run_id": None,
                        "failure_reason": EMBER_SNAPSHOT_PREPARATION_ERROR,
                        "blocks": [],
                    },
                }

        if dispatch_workflow is not None:
            snapshot = _materialized_execution_snapshot(snapshot, dispatch_workflow)
        # Read before execution: a natural-language loop reference is rewritten on the block while it runs.
        execution.loop_definitions = _loop_definitions_or_unavailable(snapshot.workflow)

        execution.recorded_settings = copy.deepcopy(OriginExecutionSettings.of(snapshot.workflow))

        execution.dispatched_output_parameter_ids = {
            block.label: block.output_parameter.output_parameter_id
            for block in snapshot.workflow.workflow_definition.blocks
        }

        all_workflow_params = list(snapshot.workflow_parameters)
        all_output_params = list(snapshot.output_parameters)
        # The check above resolved every key the dispatched run reads only if persistence added none and dropped none.
        unchecked_parameter_keys = (
            sorted(origin_checked_parameter_keys ^ {parameter.key for parameter in all_workflow_params})
            if origin_checked_resolution is not None
            else []
        )
        rechecked = (
            recheck_suffix_outputs(
                ctx,
                block_outputs_to_seed,
                execution.selected_output_sources,
                workflow,
                data,
                labels_to_execute,
                labels_to_execute if execution.earlier_steps_not_run else list(block_labels),
                rejected_output_sources,
                execution_settings=execution.recorded_settings,
                browser_settings=execution.browser_settings,
                saved_profile_id=saved_profile.profile_id,
                unproven_input_key=next(iter(unchecked_parameter_keys), None),
            )
            if block_outputs_to_seed
            else None
        )
        browser_refused = resume_session_id is not None and refused_verified_source(ctx, rejected_output_sources)
        if rechecked is not None and (browser_refused or rechecked.labels != labels_to_execute):
            # Persistence follows the browser-derived starter URL. Nothing has executed yet:
            # retire that preparation and send the original request through security, input
            # resolution and browser selection again.
            if dispatch_draft_workflow_id is not None:
                await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                dispatch_draft_workflow_id = None
            # Nothing has run in a verified new-exit browser yet, so the re-entry reuses it instead of paying for another.
            if used_fresh_run_session and run_session_id and new_exit_receipt is None:
                await close_browser_session_quietly(ctx.organization_id, run_session_id)
            keep_run_session = True
            return await run_restored_request(
                rechecked,
                execution.snapshot,
                new_exit_receipt,
                chat_browser_opened_for_run,
                browser_refused=browser_refused,
            )
        if rechecked is not None:
            block_outputs_to_seed = _take_rechecked_outputs(
                ctx, execution, block_outputs_to_seed, rechecked, rejected_output_sources
            )
        execution.outputs_not_supplied = upstream_outputs_not_supplied(
            labels_to_execute, block_outputs_to_seed, workflow.workflow_definition, execution.output_refusals
        )

        execution.dispatched_input_values = copy.deepcopy(data)
        ctx.unbound_required_parameter_keys = unbound_required_parameter_keys
        execution.reused_origin_input_keys = reused_origin_input_keys
        execution.unbound_keys = list(ctx.unbound_required_parameter_keys)
        # Only credential-typed values are ever read back; scout-typed form inputs stay out of the record.
        execution.parameter_values = {
            parameter.key: data[parameter.key]
            for parameter in all_workflow_params
            if parameter.key in data and parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
        }

        workflow_request = WorkflowRequestBody(
            data=data if data else None,
            browser_session_id=run_session_id,
            # Copilot test runs don't need scrolling post-action screenshots;
            # the ForgeAgent's split screenshots (used for LLM context) are unaffected.
            max_screenshot_scrolls=0,
        )

        current_context = skyvern_context.current()
        event_inputs = [key for key in reused_origin_input_keys if key in ctx.repair_origin_event_inputs]
        # Not the dispatched copy: its goals also carry the user's message, which often names the file.
        unread_file_keys = _file_inputs_not_read(execution.snapshot, labels_that_may_execute)

        def prepare_run(workflow_run_id: str | None = None) -> Awaitable[WorkflowRun]:
            return workflow_service.prepare_workflow(
                workflow_id=ctx.workflow_permanent_id,
                organization=organization,
                workflow_request=workflow_request,
                template=False,
                # Both execution paths pin the exact version. A permanent-id lookup could
                # select a newer proposal while this run still carries the previous definition.
                resolved_workflow_id=snapshot.workflow.workflow_id,
                max_steps=None,
                request_id=current_context.request_id if current_context is not None else None,
                # The trigger type (and the -ui queue routing it implies) is a cloud contract; ask the
                # AgentFunction for it rather than hardcoding "manual == -ui pool" in OSS. OSS base
                # returns None (no routing hint); cloud returns the value its executor routes to -ui.
                trigger_type=(app.AGENT_FUNCTION.resolve_ember_dispatch_trigger_type() if dispatch_to_worker else None),
                copilot_session_id=ctx.workflow_copilot_chat_id,
                created_by=EMBER_RUN_CREATOR,
                requested_by=requesting_user_id(ctx.organization_id),
                workflow_run_id=workflow_run_id,
                event_inputs=event_inputs_tag(event_inputs) if event_inputs else None,
                optional_file_parameter_keys=unread_file_keys,
            )

        try:
            if machine is None:
                workflow_run = await prepare_run()
            else:

                async def prepare_bound_run(workflow_run_id: str) -> WorkflowRun:
                    nonlocal prepared_run_id
                    prepared = await prepare_run(workflow_run_id)
                    # Set before the bind returns, so a cancellation in between still fails the unsubmitted run.
                    prepared_run_id = prepared.workflow_run_id
                    return prepared

                workflow_run = await app.AGENT_FUNCTION.create_ember_test_run_on_machine(
                    organization_id=ctx.organization_id,
                    desktop_machine_id=machine.machine_id,
                    workflow_permanent_id=ctx.workflow_permanent_id,
                    create=prepare_bound_run,
                )
                machine_used.append(machine)
            prepared_run_id = workflow_run.workflow_run_id
        except MissingValueForParameter as missing:
            if dispatch_draft_workflow_id is not None:
                await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                dispatch_draft_workflow_id = None
            return _refused_before_dispatch(ctx, f"Missing value for parameter {missing.parameter_key}")
        except EmberTestMachineUnavailable as unavailable:
            if dispatch_draft_workflow_id is not None:
                await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                dispatch_draft_workflow_id = None
            return _refused_before_dispatch(ctx, str(unavailable))
        except (BrowserSessionClosed, BrowserSessionStartupTimeout) as refused:
            # Submission refuses a session that has already ended, so no run exists to carry the
            # lease-seam reason code; report the same typed browser loss that run would have.
            if dispatch_draft_workflow_id is not None:
                await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                dispatch_draft_workflow_id = None
            state: BuildTestConnectFailureState = (
                "provisioning_unavailable" if isinstance(refused, BrowserSessionStartupTimeout) else "already_closed"
            )
            return _with_build_test_acquisition_context(
                _build_test_connect_failure_result(
                    BuildTestConnectFailure(state=state, browser_session_id=run_session_id)
                ),
                requested_block_labels=block_labels,
            )
        if explicit_blank and workflow_run.browser_session_id != run_session_id:
            await app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final(
                workflow_run_id=workflow_run.workflow_run_id,
                failure_reason=(
                    "The prepared run did not retain the requested separate browser; execution was not started."
                ),
            )
            if dispatch_draft_workflow_id is not None:
                await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                dispatch_draft_workflow_id = None
            return {
                "ok": False,
                "error": "The prepared run did not retain the requested separate browser; execution was not started.",
            }
        if execution.browser_seed_source is not None:
            # A session-bound run skips the engine's own seed stamp; its mid-run login handling reads this one.
            try:
                await app.DATABASE.workflow_runs.update_workflow_run(
                    workflow_run_id=workflow_run.workflow_run_id,
                    browser_profile_id=seed_profile_id,
                    browser_seed_source=saved_profile.source,
                    browser_sink_profile_id=None,
                )
            except Exception:
                LOG.warning("Failed to record the build test's browser seed", exc_info=True)
                if not picks_later_step_browser:
                    await app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final(
                        workflow_run_id=workflow_run.workflow_run_id,
                        failure_reason="The test run's saved browser profile could not be recorded.",
                    )
                    if dispatch_draft_workflow_id is not None:
                        await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                        dispatch_draft_workflow_id = None
                    return {
                        "ok": False,
                        "error": "The test run's saved browser profile could not be recorded; execution was not started.",
                    }
            else:
                LOG.info(
                    "ember_build_test_browser_seed_recorded",
                    workflow_run_id=workflow_run.workflow_run_id,
                    browser_seed_source=saved_profile.source,
                )

        agent_step_accounts: list[dict[str, Any]] | None = None
        if credential_gate.agent_step_connection_ids is not None:
            try:
                await record_run_connection_ids(
                    ctx.organization_id, workflow_run.workflow_run_id, credential_gate.agent_step_connection_ids
                )
            except Exception:
                LOG.warning(
                    "ember_agent_step_run_accounts_record_failed",
                    workflow_run_id=workflow_run.workflow_run_id,
                    exc_info=True,
                )
                # Off, the record holds every account and a worker without one offers every account anyway.
                if settings.EMBER_NARROW_AGENT_STEP_ACCOUNTS:
                    await app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final(
                        workflow_run_id=workflow_run.workflow_run_id,
                        failure_reason="The test run's approved accounts could not be recorded.",
                    )
                    if dispatch_draft_workflow_id is not None:
                        await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                        dispatch_draft_workflow_id = None
                    return {
                        "ok": False,
                        "error": "The test run's approved accounts could not be recorded; execution was not started.",
                    }
            if settings.EMBER_NARROW_AGENT_STEP_ACCOUNTS:
                # The result names the accounts the agent steps got, so a switch the model read can raise the card.
                offered = set(credential_gate.agent_step_connection_ids)
                try:
                    agent_step_accounts = [
                        {key: value for key, value in connection.facts().items() if key != "state"}
                        # Read as the worker reads them, so the list is what the step can select.
                        for connection in await org_connections_by_id(ctx.organization_id, workflow_run.created_by)
                        if connection.id in offered and connection.active
                    ]
                except Exception:
                    LOG.warning(
                        "ember_agent_step_accounts_read_failed",
                        workflow_run_id=workflow_run.workflow_run_id,
                        exc_info=True,
                    )

        page_state_refusal = await restore_page_state_before_run(ctx, run_session_id)
        if page_state_refusal is not None:
            await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled_if_not_final(
                workflow_run_id=workflow_run.workflow_run_id, failure_reason=page_state_refusal
            )
            if dispatch_draft_workflow_id is not None:
                await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                dispatch_draft_workflow_id = None
            if ctx.verified_prefix_block_end_session_id == run_session_id:
                _forget_browser_position(ctx)
            return _refused_before_dispatch(ctx, page_state_refusal)

        if (
            ctx.workflow_copilot_chat_id
            and execution.proposal_owner_turn_id is not None
            and execution.proposal_revision is not None
        ):
            bind_conflict: tuple[EmberProposalConflictReason, ProposalAdoptionOutcome] | None = None
            bind_unexpected = False
            async with ctx.proposal_mutation_lock:
                try:
                    await app.DATABASE.workflow_params.bind_ember_candidate_run(
                        organization_id=ctx.organization_id,
                        workflow_copilot_chat_id=ctx.workflow_copilot_chat_id,
                        expected_owner_turn_id=execution.proposal_owner_turn_id,
                        expected_revision=execution.proposal_revision,
                        expected_workflow_yaml=execution.snapshot.proposal_bind_yaml or execution.workflow_yaml,
                        workflow_run_id=workflow_run.workflow_run_id,
                        expected_workflow_run_id=ctx.proposal_workflow_run_id
                        if ctx.proposal_bind_checks_run_id
                        else _UNSET,
                    )
                except EmberProposalConflictError as conflict:
                    # A token or source this call no longer shares with ctx belongs to a candidate the turn replaced.
                    ctx_holds_call_token = (ctx.proposal_owner_turn_id, ctx.proposal_revision) == (
                        execution.proposal_owner_turn_id,
                        execution.proposal_revision,
                    ) and execution.source_is_current(ctx)
                    # Adopting on run_bound would take the other turn's run id, letting a retry bind a second run.
                    bind_conflict = (
                        conflict.reason,
                        await adopt_stored_workflow_candidate(ctx)
                        if ctx_holds_call_token and conflict.reason != "run_bound"
                        else "kept",
                    )
                except Exception:
                    bind_unexpected = True
                    LOG.warning(
                        "ember candidate run bind failed",
                        workflow_run_id=workflow_run.workflow_run_id,
                        reason="unexpected_error",
                        exc_info=True,
                    )
                else:
                    if (
                        ctx.proposal_owner_turn_id == execution.proposal_owner_turn_id
                        and ctx.proposal_revision == execution.proposal_revision
                        and execution.source_is_current(ctx)
                    ):
                        ctx.proposal_workflow_run_id = workflow_run.workflow_run_id
            if bind_conflict is not None or bind_unexpected:
                if bind_conflict is None:
                    cancel_reason = "The Ember test run could not be bound to its proposal."
                elif bind_conflict[0] == "being_accepted":
                    cancel_reason = "The Ember proposal was being accepted, so its test run was not started."
                elif bind_conflict[0] == "run_bound":
                    cancel_reason = "Another test of this Ember proposal had already started, so this one was not."
                else:
                    cancel_reason = "The Ember proposal changed before its test run started."
                await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled_if_not_final(
                    workflow_run_id=workflow_run.workflow_run_id,
                    failure_reason=cancel_reason,
                )
                if dispatch_draft_workflow_id is not None:
                    await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
                    dispatch_draft_workflow_id = None
                if bind_conflict is None:
                    return {
                        "ok": False,
                        "error": (
                            "The test run could not be bound to the pending Ember proposal, so it was not started."
                        ),
                        "data": {"run_dispatched": False, _PROPOSAL_BIND_REFUSED_KEY: True},
                    }
                reason, adoption = bind_conflict
                LOG.info(
                    "ember candidate run bind lost",
                    workflow_run_id=workflow_run.workflow_run_id,
                    proposal_owner_turn_id=execution.proposal_owner_turn_id,
                    proposal_revision=execution.proposal_revision,
                    reason=reason,
                    adoption=adoption,
                )
                return {
                    **proposal_conflict_result(ctx, lost="The test was not run.", reason=reason, adoption=adoption),
                    "data": {"run_dispatched": False, _PROPOSAL_BIND_REFUSED_KEY: True},
                }
        ctx.record_dispatched_run(workflow_run.workflow_run_id)
        ctx.pending_test_inputs[workflow_run.workflow_run_id] = test_input_sources
        if execution.outputs_not_supplied:
            LOG.info(
                "ember_test_upstream_outputs_not_supplied",
                workflow_run_id=workflow_run.workflow_run_id,
                block_labels=[item.block_label for item in execution.outputs_not_supplied],
            )
        # A seeded producer's value belongs to the run that produced it, never to this one.
        seeded_only_labels = frozenset(block_outputs_to_seed) - frozenset(labels_that_may_execute)
        if seeded_only_labels:
            ctx.seeded_only_labels_by_run_id[workflow_run.workflow_run_id] = seeded_only_labels
        skipped_prefix = _skipped_prefix_blocks(
            _executable_workflow_block_labels(workflow.workflow_definition),
            requested_labels=block_labels,
            labels_that_may_execute=labels_that_may_execute,
            frontier_start_label=frontier_start_label,
            seeded_labels=block_outputs_to_seed.keys(),
            output_sources=execution.selected_output_sources,
        )
        if skipped_prefix:
            ctx.skipped_prefix_by_run_id[workflow_run.workflow_run_id] = skipped_prefix
        # The browser session the run attaches overrides the run row's proxy in the browser layer,
        # so the proxy this run acts through is the session's whenever it declares one.
        session_made_hop, run_session_proxy_location = await browser_session_hop_proxy(ctx, run_session_id)
        ctx.last_run_proxy_from_session = session_made_hop
        ctx.last_run_proxy_location = (
            run_session_proxy_location if session_made_hop else runtime_proxy_location(workflow_run.proxy_location)
        )

        register_recorded_new_account_passwords(ctx, block_outputs_to_seed)
        # The ordinary Track-A producer owns this registry at run creation. Keeping the run id and
        # serialized values in one immutable carrier prevents a later context from vouching for it.
        origin_registry = await _bind_origin_run_redaction_registry(
            ctx,
            workflow_run_id=workflow_run.workflow_run_id,
            parameter_values=data,
            credential_ids=list(credential_gate.credential_ids),
            sensitive_parameter_keys=_sensitive_parameter_keys_requiring_resolved_values(snapshot.workflow),
            run_session_id=run_session_id,
            can_make_password=can_make_new_account_password(get_all_blocks(executing_blocks)),
        )
        if run_session_id and (
            origin_registry.contains_sensitive_values or origin_registry.awaiting_runtime_secret_values
        ):
            # A parallel tool call on this browser waits for the run: its one-time codes, worker-resolved
            # secrets, and the passwords that it makes reach the scrubber only when it ends.
            run_session_lock = browser_session_lock(ctx, session_id=run_session_id)
            await run_session_lock.acquire()
            secret_run_session_lock = run_session_lock

        # From here blocks execute and the browser moves, so the pages recorded before this run no
        # longer say where it is. Dropped now rather than on the way out, because the watchdog and
        # cancellation exits leave by paths a success-only reset never reaches.
        _forget_browser_position(ctx)

        if explicit_blank and execution.source_is_current(ctx):
            ctx.composition_verified_labels = []

        # A run that never returns a result must not read as zero blocks at the terminal;
        # the tool-return record supersedes this one.
        interim_run_id = workflow_run.workflow_run_id
        ctx.run_outcome_trace.append(interim_run_start_outcome(interim_run_id))
        ctx.open_step_run_ids.append(interim_run_id)
        await _send_run_started_update(ctx, workflow_run.workflow_run_id)
        read_next_step(ctx)
        # Only a test copy the user's Test click approved gets a Gmail capability; other blocks record why not.
        await app.AGENT_FUNCTION.prepare_gmail_hop_tokens(workflow_run=workflow_run, workflow=snapshot.workflow)

        if dispatch_to_worker:
            # Submit through the cloud executor (Temporal). The run was created against the
            # snapshot version, so the worker resolves the exact wrapped definition via
            # run.workflow_id — no workflow_override crosses the wire. block_labels/block_outputs
            # and the shared browser session reproduce the frontier re-run on the worker.
            if origin_registry.contains_sensitive_values and run_session_id:
                ctx.secret_run_browser_session_ids.add(run_session_id)
            run_submission_attempted = True
            with exclude_workflow_block_cost():
                await AsyncExecutorFactory.get_executor().execute_workflow(
                    request=None,
                    background_tasks=None,
                    organization=organization,
                    workflow_id=workflow_run.workflow_id,
                    workflow_run_id=workflow_run.workflow_run_id,
                    workflow_permanent_id=ctx.workflow_permanent_id,
                    max_steps_override=None,
                    api_key=None,
                    browser_session_id=run_session_id,
                    block_labels=executor_labels,
                    block_outputs=block_outputs_to_seed or None,
                )
        else:
            if allow_inline_code_execution and requires_sandbox:
                LOG.warning(
                    "UNSANDBOXED: executing ember workflow code in the API process because no sandbox "
                    "can take this run; the run below is NOT a sandboxed run.",
                    workflow_run_id=workflow_run.workflow_run_id,
                    workflow_permanent_id=ctx.workflow_permanent_id,
                    organization_id=ctx.organization_id,
                )
            # prepare_workflow replaced the ambient context with this run's own, so the marker is
            # scoped to this run and is inherited by the execution task created below.
            inline_run_context = skyvern_context.current()
            if inline_run_context is not None:
                inline_run_context.ember_inline_execution = True
                # prepare_workflow inherited the chat's label, which is the browser session id. A run owns its
                # downloads by run id, as a dispatched run does, and a browser cell refuses a session id as owner.
                inline_run_context.run_id = workflow_run.workflow_run_id

            inline_fence_failure = _inline_sequential_credential_fence_failure(
                workflow_run_id=workflow_run.workflow_run_id,
                sequential_credential_id=workflow_run.sequential_credential_id,
                dispatch_to_worker=dispatch_to_worker,
                block_labels=block_labels,
                labels_to_execute=labels_to_execute,
                frontier_start_label=frontier_start_label,
            )
            if inline_fence_failure is not None:
                _forget_interim_run_start(ctx, workflow_run.workflow_run_id)
                await app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final(
                    workflow_run_id=workflow_run.workflow_run_id,
                    failure_reason=inline_fence_failure["error"],
                )
                return inline_fence_failure

            await initialize_skyvern_state_file(
                workflow_run_id=workflow_run.workflow_run_id,
                organization_id=ctx.organization_id,
            )

            if origin_registry.contains_sensitive_values and run_session_id:
                ctx.secret_run_browser_session_ids.add(run_session_id)
            run_submission_attempted = True
            with exclude_workflow_block_cost():
                run_task = asyncio.create_task(
                    app.WORKFLOW_SERVICE.execute_workflow(
                        workflow_run_id=workflow_run.workflow_run_id,
                        api_key=None,
                        organization=organization,
                        browser_session_id=run_session_id,
                        block_labels=executor_labels,
                        block_outputs=block_outputs_to_seed or None,
                        # The run was created against the dispatch version, so execute that same
                        # definition: its blocks carry the persisted output-parameter rows. Executing
                        # the in-memory runtime copy instead registers block outputs against ids that
                        # were never persisted, and every consumer keyed on the definition drops them.
                        workflow_override=snapshot.workflow if dispatch_workflow is not None else runtime_workflow,
                    )
                )
    except BaseException:
        # Setup or submission failed or was cancelled, and the poll cleanup below never runs on this path.
        # BaseException so a cancellation also releases the lock, cancels a submitted run and retires its draft.
        if secret_run_session_lock is not None:
            if run_submission_attempted:
                # The start may have landed before this raised, so the run can still be filling secrets.
                _withhold_browser_until_run_secrets_arrive(ctx, origin_registry, run_session_id)
            secret_run_session_lock.release()
            secret_run_session_lock = None
        if not run_submission_attempted:
            ctx.origin_run_redaction_registry = prior_origin_registry
        if interim_run_id is not None and not run_submission_attempted:
            _forget_interim_run_start(ctx, interim_run_id)
        # No executor ever received this run, and a proposal it is bound to must not read as having a live test.
        if prepared_run_id is not None and not run_submission_attempted:
            try:
                await asyncio.shield(
                    app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final(
                        workflow_run_id=prepared_run_id,
                        failure_reason="The test run could not be set up, so execution was not started.",
                    )
                )
            except Exception:
                LOG.warning("ember_unsubmitted_run_fail_write_failed", workflow_run_id=prepared_run_id, exc_info=True)
        # The poll's finally never runs on this path, and a None entry is neither superseded nor checked for a run
        # still using the browser at turn end.
        if (
            run_submission_attempted
            and run_session_id
            and run_session_id in ctx.minted_browser_sessions
            and ctx.minted_browser_sessions[run_session_id] is None
        ):
            ctx.minted_browser_sessions[run_session_id] = workflow_run.workflow_run_id
        # The submission had not returned, so no worker owns the run yet, even at the backstop; cancel before
        # retiring the draft so a start that did land sees a canceled row.
        if run_submission_attempted:
            await asyncio.shield(_cooperative_cancel_dispatched_run(workflow_run.workflow_run_id))
        if dispatch_draft_workflow_id is not None:
            await _delete_dispatch_draft(dispatch_draft_workflow_id, ctx.organization_id)
            dispatch_draft_workflow_id = None
        raise
    finally:
        if secret_run_session_lock is not None and not run_submission_attempted:
            secret_run_session_lock.release()
            secret_run_session_lock = None
        # Every exit before submission, cancellation included, releases the minted browser; once submission was
        # attempted the run may already hold it.
        if used_fresh_run_session and run_session_id and not run_submission_attempted and not keep_run_session:
            await close_browser_session_quietly(ctx.organization_id, run_session_id)
        if run_submission_attempted:
            _release_minted_browser_claim(ctx, minted_browser_claim, restore=False)

    start_superseded_minted_browser_close(ctx, run_session_id, debug_session_id)

    active_run_association: ActiveRunSessionAssociation | None = None
    run_paused = False
    leave_run_to_owner = False
    left_by_backstop = False
    final_status: str | None = None
    run_cancelled_by_watchdog = False
    # Set once a cancel helper owns ``run_task``: it cancels the task or lets its cleanup finish.
    run_task_handed_over = False
    only_cleanup_left = False
    any_outcome_label = snapshot.workflow.workflow_definition.finally_block_label or None
    try:
        try:
            # A run on the chat's browser or carrying secrets cannot outlive the turn: only this turn guards that
            # browser and the scrubber. The mark is cleared once the run is final or the watchdog cancels it.
            if run_detached_from_chat and not origin_registry.contains_sensitive_values:
                ctx.budget_expiry_state.leavable_run_ids.append(workflow_run.workflow_run_id)
            # Inside this try so a cancellation while publishing still reaches the browser lock release below.
            if run_detached_from_chat and debug_session_id and run_session_id:
                try:
                    active_run_association = await publish_active_run_session(
                        organization_id=ctx.organization_id,
                        workflow_permanent_id=ctx.workflow_permanent_id,
                        debug_browser_session_id=debug_session_id,
                        run_browser_session_id=run_session_id,
                        workflow_run_id=workflow_run.workflow_run_id,
                        turn_id=ctx.turn_id,
                    )
                except Exception:
                    LOG.warning(
                        "Failed to publish active Ember run session",
                        organization_id=ctx.organization_id,
                        workflow_permanent_id=ctx.workflow_permanent_id,
                        workflow_run_id=workflow_run.workflow_run_id,
                        debug_browser_session_id=debug_session_id,
                        run_browser_session_id=run_session_id,
                        exc_info=True,
                    )

            # The SDK's tool timeout is RUN_BLOCKS_SAFETY_CEILING_SECONDS, so the poll keeps 10 s for the cancel
            # drain and reconcile. A client disconnect does not end the poll: the turn finishes and persists its reply.
            initial_run, initial_block_ts = await _read_progress_sources(ctx, workflow_run.workflow_run_id)
            started_monotonic = time.monotonic()
            run: WorkflowRun | None = initial_run
            exit_reason: WatchdogExitReason | None = None
            budget_seconds = max(1, RUN_BLOCKS_SAFETY_CEILING_SECONDS - 10)

            narrator_state: NarratorState | None = ctx.narrator_state
            progress_enabled = narrator_state is not None and ctx.stream is not None
            seen_block_states: dict[str, str] = {}
            prior_block_ts: datetime | None = initial_block_ts
            last_block_fetch_monotonic = 0.0
            stop_at_failed_iteration = params.get("run_every_loop_iteration") is not True
            # Unset, not the initial timestamp: a failure already recorded by the first read is still unchecked.
            iteration_check_block_ts: datetime | None = None
            failed_iteration: _FailedLoopIteration | None = None
            tick_block_rows: list[WorkflowRunBlock] | None = None

            async def _fetch_tick_block_rows() -> list[WorkflowRunBlock]:
                # One read per poll, shared by the narrator and the failed-iteration check.
                nonlocal tick_block_rows
                if tick_block_rows is None:
                    tick_block_rows = await app.DATABASE.observer.get_workflow_run_blocks(
                        workflow_run_id=workflow_run.workflow_run_id,
                        organization_id=ctx.organization_id,
                    )
                return tick_block_rows

            while True:
                await asyncio.sleep(RUN_BLOCKS_POLL_INTERVAL_SECONDS)

                run, block_ts = await _read_progress_sources(ctx, workflow_run.workflow_run_id)
                tick_block_rows = None

                if progress_enabled:
                    assert narrator_state is not None
                    tick_result = await narrator_poll_tick(
                        narrator_state,
                        current_block_ts=block_ts,
                        prior_block_ts=prior_block_ts,
                        last_block_fetch_monotonic=last_block_fetch_monotonic,
                        seen_block_states=seen_block_states,
                        fetch_block_statuses=_fetch_tick_block_rows,
                        stream=ctx.stream,
                        narrative_block_attempts=ctx.narrative_block_attempts,
                        workflow_run_id=workflow_run.workflow_run_id,
                    )
                    prior_block_ts = tick_result.prior_block_ts
                    last_block_fetch_monotonic = tick_result.last_block_fetch_monotonic

                if run and WorkflowRunStatus(run.status).is_final():
                    if (
                        run_task is not None
                        and not run_task.done()
                        and run.status != WorkflowRunStatus.canceled
                        and not await _only_cleanup_left(run, ctx.organization_id, any_outcome_label)
                    ):
                        if time.monotonic() - started_monotonic >= budget_seconds:
                            exit_reason = "ceiling"
                            break
                        continue
                    final_status = run.status
                    only_cleanup_left = run.status != WorkflowRunStatus.canceled
                    _unmark_leavable_run(ctx, workflow_run.workflow_run_id)
                    exit_reason = "success"
                    break

                if run_task is not None and run_task.done():
                    # Row not terminal yet — shared reconcile path below flips
                    # most of these back to success after post-drain reread.
                    # Dispatched runs have no in-process task, so loop exit is anchored purely
                    # on the DB-terminal status check above.
                    exit_reason = "task_exit_unfinalized"
                    break

                if run is not None and run.status == WorkflowRunStatus.paused.value:
                    exit_reason = "paused"
                    run_paused = True
                    break

                if (
                    run is not None
                    and run.waiting_for_verification_code
                    and workflow_run.workflow_run_id not in ctx.budget_expiry_state.leavable_run_ids
                    and (turn_seconds_left := _ember_seconds_remaining(ctx)) is not None
                ):
                    # The turn cancels this run when its time is up, so the wait for a typed code ends before that.
                    with contained_effect(
                        "end the code wait with the turn", workflow_run_id=workflow_run.workflow_run_id
                    ):
                        await end_code_wait_after(run, turn_seconds_left)

                if progress_enabled and run is not None:
                    inbox_facts = await read_code_wait_inbox_facts(ctx.organization_id, workflow_run.workflow_run_id)
                    if inbox_facts:
                        assert narrator_state is not None
                        await emit_progress_narration(
                            narrator_state=narrator_state,
                            stream=ctx.stream,
                            progress_text=f"Waiting for a verification code. {inbox_facts}.",
                            iteration=narrator_state.current_iteration,
                            client_gone=False,
                        )

                if stop_at_failed_iteration and block_ts is not None and block_ts != iteration_check_block_ts:
                    try:
                        failed_iteration = _failed_loop_iteration_carried_past(await _fetch_tick_block_rows())
                    except Exception:
                        LOG.warning(
                            "Ember test block rows read failed",
                            workflow_run_id=workflow_run.workflow_run_id,
                            exc_info=True,
                        )
                    else:
                        iteration_check_block_ts = block_ts
                        if failed_iteration is not None:
                            exit_reason = "loop_iteration_failed"
                            break

                if time.monotonic() - started_monotonic >= budget_seconds:
                    exit_reason = "ceiling"
                    break

            if exit_reason is not None and exit_reason not in ("success", "paused"):
                # A paused run is waiting for a person, so it is deliberately excluded here:
                # cancelling it would destroy the very state the person was asked to act on.
                # Pre-cancel read first: a legitimate self-finalize (user/block
                # cancel, or any terminal the run wrote itself) can land between
                # the last poll and here, and trusting it avoids the
                # synthetic-``canceled`` ambiguity that the post-drain reread
                # has to exclude. Then cancel + reread +
                # ``_trusted_post_drain_status`` applies SKY-9167's success-race
                # recovery uniformly to both non-success exit reasons.
                _unmark_leavable_run(ctx, workflow_run.workflow_run_id)
                pre_cancel_run = await _safe_read_workflow_run(
                    workflow_run.workflow_run_id, ctx.organization_id, context="pre-cancel"
                )
                if pre_cancel_run is not None and WorkflowRunStatus(pre_cancel_run.status).is_final():
                    final_status = pre_cancel_run.status
                    only_cleanup_left = await _only_cleanup_left(pre_cancel_run, ctx.organization_id, any_outcome_label)
                    run = pre_cancel_run
                    exit_reason = "success"
                else:
                    if pre_cancel_run is not None:
                        run = pre_cancel_run
                    if run is None or not WorkflowRunStatus(run.status).is_final():
                        if run_task is not None:
                            await _cancel_run_task_if_not_final(
                                run_task,
                                workflow_run.workflow_run_id,
                                ctx.organization_id,
                                any_outcome_label,
                            )
                            run_task_handed_over = True
                        else:
                            # Dispatched run — cooperative DB cancel so the worker stops.
                            await _cooperative_cancel_dispatched_run(workflow_run.workflow_run_id)
                        run_cancelled_by_watchdog = True
                        run = await _safe_read_workflow_run(
                            workflow_run.workflow_run_id, ctx.organization_id, context="post-drain"
                        )
                    trusted = _trusted_post_drain_status(run)
                    if trusted is not None:
                        final_status = trusted
                        exit_reason = "success"

            await _halt_turn_if_superseded(
                ctx,
                run,
                workflow_run_id=workflow_run.workflow_run_id,
            )

            if exit_reason != "success":
                assert exit_reason is not None  # narrows for mypy; outer check excludes "success" but not None
                if not run_paused:
                    origin_registry = (
                        await _complete_origin_run_redaction_registry_from_runtime(
                            ctx, workflow_run.workflow_run_id, origin_registry
                        )
                        or origin_registry
                    )
                if origin_registry.awaiting_runtime_secret_values:
                    await register_saved_new_account_passwords(ctx, run_session_id, workflow_run.workflow_run_id)
                watchdog_block_rows, watchdog_blocks = await _recorded_watchdog_block_receipts(
                    workflow_run.workflow_run_id,
                    ctx.organization_id,
                )
                if failed_iteration is not None:
                    # Recounted after the cancel: iterations kept starting until the run saw it.
                    failed_iteration = _failed_loop_iteration_carried_past(watchdog_block_rows) or failed_iteration
                    LOG.info(
                        "ember_test_stopped_at_failed_iteration",
                        workflow_run_id=workflow_run.workflow_run_id,
                        loop_label=failed_iteration.loop_label,
                        failed_iteration_index=failed_iteration.iteration_index,
                        iterations_started=failed_iteration.iterations_started,
                        loop_length=failed_iteration.total_iterations,
                    )
                error_msg = await _watchdog_error_message(
                    exit_reason,
                    ctx,
                    workflow_run.workflow_run_id,
                    run,
                    budget_seconds,
                    dispatch_to_worker,
                    origin_registry,
                    failed_iteration=failed_iteration,
                )
                user_facing_summary = _watchdog_user_facing_summary(exit_reason, budget_seconds, run, failed_iteration)
                # This exit is not terminal, so a run still owed its handoff has one-time codes or
                # worker-resolved secrets the scrubber cannot catch yet: live page facts stay out.
                secrets_unregistered = _origin_run_secrets_unregistered(origin_registry, workflow_run.workflow_run_id)
                await _attach_page_loading_facts(
                    watchdog_block_rows, watchdog_blocks, ctx.organization_id, withhold_urls=secrets_unregistered
                )
                # Dispatched runs: the worker owns the run session, so do not attach to it over CDP.
                current_url, page_title = (
                    ("", "")
                    if dispatch_to_worker or secrets_unregistered
                    else await _fallback_page_info(ctx, session_id_override=run_session_id)
                )
                await _observe_completed_run_outputs(
                    ctx, execution, workflow_run, watchdog_block_rows, seeded_only_labels
                )
                _reconcile_narrative_block_attempts(ctx, watchdog_block_rows)
                result: dict[str, Any] = {
                    "ok": False,
                    "error": error_msg,
                    "data": {
                        "workflow_run_id": workflow_run.workflow_run_id,
                        "requested_block_labels": list(block_labels),
                        "planned_block_labels": list(labels_to_execute),
                        "overall_status": run.status if run is not None else None,
                        "credits_used": _run_credits_used(run),
                        "failure_reason": user_facing_summary,
                        "current_url": current_url,
                        "current_url_live_observed": bool(current_url) and not dispatch_to_worker,
                        "page_title": page_title,
                        # Omitting this reads downstream as "run session unknown", which grants a
                        # scout-sourced page post-run identity on exactly the fresh-session path.
                        "browser_session_id": run_session_id,
                        "blocks": watchdog_blocks,
                        "run_duration_seconds": round(time.monotonic() - started_monotonic),
                    },
                }
                _attach_run_session_facts(
                    result["data"],
                    used_fresh_run_session=used_fresh_run_session,
                    run_detached_from_chat=run_detached_from_chat,
                    chat_browser_opened_for_run=chat_browser_opened_for_run,
                    continued_earlier_test=resume_session_id is not None,
                    on_desktop_machine=machine is not None,
                    run_ok=False,
                    page_evidence=_same_run_page_evidence_for_result(ctx, workflow_run.workflow_run_id),
                )
                _attach_loop_inputs(result["data"], execution, workflow_run.workflow_run_id, watchdog_block_rows)
                _attach_block_fact_projection(
                    result["data"],
                    watchdog_block_rows,
                    _retained_action_observations_by_label(watchdog_blocks),
                    unreported_predecessor_labels=_unreported_predecessor_labels(watchdog_blocks),
                    withhold_end_urls=secrets_unregistered,
                )
                for watchdog_block in watchdog_blocks:
                    watchdog_block.pop("action_trace", None)
                result["data"]["control_signal"] = {
                    "kind": f"watchdog_{exit_reason}",
                    "user_facing_summary": user_facing_summary,
                }
                result["data"]["user_facing_summary"] = user_facing_summary
                if execution.reused_origin_input_keys:
                    result["data"]["reused_origin_input_keys"] = list(execution.reused_origin_input_keys)
                _attach_reused_origin_outputs(result["data"], execution)
                if agent_step_accounts is not None:
                    result["data"]["agent_step_accounts"] = agent_step_accounts
                if new_exit_receipt is not None:
                    result["data"]["new_exit"] = new_exit_receipt.model_dump(mode="json")
                if run_cancelled_by_watchdog:
                    result[_INTERNAL_RUN_CANCELLED_BY_WATCHDOG_KEY] = True
                failed_result = newest_failed_block(result["data"]["blocks"])
                watchdog_locator_observations = (
                    None
                    if secrets_unregistered
                    else await _observe_authored_locators(
                        ctx,
                        run_session_id=run_session_id,
                        failed_block_code=_failed_block_code(workflow, failed_result),
                        worker_owned=dispatch_to_worker,
                        observation_deadline_exceeded=ctx.ember_total_timeout_exceeded,
                    )
                )
                if watchdog_locator_observations is not None:
                    result["data"]["authored_locator_observations"] = watchdog_locator_observations
                return _ExecutionResult(result, execution)
        except asyncio.CancelledError:
            # A paused run waits on a person, and a live run the backstop may leave is its owner's to finish, so the
            # finally adopts either instead of cancelling it. Stop, shutdown and this tool's timeout still cancel.
            left_by_backstop = _backstop_may_leave_run_running(
                turn_deadline, ctx.budget_expiry_state, workflow_run.workflow_run_id
            )
            leave_run_to_owner = run_paused or left_by_backstop
            LOG.info(
                "ember_build_test_cancellation_disposition",
                left_to_owner=leave_run_to_owner,
                run_paused=run_paused,
                backstop_expired=turn_deadline is not None and turn_deadline.expired(),
                run_detached_from_chat=run_detached_from_chat,
                contains_sensitive_values=origin_registry.contains_sensitive_values,
                dispatched=run_task is None,
                workflow_run_id=workflow_run.workflow_run_id,
            )
            if leave_run_to_owner:
                raise
            cancel_cleanup = asyncio.ensure_future(
                _cancel_run_task_if_not_final(
                    run_task, workflow_run.workflow_run_id, ctx.organization_id, any_outcome_label
                )
                if run_task is not None
                # Dispatched run: no in-process task, cooperatively flip the DB status instead.
                else _cooperative_cancel_dispatched_run(workflow_run.workflow_run_id)
            )
            run_task_handed_over = True
            # Held and shielded so a second cancellation cannot interrupt it: it then outlives tool teardown.
            _DETACHED_CLEANUP_TASKS.add(cancel_cleanup)
            cancel_cleanup.add_done_callback(_DETACHED_CLEANUP_TASKS.discard)
            cancel_cleanup.add_done_callback(_log_detached_cleanup_failure)
            await asyncio.shield(cancel_cleanup)
            raise
        finally:
            leave_run_to_owner = leave_run_to_owner or run_paused
            # Only the backstop's own leave stays marked: a paused run that returned normally was not left by it.
            if not left_by_backstop:
                _unmark_leavable_run(ctx, workflow_run.workflow_run_id)
            if run_task is not None and not run_task.done():
                if leave_run_to_owner:
                    # The inline executor coroutine is what finishes the run, so it outlives this tool call.
                    detached_task = asyncio.create_task(
                        _retire_snapshot_after_execution(
                            run_task,
                            dispatch_draft_workflow_id,
                            workflow_run.workflow_run_id,
                            ctx.organization_id,
                            ctx=ctx,
                            execution=execution,
                            run=workflow_run,
                            seeded_only_labels=seeded_only_labels,
                        )
                    )
                    _DETACHED_CLEANUP_TASKS.add(detached_task)
                    detached_task.add_done_callback(_DETACHED_CLEANUP_TASKS.discard)
                    detached_task.add_done_callback(_log_detached_cleanup_failure)
                elif not run_task_handed_over:
                    if only_cleanup_left:
                        _let_run_cleanup_finish(run_task, workflow_run.workflow_run_id)
                    else:
                        run_task.cancel()
            # Soft-delete the pinned draft so it never lingers as the latest version. Gated on a final
            # run state: on the normal path the poll loop only exits once the run is terminal, but an
            # unexpected exception can reach here before the worker has loaded the draft, and deleting
            # it then would 404 the worker's get_workflow(run.workflow_id). Runs on every exit path
            # (success fall-through, failure return, cancel raise).
            if dispatch_draft_workflow_id is not None:
                await _delete_dispatch_draft_if_run_final(
                    dispatch_draft_workflow_id, workflow_run.workflow_run_id, ctx.organization_id
                )

        # Skip the rebind when the run used a browser other than the chat's, so the chat's stays
        # the context session for the rest of the turn.
        if not run_detached_from_chat and run and run.browser_session_id:
            async with browser_session_recovery(ctx):
                ctx.browser_session_id = run.browser_session_id

        blocks = await _chronological_run_block_rows(workflow_run.workflow_run_id, ctx.organization_id)
        await _observe_completed_run_outputs(ctx, execution, workflow_run, blocks, seeded_only_labels)
        _reconcile_narrative_block_attempts(ctx, blocks)

        results = []
        block_outputs_by_label: dict[str, Any] = {}
        for block in blocks:
            block_result = _recorded_run_block_result(block)
            block_result["duration_seconds"] = _block_duration_seconds(block)
            if hasattr(block, "output") and block.output:
                block_result["extracted_data"] = redact_totp_runtime_values(_screened_failure_output(block.output))
                if block.label is not None:
                    block_outputs_by_label[block.label] = block.output
            results.append(block_result)

        run_block_rows = blocks
        ran_labels = {block.label for block in blocks if block.status in _EXECUTED_BLOCK_STATUSES}
        executed_block_labels = [label for label in labels_to_execute if label in ran_labels]
        ctx.last_executed_block_labels = list(executed_block_labels)
        ctx.last_run_blocks_block_ids = list(
            dict.fromkeys(block.workflow_run_block_id for block in run_block_rows if block.workflow_run_block_id)
        )
        ctx.last_run_outcome_block_ids = _outcome_stamp_block_ids(run_block_rows)
        ctx.last_run_blocks_block_labels = list(dict.fromkeys(block.label for block in run_block_rows if block.label))

        actions_by_task = await _attach_action_traces(blocks, results, ctx.organization_id, include_completed=True)
        await _attach_ai_fallback_facts(
            blocks,
            results,
            actions_by_task,
            workflow_run_id=workflow_run.workflow_run_id,
            organization_id=ctx.organization_id,
        )
        origin_registry = (
            await _complete_origin_run_redaction_registry_from_runtime(
                ctx, workflow_run.workflow_run_id, origin_registry
            )
            or origin_registry
        )
        run_carried_secrets = _origin_registry_contains_sensitive_values(origin_registry, workflow_run.workflow_run_id)
        # A final status does not mean the handoff arrived: the worker's publish can fail or land late.
        secrets_unregistered = _origin_run_secrets_unregistered(origin_registry, workflow_run.workflow_run_id)
        await _attach_page_loading_facts(blocks, results, ctx.organization_id, withhold_urls=secrets_unregistered)
        await _attach_failed_block_screenshots(blocks, results, ctx.organization_id)

        # final_status is guaranteed set here: every non-success exit returns
        # above, and the success path always populates final_status.
        assert final_status is not None
        run_ok = WorkflowRunStatus(final_status) == WorkflowRunStatus.completed
        if (
            not run_ok
            and used_fresh_run_session
            and starts_at_workflow_head
            and browser_seed is None
            and new_exit_receipt is None
        ):
            start_build_test_prestart(ctx, run_proxy_location)

        action_observations = _retained_action_observations(results)
        per_block_action_observations = _retained_action_observations_by_label(results)
        unreported_predecessor_labels = _unreported_predecessor_labels(results)

        outside_cancel = _outside_cancel_fact(final_status, run, results)
        action_trace_summary: list[str] = []
        newest_failed = newest_failed_block(results) if outside_cancel is None else None
        failing_code_line: int | None = None
        if newest_failed is not None:
            action_trace_summary = _failure_action_trace_summary(newest_failed)
            failing_code_line = _failing_code_line(newest_failed.get("action_trace"))
        failed_block_code = _failed_block_code(snapshot.workflow, newest_failed)

        solver_attempt = _capture_solver_facts_and_strip_traces(results)

        browser_facts = (await _runs_browser_facts(ctx, [workflow_run.workflow_run_id]))[workflow_run.workflow_run_id]
        result_data: dict[str, Any] = {
            "browser": browser_facts.browser,
            **({"new_exit": new_exit_receipt.model_dump(mode="json")} if new_exit_receipt is not None else {}),
            "workflow_run_id": workflow_run.workflow_run_id,
            "workflow_id": snapshot.workflow.workflow_id,
            "browser_session_id": run_session_id,
            "browser_family": browser_facts.browser_family,
            "overall_status": final_status,
            "credits_used": _run_credits_used(run),
            "requested_block_labels": list(block_labels),
            "planned_block_labels": list(labels_to_execute),
            "executed_block_labels": executed_block_labels,
            "frontier_start_label": frontier_start_label,
            "blocks": results,
            SOLVER_ATTEMPT_KEY: solver_attempt,
            "action_trace_summary": action_trace_summary,
            "failing_code_line": failing_code_line,
            "action_observations": action_observations,
        }
        if run_ok and (not_run_block_labels := [label for label in labels_to_execute if label not in ran_labels]):
            result_data["not_run_block_labels"] = not_run_block_labels
        result_data["run_duration_seconds"] = round(time.monotonic() - started_monotonic)
        if runtime_frontier_anchor_url is not None:
            result_data["runtime_frontier_anchor_url"] = runtime_frontier_anchor_url
        if runtime_frontier_starter_url_seeded:
            result_data["runtime_frontier_starter_url_seeded"] = True
        if execution.reused_origin_input_keys:
            result_data["reused_origin_input_keys"] = list(execution.reused_origin_input_keys)
        _attach_reused_origin_outputs(result_data, execution)
        if agent_step_accounts is not None:
            result_data["agent_step_accounts"] = agent_step_accounts
        if not run_ok and run and run.failure_reason:
            result_data["failure_reason"] = redact_totp_runtime_values(_without_typed_input(run.failure_reason))
        if not run_ok and run and run.failure_category:
            failure_category = without_output_only_categories(run.failure_category)
            if failure_category:
                result_data["failure_category"] = failure_category
        if outside_cancel is not None:
            result_data[OUTSIDE_CANCEL_KEY] = outside_cancel.model_dump(mode="json", exclude_none=True)
        _attach_loop_inputs(result_data, execution, workflow_run.workflow_run_id, run_block_rows)
        _attach_block_fact_projection(
            result_data,
            run_block_rows,
            per_block_action_observations,
            unreported_predecessor_labels=unreported_predecessor_labels,
            withhold_end_urls=secrets_unregistered,
        )

        output_identity_workflow = snapshot.workflow
        result_data["requested_output_parameter_definitions"] = _requested_output_parameter_definitions(
            workflow_run_id=workflow_run.workflow_run_id,
            workflow=output_identity_workflow,
        )

        registered_outputs_by_label = await _attach_registered_output_parameter_values(
            workflow_run_id=workflow_run.workflow_run_id,
            workflow=output_identity_workflow,
            data=result_data,
            persisted_output_parameters=all_output_params,
            excluded_block_labels=seeded_only_labels,
        )
        # The run's terminal facts are known here, so the outcome is committed before any
        # browser-dependent probe: a probe the turn deadline cancels must not erase what the run did.
        # The post-run capture that drops another run's page now happens after the record, and the
        # anti-bot read has no run-id check of its own, so stale evidence would grade this run.
        if not post_run_inspection_cleanly_matches(ctx.composition_page_evidence, workflow_run.workflow_run_id):
            ctx.composition_page_evidence = None

        for label, output in registered_outputs_by_label.items():
            if isinstance(output, dict) and output:
                block_outputs_by_label[label] = output

        # The record below derives "fully tested" from these credits and prefers its own
        # extracted_data for terminal replies, so both have to land before it, not after.
        completed_result_labels = {
            label
            for result_row in results
            if result_row.get("status") == "completed"
            if isinstance((label := result_row.get("label")), str)
        }
        untaken_branch_labels = _untaken_branch_labels(
            snapshot.workflow.workflow_definition, run_block_rows, labels_to_execute
        )
        run_fully_completed = (
            run_ok
            and bool(labels_to_execute)
            and (set(labels_to_execute) - set(untaken_branch_labels)).issubset(completed_result_labels)
            and all(result_row.get("status") == "completed" for result_row in results)
        )
        if execution.source_is_current(ctx):
            # A conditional that ran here chose again, so what it routed around before no longer holds.
            ctx.untaken_branch_labels = {
                label: conditional_label
                for label, conditional_label in ctx.untaken_branch_labels.items()
                if conditional_label not in ran_labels
            }
        if run_fully_completed and execution.source_is_current(ctx):
            # Credit belongs to a browser, not to the workflow. A run given its own browser proves
            # only what it ran there; blocks proven in the browser this one replaced never touched
            # it, and keeping them would let a later continuation resume here expecting their state.
            existing_prefix = (
                [] if used_fresh_run_session or starts_on_unproven_chat_page else list(ctx.verified_prefix_labels or [])
            )
            settled = {
                label: conditional_label
                for label, conditional_label in ctx.untaken_branch_labels.items()
                if label not in completed_result_labels
            }
            settled.update(untaken_branch_labels)
            # A conditional that switched branches leaves blocks credited off the path it now takes, so the
            # chain is re-earned from this run rather than kept with a hole in it.
            if set(settled) & (set(existing_prefix) | set(ctx.composition_verified_labels or [])):
                existing_prefix = []
                ctx.composition_verified_labels = []
            existing_set = set(existing_prefix)
            for label in labels_to_execute:
                if label not in existing_set and label not in settled:
                    existing_prefix.append(label)
                    existing_set.add(label)
            ctx.untaken_branch_labels = settled
            ctx.verified_prefix_labels = existing_prefix
            _credit_composition_verified_labels(ctx, labels_to_execute, start_provenance)

        response = _ExecutionResult(build_run_blocks_response(run_ok, result_data), execution)
        _commit_run_blocks_record(ctx, response)
        await _capture_delivered_output_files(ctx, response)
        result_data = response["data"]
        results = result_data["blocks"]

        current_url, post_run_page_evidence = await _attach_post_run_browser_enrichment(
            ctx,
            result_data,
            workflow=snapshot.workflow,
            workflow_run_id=workflow_run.workflow_run_id,
            run_block_rows=run_block_rows,
            results=results,
            block_outputs_by_label=block_outputs_by_label,
            failed_block_code=failed_block_code,
            run_session_id=run_session_id,
            dispatch_to_worker=dispatch_to_worker,
            run_ok=run_ok,
            used_fresh_run_session=used_fresh_run_session,
            run_detached_from_chat=run_detached_from_chat,
            chat_browser_opened_for_run=chat_browser_opened_for_run,
            continued_earlier_test=resume_session_id is not None,
            on_desktop_machine=machine is not None,
            origin_registry=origin_registry,
        )
        settle_terminal_challenge_after_enrichment(ctx, response)
        settled_page_evidence = post_run_page_evidence or ctx.composition_page_evidence
        if outside_cancel is None and bind_post_run_page_evidence(
            ctx,
            result_data,
            # Singular selectors are stripped at this boundary; page_evidence_refs reaches a prompt.
            model_visible_composition_evidence(settled_page_evidence) if settled_page_evidence else None,
            regraded=_build_recorded_build_test_outcome(
                ctx,
                response,
                execution.outcome,
                response.get(_INTERNAL_GOAL_PATH_OMISSIONS_KEY),
            ),
        ):
            execution.build_outcome = ctx.latest_recorded_build_test_outcome
        _update_verification_evidence_from_run_result(ctx, response)

        # Update verified prefix state ONLY on a fully-successful run. A failed
        # suffix run leaves the browser in post-failure state, so we must not
        # trust blocks that individually succeeded inside it.
        if run_fully_completed and execution.source_is_current(ctx):
            for label, output in block_outputs_by_label.items():
                # Seeded as-is into the next run's `<label>_output`, so the block's own registered value is
                # kept rather than the {output_key: value} map the result packet shows.
                output_parameter = snapshot.workflow.get_output_parameter(label)
                registered = registered_outputs_by_label.get(label, {})
                if output_parameter is not None and output_parameter.key in registered:
                    output = registered[output_parameter.key]
                ctx.verified_block_outputs[label] = output
                carrier = ctx.repair_origin_outputs
                if isinstance(carrier, RunOutputCarrier):
                    source = carrier.sources.get(workflow_run.workflow_run_id)
                    if source is not None and label in source.snapshot.outputs and label not in seeded_only_labels:
                        carrier.verified_sources[label] = SelectedOutputSource(
                            label, workflow_run.workflow_run_id, "verified", source.snapshot
                        )
            # Rebuilt from this run's rows alone: the position was forgotten at dispatch, and the
            # browser these pages describe is the one this run used.
            ctx.verified_prefix_block_end_urls = _block_end_urls_by_label(run_block_rows)
            ctx.verified_prefix_block_end_session_id = run_session_id
            # A finally block runs after the body and can move the browser without changing its URL
            # (a client-side sign-out, say), so a run that executed one cannot say where the browser
            # ended: leave the position unproven and let the next plan restart from the head.
            finally_label = snapshot.workflow.workflow_definition.finally_block_label
            finally_ran = bool(finally_label) and any(row.label == finally_label for row in run_block_rows)
            ctx.verified_prefix_terminal_label = None if finally_ran or not run_block_rows else run_block_rows[-1].label
            # The planner compares that position in place and never shows it; only the continuation
            # URL is seeded into a later run's workflow, so that alone is withheld after a credential run.
            if run_carried_secrets:
                ctx.verified_prefix_current_url = None
            else:
                verified_current_url = _valid_runtime_anchor_url(current_url)
                if verified_current_url is not None:
                    ctx.verified_prefix_current_url = verified_current_url

        return response
    finally:
        # A run left to its owner keeps its association so the pane still follows it; the next run replaces it.
        if active_run_association is not None and not leave_run_to_owner:
            try:
                await clear_active_run_session(
                    organization_id=active_run_association.organization_id,
                    debug_browser_session_id=active_run_association.debug_browser_session_id,
                    generation=active_run_association.generation,
                )
            except Exception:
                LOG.warning(
                    "Failed to clear active Ember run session",
                    organization_id=active_run_association.organization_id,
                    workflow_run_id=active_run_association.workflow_run_id,
                    debug_browser_session_id=active_run_association.debug_browser_session_id,
                    generation=active_run_association.generation,
                    exc_info=True,
                )
        _withhold_browser_until_run_secrets_arrive(ctx, origin_registry, run_session_id)
        if run_session_id and run_session_id in ctx.minted_browser_sessions:
            # Keep the run id so turn-end cleanup can close the browser after an outliving run releases it.
            ctx.minted_browser_sessions[run_session_id] = workflow_run.workflow_run_id
        if secret_run_session_lock is not None:
            secret_run_session_lock.release()


RunSelectedBy = Literal["explicit", "carried_from_chat", "latest_for_workflow"]

_FINAL_RUN_STATUSES = [status for status in WorkflowRunStatus if status.is_final()]
_NEWER_FINISHED_RUNS_LIMIT = 5
_BROWSER_FAMILY_NOT_RECORDED = "not_recorded"
_BROWSER_FAMILY_UNAVAILABLE = "unavailable"
_BROWSER_CATEGORY_PHRASES: dict[RunBrowserCategory, str] = {
    "skyvern_run": "a Skyvern-run browser",
    "outside_provider": "a hosted browser from an outside provider",
}
_BROWSER_NOT_RECORDED_TEXT = "This run's browser was not recorded."
_BROWSER_CATEGORY_UNKNOWN_TEXT = (
    "This run's browser was recorded, but whether it was Skyvern-run or from an outside provider is not known."
)
_RUN_PROXY_TEXTS: dict[RunProxyKind, str] = {
    "none": " It went out without a proxy.",
    "residential": " It went out through a residential proxy.",
    "isp": " It went out through an ISP proxy.",
    "custom": " It went out through a custom proxy.",
}
_SAVED_RUNS_UNSET_PROXY_TEXT = (
    " Saved runs of this agent already treat its unset proxy_location as RESIDENTIAL, so setting RESIDENTIAL can change"
    " how its tests go out but changes nothing about how saved runs go out."
)
_BROWSER_LOOKUP_FAILED_TEXT = "This run's browser could not be looked up."
_CHAT_TESTS_MIXED_BROWSERS_TEXT = " The build tests in this chat used more than one kind of browser."


class NewerFinishedRun(TypedDict):
    browser: NotRequired[str]
    workflow_run_id: str
    status: str
    created_at: str
    trigger_type: str | None
    browser_family: NotRequired[str]


class RunSelectionFacts(TypedDict):
    selected_by: RunSelectedBy
    created_at: NotRequired[str]
    trigger_type: NotRequired[str | None]
    newer_finished_runs: NotRequired[list[NewerFinishedRun]]
    newer_finished_runs_unavailable: NotRequired[Literal[True]]


class RunBrowserFacts(NamedTuple):
    browser: str
    browser_family: str


def _run_browser_text(record: RunBrowserRecord | None, test_categories: set[RunBrowserCategory | None]) -> str:
    if record is None:
        return _BROWSER_NOT_RECORDED_TEXT
    proxy_text = _RUN_PROXY_TEXTS[record.proxy] if record.proxy else ""
    if record.family is None:
        return _BROWSER_NOT_RECORDED_TEXT + proxy_text
    category = record.category
    if category is None:
        return _BROWSER_CATEGORY_UNKNOWN_TEXT + proxy_text
    text = f"This run used {_BROWSER_CATEGORY_PHRASES[category]}.{proxy_text}"
    known_test_categories = {test_category for test_category in test_categories if test_category is not None}
    if len(known_test_categories) > 1:
        return text + _CHAT_TESTS_MIXED_BROWSERS_TEXT
    if None in test_categories or not known_test_categories:
        return text
    (test_category,) = known_test_categories
    if test_category == category:
        return text
    return f"{text} The build tests in this chat used {_BROWSER_CATEGORY_PHRASES[test_category]}."


async def _saved_runs_proxy_text(ctx: EmberContext) -> str:
    if not app.AGENT_FUNCTION.saved_runs_without_proxy_go_residential():
        return ""
    try:
        saved = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
            ctx.workflow_permanent_id, organization_id=ctx.organization_id
        )
        return _SAVED_RUNS_UNSET_PROXY_TEXT if saved.proxy_location is None else ""
    except Exception:
        LOG.warning("Saved agent's proxy unavailable", workflow_permanent_id=ctx.workflow_permanent_id, exc_info=True)
        return ""


async def _runs_browser_facts(ctx: EmberContext, run_ids: list[str]) -> dict[str, RunBrowserFacts]:
    try:
        test_run_ids = list(dict.fromkeys([*ctx.chat_recorded_test_run_ids, *ctx.dispatched_run_ids_this_turn]))
        records = await app.AGENT_FUNCTION.get_run_browser_records(
            ctx.organization_id, list(dict.fromkeys([*run_ids, *test_run_ids]))
        )
    except Exception:
        LOG.warning("Run browser records unavailable", run_ids=run_ids, exc_info=True)
        return {run_id: RunBrowserFacts(_BROWSER_LOOKUP_FAILED_TEXT, _BROWSER_FAMILY_UNAVAILABLE) for run_id in run_ids}
    saved_runs_text = await _saved_runs_proxy_text(ctx) if set(run_ids) & set(test_run_ids) else ""
    facts: dict[str, RunBrowserFacts] = {}
    for run_id in run_ids:
        record = records[run_id] if run_id in records else None
        test_categories = {
            records[test_id].category if test_id in records else None for test_id in test_run_ids if test_id != run_id
        }
        facts[run_id] = RunBrowserFacts(
            _run_browser_text(record, test_categories) + (saved_runs_text if run_id in test_run_ids else ""),
            (record.family if record else None) or _BROWSER_FAMILY_NOT_RECORDED,
        )
    return facts


def _run_credits_used(run: WorkflowRun | None) -> int | None:
    return None if run is None else run.credits_used + run.cached_credits_used


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


_QUOTA_UNREADABLE_NOTE = "The account's credits could not be read just now, so no credit numbers are shown."
_RUN_CREDITS_NOTE_TIMEOUT_SECONDS = 2
_RUN_CREDIT_AMOUNT_KEYS = ("live_credits_used", "cached_credits_used", "credits_used")


def _run_timing_and_credits(run: WorkflowRun) -> dict[str, str | int]:
    facts: dict[str, str | int] = {}
    started_at = _as_utc(run.started_at) if run.started_at is not None else None
    finished_at = _as_utc(run.finished_at) if run.finished_at is not None else None
    if started_at is not None:
        facts["started_at"] = started_at.isoformat()
    if finished_at is not None:
        facts["finished_at"] = finished_at.isoformat()
    if (
        WorkflowRunStatus(run.status).is_final()
        and started_at is not None
        and finished_at is not None
        and finished_at >= started_at
    ):
        facts["execution_duration_seconds"] = round((finished_at - started_at).total_seconds())
    facts["live_credits_used"] = run.credits_used
    facts["cached_credits_used"] = run.cached_credits_used
    facts["credits_used"] = run.credits_used + run.cached_credits_used
    return facts


async def _run_credits_note(organization_id: str) -> str | None:
    try:
        usage = await asyncio.wait_for(
            app.AGENT_FUNCTION.get_organization_usage_quota(organization_id=organization_id),
            _RUN_CREDITS_NOTE_TIMEOUT_SECONDS,
        )
    except Exception:
        LOG.warning(
            "Run credits withheld: organization usage unreadable", organization_id=organization_id, exc_info=True
        )
        return _QUOTA_UNREADABLE_NOTE
    return usage.credits_note


def _gate_run_credits(data: Mapping[str, Any], credits_note: str | None) -> dict[str, Any]:
    run_final = WorkflowRunStatus(data["overall_status"]).is_final()
    gated: dict[str, Any] = {}
    for key, value in data.items():
        if key not in _RUN_CREDIT_AMOUNT_KEYS:
            gated[key] = value
        elif credits_note is not None:
            gated.setdefault("credits_note", credits_note)
        else:
            gated[key] = value
            if key == "credits_used" and not run_final:
                gated["credits_accrued_so_far"] = True
    return gated


async def _run_selection_facts(
    run: WorkflowRun,
    *,
    organization_id: str,
    workflow_permanent_id: str,
    selected_by: RunSelectedBy,
) -> RunSelectionFacts:
    facts = RunSelectionFacts(selected_by=selected_by)
    try:
        selected_created_at = _as_utc(run.created_at)
        facts["created_at"] = selected_created_at.isoformat()
        facts["trigger_type"] = run.trigger_type
        candidates = await app.DATABASE.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
            workflow_permanent_id=workflow_permanent_id,
            organization_id=organization_id,
            page=1,
            page_size=_NEWER_FINISHED_RUNS_LIMIT,
            status=_FINAL_RUN_STATUSES,
            created_at_start=run.created_at,
        )
        newer_finished_runs = [
            NewerFinishedRun(
                workflow_run_id=candidate.workflow_run_id,
                status=candidate.status,
                created_at=_as_utc(candidate.created_at).isoformat(),
                trigger_type=candidate.trigger_type,
            )
            for candidate in candidates
            if _as_utc(candidate.created_at) > selected_created_at
        ]
    except Exception:
        LOG.warning("Run selection facts unavailable", workflow_run_id=run.workflow_run_id, exc_info=True)
        facts["newer_finished_runs_unavailable"] = True
        return facts
    facts["newer_finished_runs"] = newer_finished_runs
    return facts


async def _get_run_results(
    params: dict[str, Any],
    ctx: EmberContext,
    *,
    read_live_page: bool = True,
    admit_sensitive_origin_artifact: bool = True,
    skip_page_evidence: bool = False,
) -> dict[str, Any]:
    workflow_run_id = params.get("workflow_run_id")
    selected_by: RunSelectedBy = "explicit"
    if not workflow_run_id:
        recorded_run_id = ctx.last_successful_run_blocks_workflow_run_id or ctx.last_run_blocks_workflow_run_id
        if recorded_run_id:
            workflow_run_id = recorded_run_id
            selected_by = "carried_from_chat"

    if not workflow_run_id:
        # Include every final state so the agent can inspect failures via the
        # fallback. Non-final states (created/queued/running/paused) remain
        # excluded — reading block records from an in-flight run is unsafe.
        runs = await app.WORKFLOW_SERVICE.get_workflow_runs_for_workflow_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
            page=1,
            page_size=1,
            status=_FINAL_RUN_STATUSES,
        )
        if not runs:
            return {"ok": False, "error": "No runs found for this workflow."}
        workflow_run_id = runs[0].workflow_run_id
        selected_by = "latest_for_workflow"

    run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=ctx.organization_id,
    )
    if not run:
        return {"ok": False, "error": f"Workflow run not found: {workflow_run_id}"}
    if getattr(run, "workflow_permanent_id", None) != ctx.workflow_permanent_id:
        return {"ok": False, "error": f"Workflow run not found for this workflow: {workflow_run_id}"}
    if WorkflowRunStatus(run.status).is_final():
        await _complete_origin_run_redaction_registry_from_runtime(ctx, workflow_run_id)

    try:
        run_workflow = await app.DATABASE.workflows.get_workflow_for_workflow_run(
            workflow_run_id,
            organization_id=ctx.organization_id,
            filter_deleted=False,
        )
    except Exception:
        run_workflow = None
    if run_workflow is None and getattr(run, "workflow_id", None):
        try:
            run_workflow = await app.DATABASE.workflows.get_workflow(
                workflow_id=run.workflow_id,
                organization_id=ctx.organization_id,
            )
        except Exception:
            run_workflow = None
    if run_workflow is None:
        LOG.warning("Prior-run workflow snapshot fetch failed", workflow_run_id=workflow_run_id)
    # Only a row proven to be what the run executed may describe it; an unproven row is treated as missing,
    # which every consumer below already handles fail-closed (including sensitivity).
    executed_workflow = (
        run_workflow
        if workflow_run_id == ctx.proposal_workflow_run_id
        or _run_version_unproven_reason(ctx, run, run_workflow) is None
        else None
    )

    origin_registry = getattr(ctx, "origin_run_redaction_registry", None)
    matching_origin_registry = (
        origin_registry if origin_registry is not None and origin_registry.workflow_run_id == workflow_run_id else None
    )
    # The scrubber holds a run's secrets only if this chat executed it and its handoff has arrived.
    # Otherwise page facts stay out: unknown provenance is not evidence that a run was nonsensitive.
    workflow_has_sensitive_parameters = _workflow_requires_terminal_artifact_redaction(executed_workflow)
    secrets_unscrubbable = (
        matching_origin_registry is None and workflow_has_sensitive_parameters
    ) or _origin_run_secrets_unregistered(matching_origin_registry, workflow_run_id)

    blocks = await _chronological_run_block_rows(workflow_run_id, ctx.organization_id)

    results = []
    for block in blocks:
        block_result = _recorded_run_block_result(block)
        results.append(block_result)

    actions_by_task = await _attach_action_traces(blocks, results, ctx.organization_id, include_completed=True)
    await _attach_ai_fallback_facts(
        blocks, results, actions_by_task, workflow_run_id=workflow_run_id, organization_id=ctx.organization_id
    )
    await _attach_page_loading_facts(blocks, results, ctx.organization_id, withhold_urls=secrets_unscrubbable)
    await _attach_failed_block_screenshots(blocks, results, ctx.organization_id)

    newest_failed = newest_failed_block(results)
    action_trace_summary = _failure_action_trace_summary(newest_failed)
    action_observations = _retained_action_observations(results)
    selection_facts = await _run_selection_facts(
        run,
        organization_id=ctx.organization_id,
        workflow_permanent_id=ctx.workflow_permanent_id,
        selected_by=selected_by,
    )
    browser_facts = await _runs_browser_facts(
        ctx,
        [workflow_run_id, *(entry["workflow_run_id"] for entry in selection_facts.get("newer_finished_runs", []))],
    )
    if "newer_finished_runs" in selection_facts:
        selection_facts["newer_finished_runs"] = [
            NewerFinishedRun(
                browser=browser_facts[entry["workflow_run_id"]].browser,
                **entry,
                browser_family=browser_facts[entry["workflow_run_id"]].browser_family,
            )
            for entry in selection_facts["newer_finished_runs"]
        ]
    newer_finished_runs = selection_facts.get("newer_finished_runs", [])
    LOG.info(
        "Ember run results selected",
        workflow_run_id=workflow_run_id,
        selected_by=selected_by,
        newer_finished_run_ids=[entry["workflow_run_id"] for entry in newer_finished_runs],
    )
    result_data: dict[str, Any] = {
        "browser": browser_facts[workflow_run_id].browser,
        "workflow_run_id": workflow_run_id,
        **selection_facts,
        "browser_session_id": run.browser_session_id,
        "browser_family": browser_facts[workflow_run_id].browser_family,
        "overall_status": run.status,
        **_run_timing_and_credits(run),
        "requested_block_labels": [result["label"] for result in results if result.get("label")],
        "executed_block_labels": [
            result["label"]
            for result in results
            if result.get("label") and result.get("status") in _EXECUTED_BLOCK_STATUSES
        ],
        "blocks": results,
        "failing_code_line": _failing_code_line(newest_failed.get("action_trace")) if newest_failed else None,
        "action_trace_summary": action_trace_summary,
        "action_observations": action_observations,
        "test_start_omission": _TEST_START_NOT_RECORDED,
    }
    run_status = WorkflowRunStatus(run.status)
    at_failure_screenshot_b64 = _resolve_run_screenshot_b64(
        live_capture=None,
        results=results,
        run_ok=not run_status.is_final() or run_status == WorkflowRunStatus.completed,
    )
    if at_failure_screenshot_b64 is not None:
        result_data["screenshot_base64"] = at_failure_screenshot_b64
    if workflow_run_id == ctx.proposal_workflow_run_id:
        if run_workflow is not None:
            result_data["execution_source"] = _execution_source_facts(run_workflow, provenance="staged")
    else:
        result_data["execution_source"] = _run_version_source(
            ctx,
            run,
            run_workflow,
            failed_block_label=_packet_string(newest_failed.get("label")) if newest_failed else None,
            failing_line=result_data["failing_code_line"],
            requested_block_labels=result_data["requested_block_labels"],
        )
    loop_inputs, loop_input_notices = _read_run_loop_inputs(executed_workflow, workflow_run_id, blocks)
    if loop_inputs is not None:
        result_data[LOOP_INPUTS_KEY] = loop_inputs.model_dump(mode="json", exclude_none=True)
    if loop_input_notices:
        result_data["loop_inputs_omission_notices"] = loop_input_notices
    _attach_block_fact_projection(
        result_data,
        blocks,
        _retained_action_observations_by_label(results),
        unreported_predecessor_labels=_unreported_predecessor_labels(results),
        withhold_end_urls=secrets_unscrubbable,
    )
    # When worker-dispatch is enabled for this copilot session the run's persistent browser
    # session is worker-owned (for a non-fresh run ctx.browser_session_id == run_session_id), so
    # the API must not attach to it over CDP. Mirror the gating in _run_blocks_and_collect_debug.
    dispatch_to_worker = await app.AGENT_FUNCTION.should_dispatch_ember_block_run_to_worker(
        organization_id=ctx.organization_id,
        workflow_permanent_id=ctx.workflow_permanent_id,
    )
    locator_observations: list[AuthoredLocatorObservationRow] | None = None
    if not skip_page_evidence and not secrets_unscrubbable:
        failed_block_code = (
            _failed_block_code(executed_workflow, newest_failed) if executed_workflow is not None else None
        )
        locator_observations = await _observe_authored_locators(
            ctx,
            run_session_id=run.browser_session_id,
            failed_block_code=failed_block_code,
            worker_owned=dispatch_to_worker,
            observation_deadline_exceeded=getattr(ctx, "ember_total_timeout_exceeded", False),
        )
    if locator_observations is not None:
        result_data["authored_locator_observations"] = locator_observations
    dispatched_end_url = _dispatched_end_url(blocks) if dispatch_to_worker and not secrets_unscrubbable else None
    if secrets_unscrubbable:
        current_url, page_title = "", ""
    elif dispatch_to_worker:
        current_url, page_title = dispatched_end_url or "", ""
    elif read_live_page:
        current_url, page_title = await _fallback_page_info(ctx)
    else:
        # Outside a call's dynamic extent this would resolve the chat's own browser and report its
        # page as the finished run's, which is the substitution the repair binding refuses to make.
        current_url, page_title = "", ""
    if current_url:
        result_data["current_url"] = current_url
        if not dispatch_to_worker:
            result_data["current_url_live_observed"] = True
        if page_title:
            result_data["page_title"] = scrub_secrets_from_text(ctx, page_title)
    if dispatch_to_worker and dispatched_end_url is None and not secrets_unscrubbable:
        result_data["current_url_evidence"] = NO_PERSISTED_END_URL
    if getattr(run, "failure_reason", None):
        result_data["failure_reason"] = redact_totp_runtime_values(_without_typed_input(run.failure_reason))
    await _halt_turn_if_superseded(
        ctx,
        run,
        workflow_run_id=workflow_run_id,
    )

    if executed_workflow is None:
        result_data["requested_output_definitions_omission"] = "the run-pinned workflow snapshot was unavailable"
    else:
        result_data["requested_output_parameter_definitions"] = _requested_output_parameter_definitions(
            workflow_run_id=workflow_run_id,
            workflow=executed_workflow,
        )
    await _attach_registered_output_parameter_values(
        workflow_run_id=workflow_run_id,
        workflow=executed_workflow,
        data=result_data,
        persisted_output_parameters=(
            [
                parameter
                for parameter in _workflow_parameters(executed_workflow)
                if isinstance(parameter, OutputParameter)
            ]
            if executed_workflow is not None
            else None
        ),
        excluded_block_labels=ctx.seeded_only_labels_by_run_id.get(workflow_run_id, frozenset()),
    )

    # Cold ordinary-turn hydration did not perform a sensitive run and cannot use mutable context
    # alone to vouch for its raw artifact custody. The direct same-turn tool route may use its exact
    # immutable registry; cold sensitive hydration receives a typed omission instead.
    artifact_requires_redaction = workflow_has_sensitive_parameters or _origin_registry_contains_sensitive_values(
        matching_origin_registry, workflow_run_id
    )
    artifact_redaction_registry = (
        matching_origin_registry if artifact_requires_redaction and admit_sensitive_origin_artifact else None
    )
    artifact_has_redaction_context = (
        artifact_redaction_registry is not None and artifact_redaction_registry.contains_all_sensitive_values
    )
    if skip_page_evidence:
        return {"ok": True, "data": result_data}
    terminal_page_evidence = (
        None
        if artifact_requires_redaction and not artifact_has_redaction_context
        else await _fetch_dispatched_terminal_page_evidence(
            run_id=workflow_run_id,
            organization_id=ctx.organization_id,
            current_url=current_url,
            workflow=executed_workflow,
            origin_redaction_registry=artifact_redaction_registry,
        )
    )
    if terminal_page_evidence is None:
        result_data["terminal_page_evidence_omission"] = (
            "persisted terminal page artifact was not admitted without origin-run credential redaction context"
            if artifact_requires_redaction
            else "no persisted terminal page artifact was available"
        )
    else:
        stamped_page_evidence = stamp_page_evidence_provenance(
            terminal_page_evidence,
            source_browser_session_id=run.browser_session_id,
            run_id=workflow_run_id,
            run_browser_session_id=run.browser_session_id,
        )
        result_data["post_run_page_evidence"] = model_visible_composition_evidence(
            stamped_page_evidence, authoring_facts=True
        )

    return {
        "ok": True,
        "data": result_data,
    }


RUN_RESULTS_PAGE_ROWS = 20
_RUN_RESULTS_PAGE_CHAR_BUDGET = 15_000
RUN_RESULTS_MAX_ROW_KEYS = 25
_RUN_RESULTS_ROW_PREVIEW_CHARS = 160
_RUN_RESULTS_DETAIL_CHAR_BUDGET = 30_000
_RUN_RESULTS_DETAIL_ROW_MAX_CHARS = 45_000
_RUN_RESULTS_DETAIL_PREVIEW_CHARS = 2_000
_RUN_RESULTS_REGISTERED_VALUES_MAX = 25
_RUN_RESULTS_DETAIL_PAYLOAD_KEYS = ("output", "extracted_data")


class RunBlockLoopFacts(TypedDict):
    created_at: datetime
    parent_workflow_run_block_id: str | None
    current_index: int | None
    current_value: str | None


def run_results_cursor(workflow_run_id: str, offset: int) -> str:
    return f"{workflow_run_id}:{offset}"


def parse_run_results_cursor(cursor: str) -> tuple[str, int] | None:
    workflow_run_id, separator, offset = cursor.rpartition(":")
    # int() raises ValueError past 4300 digits; no real offset needs more than 18.
    if not separator or not workflow_run_id or not (offset.isascii() and offset.isdigit()) or len(offset) > 18:
        return None
    return workflow_run_id, int(offset)


def run_block_loop_facts(rows: Sequence[WorkflowRunBlock]) -> dict[str, RunBlockLoopFacts]:
    return {
        row.workflow_run_block_id: RunBlockLoopFacts(
            created_at=row.created_at,
            parent_workflow_run_block_id=row.parent_workflow_run_block_id,
            current_index=row.current_index,
            current_value=redact_totp_runtime_values(row.current_value),
        )
        for row in rows
    }


def _serialized_run_value(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _sized_run_value(value: Any, max_chars: int) -> dict[str, Any]:
    text = _serialized_run_value(value)
    return {"chars": len(text), "preview": text[:max_chars]}


def _keyed_run_result_rows(
    blocks: Sequence[Any], loop_facts: Mapping[str, RunBlockLoopFacts]
) -> list[tuple[str, dict[str, Any]]]:
    """Every row under a stable key, oldest first. The repository orders by created_at alone, so ties are
    broken by id; rows with no persisted block row (registered-output rows) follow in their given order."""
    dated: list[tuple[datetime, str, dict[str, Any]]] = []
    undated: list[tuple[str, dict[str, Any]]] = []
    for row in blocks:
        if not isinstance(row, dict):
            continue
        block_id = row.get("workflow_run_block_id")
        if isinstance(block_id, str) and block_id in loop_facts:
            dated.append((loop_facts[block_id]["created_at"], block_id, row))
        elif isinstance(block_id, str) and block_id:
            undated.append((block_id, row))
        else:
            undated.append((f"registered:{row.get('label')}", row))
    dated.sort(key=lambda entry: (entry[0], entry[1]))
    return [(block_id, row) for _, block_id, row in dated] + undated


def _run_results_row_fields(row_key: str, row: Mapping[str, Any], facts: RunBlockLoopFacts | None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "row_key": row_key,
        "label": row.get("label"),
        "block_type": row.get("block_type"),
        "status": row.get("status"),
    }
    if facts is not None:
        if facts["parent_workflow_run_block_id"]:
            entry["parent_workflow_run_block_id"] = facts["parent_workflow_run_block_id"]
        if facts["current_index"] is not None:
            entry["current_index"] = facts["current_index"]
        if facts["current_value"] is not None:
            entry["current_value_preview"] = _serialized_run_value(facts["current_value"])[
                :_RUN_RESULTS_ROW_PREVIEW_CHARS
            ]
    for key in ("ai_fallback", "parent_block_label", "page_still_loading"):
        if row.get(key):
            entry[key] = row[key]
    for key in ("failure_reason", "error_codes", "final_url", "at_failure_evidence"):
        value = row.get(key)
        if isinstance(value, str) and len(value) > _RUN_RESULTS_DETAIL_PREVIEW_CHARS:
            # Unbounded text ahead of the payload would push the payload itself past the recent-output cut.
            entry[key] = value[:_RUN_RESULTS_DETAIL_PREVIEW_CHARS]
            entry[f"{key}_chars"] = len(value)
        elif value:
            entry[key] = value
    if row.get("screenshot_b64"):
        entry["screenshot_b64"] = _BASE64_IMAGE_OMITTED_MESSAGE
    if row.get("status") == BlockStatus.failed:
        entry.update(recorded_observations(row.get("output")))
    return entry


def _run_results_row_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    payload = {key: row[key] for key in _RUN_RESULTS_DETAIL_PAYLOAD_KEYS if row.get(key) is not None}
    # A block's registered output value is merged in as {"<label>_output": <its output>}, a second copy. A string
    # output is stored as {"value": s} while its registered copy is the bare string.
    output = payload.get("output")
    copies = [output, output["value"]] if isinstance(output, dict) and list(output) == ["value"] else [output]
    extracted = payload.get("extracted_data")
    if "output" in payload and isinstance(extracted, dict) and len(extracted) == 1:
        if next(iter(extracted.values())) in copies:
            del payload["extracted_data"]
    return payload


def _run_results_index_row(row_key: str, row: Mapping[str, Any], facts: RunBlockLoopFacts | None) -> dict[str, Any]:
    entry = _run_results_row_fields(row_key, row, facts)
    for key, value in _run_results_row_payload(row).items():
        sized = _sized_run_value(value, _RUN_RESULTS_ROW_PREVIEW_CHARS)
        entry[f"{key}_chars"] = sized["chars"]
        entry[f"{key}_preview"] = sized["preview"]
    return entry


def _bound_registered_values(data: dict[str, Any]) -> None:
    registered = data.get("registered_output_parameter_values")
    if not isinstance(registered, list):
        return
    bounded: list[dict[str, Any]] = []
    for item in registered[:_RUN_RESULTS_REGISTERED_VALUES_MAX]:
        if not isinstance(item, Mapping):
            continue
        sized = _sized_run_value(item.get("value"), _RUN_RESULTS_ROW_PREVIEW_CHARS)
        entry = {
            "output_parameter_key": item.get("output_parameter_key"),
            "block_label": item.get("block_label"),
            "value_chars": sized["chars"],
        }
        # A value with a label and key is merged into that row's extracted_data and read there; any other is not.
        if not (item.get("block_label") and item.get("output_parameter_key")):
            entry["value_preview"] = sized["preview"]
        bounded.append(entry)
    data["registered_output_parameter_values"] = bounded
    if len(registered) > _RUN_RESULTS_REGISTERED_VALUES_MAX:
        data["registered_output_parameter_values_omitted"] = len(registered) - _RUN_RESULTS_REGISTERED_VALUES_MAX


def project_run_results_page(
    result: Mapping[str, Any],
    loop_facts: Mapping[str, RunBlockLoopFacts],
    *,
    offset: int = 0,
    row_keys: Sequence[str] | None = None,
) -> dict[str, Any]:
    """The model-facing page of a run's results: an index row per block execution, or the recorded output
    of the rows ``row_keys`` names. Run-level facts ride on the first page only; every row left out is either
    reachable by cursor or reported by key."""
    data = result["data"]
    keyed_rows = _keyed_run_result_rows(data.get("blocks") or [], loop_facts)
    total = len(keyed_rows)
    if offset and offset >= total:
        return {"ok": False, "error": f"block_cursor offset {offset} is past the run's {total} block rows."}

    # Paging keys lead the result, ahead of run-level fields and rows, so a head cut cannot remove the cursor.
    page_data: dict[str, Any] = {
        "workflow_run_id": data["workflow_run_id"],
        "overall_status": data["overall_status"],
        "total_block_rows": total,
    }
    if not WorkflowRunStatus(data["overall_status"]).is_final():
        page_data["run_final"] = False

    if row_keys is None:
        # failure_reason is unbounded, so the page stops at a size budget as well as a row count.
        page: list[dict[str, Any]] = []
        page_chars = 0
        for row_key, block_row in keyed_rows[offset : offset + RUN_RESULTS_PAGE_ROWS]:
            entry = _run_results_index_row(row_key, block_row, loop_facts.get(row_key))
            entry_chars = len(json.dumps(entry, default=str))
            if page and page_chars + entry_chars > _RUN_RESULTS_PAGE_CHAR_BUDGET:
                break
            page.append(entry)
            page_chars += entry_chars
        page_data["returned_block_rows"] = len(page)
        if offset + len(page) < total:
            page_data["next_block_cursor"] = run_results_cursor(data["workflow_run_id"], offset + len(page))
        if offset == 0:
            run_fields = {key: value for key, value in data.items() if key != "blocks" and key not in page_data}
            for key in ("requested_block_labels", "executed_block_labels"):
                if isinstance(run_fields.get(key), list):
                    run_fields[key] = list(dict.fromkeys(run_fields[key]))
            _bound_registered_values(run_fields)
            page_data.update(run_fields)
        page_data["blocks"] = page
        return {**result, "data": page_data}

    rows_by_key = dict(keyed_rows)
    details: list[dict[str, Any]] = []
    unknown: list[str] = []
    deferred: list[dict[str, Any]] = []
    remaining = _RUN_RESULTS_DETAIL_CHAR_BUDGET
    for row_key in row_keys:
        row = rows_by_key.get(row_key)
        if row is None:
            unknown.append(row_key)
            continue
        entry = _run_results_row_fields(row_key, row, loop_facts.get(row_key))
        entry["action_observations"] = _retained_action_observations([row])
        payload = _run_results_row_payload(row)
        # Sized as the tool serializes it (ensure_ascii), so escaped text cannot slip past the budget.
        chars = len(json.dumps({**entry, **payload}, default=str))
        if chars > _RUN_RESULTS_DETAIL_ROW_MAX_CHARS:
            # ponytail: a non-loop row over the budget is only readable as a preview; add content paging if one matters.
            entry.update(
                {key: _sized_run_value(value, _RUN_RESULTS_DETAIL_PREVIEW_CHARS) for key, value in payload.items()}
            )
            entry["child_count"] = sum(
                1 for facts in loop_facts.values() if facts["parent_workflow_run_block_id"] == row_key
            )
            chars = len(json.dumps(entry, default=str))
        else:
            entry.update(payload)
        if details and chars > remaining:
            deferred.append({"row_key": row_key, "chars": chars})
            continue
        remaining -= chars
        details.append(entry)

    if unknown:
        page_data["unknown_row_keys"] = unknown
    if deferred:
        page_data["deferred_row_keys"] = deferred
    page_data["block_details"] = details
    return {**result, "data": page_data}


def _composition_anti_bot_reason(ember_ctx: object) -> str | None:
    evidence = getattr(ember_ctx, "composition_page_evidence", None)
    if not isinstance(evidence, dict):
        return None
    indicators = evidence.get("anti_bot_indicators")
    challenge_controls = evidence.get("challenge_controls")
    challenge_state = evidence.get("challenge_state")
    normalized_indicators = (
        [str(item) for item in indicators if isinstance(item, str)] if isinstance(indicators, list) else []
    )
    control_count = len(challenge_controls) if isinstance(challenge_controls, list) else 0
    challenge_detected = isinstance(challenge_state, dict) and challenge_state.get("detected") is True
    if not normalized_indicators and control_count == 0 and not challenge_detected:
        return None
    if composition_challenge_carrier(evidence) is None:
        LOG.info(
            "ember anti-bot composition evidence keyword-only-suppressed",
            indicator_count=len(normalized_indicators),
            challenge_control_count=control_count,
            challenge_detected=challenge_detected,
        )
        return None
    detail_parts = normalized_indicators[:4]
    if isinstance(challenge_state, dict):
        state_indicators = challenge_state.get("indicators")
        if isinstance(state_indicators, list):
            detail_parts.extend(str(item) for item in state_indicators if isinstance(item, str))
        challenge_kind = challenge_state.get("kind")
        if isinstance(challenge_kind, str) and challenge_kind and challenge_kind != "none":
            detail_parts.append(challenge_kind)
        gated_controls = challenge_state.get("gated_submit_controls")
        if challenge_state.get("gates_submit_controls") is True:
            gated_control_items = gated_controls if isinstance(gated_controls, list) else []
            control_labels = [
                str(item.get("text") or item.get("value") or item.get("id") or item.get("name") or item.get("selector"))
                for item in gated_control_items
                if isinstance(item, dict)
                and (
                    item.get("text") or item.get("value") or item.get("id") or item.get("name") or item.get("selector")
                )
            ]
            labels = ", ".join(list(dict.fromkeys(control_labels))[:3]) or "submit/search control"
            detail_parts.append(f"challenge-gated disabled submit/search control: {labels}")
    if control_count:
        detail_parts.append(f"{control_count} challenge control(s)")
    details = ", ".join(list(dict.fromkeys(detail_parts))[:6])
    return f"Observed anti-bot challenge evidence before the run: {details}"


@dataclass(frozen=True)
class TerminalChallengeEvidence:
    source: str
    reason: str
    challenge_evidence_source: str
    workflow_run_id: str | None = None
    block_labels: tuple[str, ...] = ()
    challenge_kind: ChallengeKind | None = None


def _trusted_terminal_challenge_category_names(failure_categories: list[dict] | None) -> tuple[str, ...]:
    if not isinstance(failure_categories, list):
        return ()
    names: list[str] = []
    for category in failure_categories:
        if not isinstance(category, dict):
            continue
        name = trusted_terminal_challenge_category_name(category)
        if isinstance(name, str) and name:
            names.append(name)
    return tuple(dict.fromkeys(names))


def _ensure_terminal_challenge_category(data: dict[str, Any], *, challenge_evidence_source: str) -> None:
    categories = data.get("failure_categories")
    if not isinstance(categories, list):
        categories = []
    if not any(
        isinstance(category, dict) and trusted_terminal_challenge_category_name(category) for category in categories
    ):
        categories = [
            *categories,
            {
                "category": "ANTI_BOT_DETECTION",
                "confidence_float": 0.9,
                "reasoning": "Structured challenge evidence reported a terminal blocker.",
                "evidence_source": challenge_evidence_source,
            },
        ]
    data["failure_categories"] = categories


def _block_labels_from_result_data(data: Mapping[str, object]) -> tuple[str, ...]:
    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        return ()
    labels: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        label = block.get("label")
        if isinstance(label, str) and label.strip():
            labels.append(label.strip())
    return tuple(dict.fromkeys(labels))


def _apply_terminal_challenge_latches(
    ember_ctx: EmberContext, result: dict[str, Any], terminal_challenge: TerminalChallengeEvidence
) -> None:
    result["ok"] = False
    result.setdefault("error", terminal_challenge.reason)
    data = result.get("data")
    if isinstance(data, dict):
        data.setdefault("failure_reason", terminal_challenge.reason)
        _ensure_terminal_challenge_category(
            data, challenge_evidence_source=terminal_challenge.challenge_evidence_source
        )
        ember_ctx.last_failure_category_top = "ANTI_BOT_DETECTION"
    LOG.info(
        "ember anti-bot evidence stamp",
        anti_bot_evidence_source=terminal_challenge.challenge_evidence_source,
        stamp_seam="terminal_challenge",
    )
    ember_ctx.last_test_ok = False
    ember_ctx.last_test_suspicious_success = False
    ember_ctx.last_test_failure_reason = terminal_challenge.reason
    ember_ctx.last_test_anti_bot = terminal_challenge.reason
    ember_ctx.last_full_workflow_test_ok = False
    ember_ctx.last_failed_workflow_yaml = ember_ctx.workflow_yaml
    # A challenge used to fire before the success branch could run, so these were unreachable for a
    # challenged run; the grade now precedes the settle and can set them.
    ember_ctx.verified_terminal_proposal_ready = False


def settle_terminal_challenge_after_enrichment(ember_ctx: EmberContext, result: dict[str, Any]) -> bool:
    """Re-decide the terminal challenge once post-run page evidence exists, since the grade committed
    at handback could not see it. It may only turn a reported pass into a failure, never the reverse."""
    if result.get("ok") is not True:
        return False
    structured_blocker = _run_blocks_structured_blocker_message(result, ember_ctx)
    anti_bot_match, _, failure_categories, _ = _analyze_run_blocks(result, ember_ctx)
    anti_bot_source = first_carrier_backed_anti_bot_source(failure_categories) if anti_bot_match else None
    anti_bot_evidence_source = anti_bot_source.value if anti_bot_source else None
    if not anti_bot_match:
        anti_bot_match = _composition_anti_bot_reason(ember_ctx)
        if anti_bot_match:
            composition_source = composition_challenge_carrier(ember_ctx.composition_page_evidence)
            anti_bot_evidence_source = composition_source.value if composition_source else None
    if anti_bot_match and not anti_bot_evidence_source:
        # Keyword-only, same as the pre-enrichment path: drop the match but keep going, because a
        # structured blocker plus a challenge artifact still decides this without it.
        LOG.info("ember anti-bot latch keyword-only-suppressed")
        anti_bot_match = None
    terminal_challenge = _terminal_challenge_evidence(
        result,
        failure_categories=failure_categories,
        structured_blocker=structured_blocker,
        anti_bot_match=anti_bot_match,
        anti_bot_evidence_source=anti_bot_evidence_source,
        artifact_flag_key=_artifact_challenge_flag_from_result(result, ember_ctx),
        challenge_kind=_terminal_challenge_kind(ember_ctx, result),
    )
    if terminal_challenge is None:
        return False
    _apply_terminal_challenge_latches(ember_ctx, result, terminal_challenge)
    # The committed outcome still reads as the pass this run looked like; the emitted envelope would
    # otherwise contradict the failure the caller now returns.
    data = result.get("data")
    run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
    recorded = _stash_recorded_run_outcome(
        ember_ctx,
        RecordedRunOutcome(
            verdict="not_demonstrated",
            reason_code="blocker_reported",
            display_reason=run_outcome_display_reason(terminal_challenge.reason),
            workflow_run_id=run_id if isinstance(run_id, str) else None,
            run_completed=False,
        ),
    )
    if isinstance(result, _ExecutionResult):
        result.execution.outcome = recorded
    return True


def _terminal_challenge_evidence(
    result: dict[str, Any],
    *,
    failure_categories: list[dict] | None,
    structured_blocker: str | None,
    anti_bot_match: str | None = None,
    anti_bot_evidence_source: str | None = None,
    artifact_flag_key: str | None = None,
    challenge_kind: ChallengeKind | None = None,
) -> TerminalChallengeEvidence | None:
    data = result.get("data")
    result_data = data if isinstance(data, dict) else {}
    workflow_run_id = result_data.get("workflow_run_id")
    run_id = workflow_run_id if isinstance(workflow_run_id, str) and workflow_run_id.strip() else None
    block_labels = _block_labels_from_result_data(result_data)
    challenge_categories = _trusted_terminal_challenge_category_names(failure_categories)
    corroborated_match = anti_bot_match if isinstance(anti_bot_evidence_source, str) else None
    if isinstance(structured_blocker, str) and (
        isinstance(artifact_flag_key, str) or isinstance(corroborated_match, str)
    ):
        # Prefer the typed blocker payload over category fallback when both are
        # present because it carries the concrete page/run blocker text.
        reason = f"Run output reported a blocker: {structured_blocker}"
        if (
            isinstance(corroborated_match, str)
            and corroborated_match.strip()
            and not _looks_like_anti_bot_blocker(structured_blocker)
        ):
            reason = f"{corroborated_match}; {reason}"
        return TerminalChallengeEvidence(
            source="structured_blocker",
            reason=reason,
            challenge_evidence_source=(
                ChallengeEvidenceSource.ARTIFACT.value if artifact_flag_key else str(anti_bot_evidence_source)
            ),
            workflow_run_id=run_id,
            block_labels=block_labels,
            challenge_kind=challenge_kind,
        )
    if challenge_categories:
        reason = next(iter_failure_reasons(result), None) or f"Run reported {challenge_categories[0]}"
        category_source = first_carrier_backed_anti_bot_source(failure_categories)
        return TerminalChallengeEvidence(
            source="failure_category",
            reason=reason,
            challenge_evidence_source=(
                category_source.value if category_source else ChallengeEvidenceSource.CHALLENGE_STATE.value
            ),
            workflow_run_id=run_id,
            block_labels=block_labels,
            challenge_kind=challenge_kind,
        )
    return None


def _terminal_challenge_completion_verification(
    completion_verification: CompletionVerificationResult | None, reason: str
) -> CompletionVerificationResult | None:
    if completion_verification is None or completion_verification.status != "evaluated":
        return completion_verification
    criterion_ids = list(completion_verification.criterion_ids)
    if not criterion_ids:
        return completion_verification
    return replace(
        completion_verification,
        verdicts=[
            CriterionVerdict(
                criterion_id=criterion_id,
                state="unsatisfied",
                reason_code=TERMINAL_CHALLENGE_RUN_OUTCOME_REASON_CODE,
                missing_evidence=reason,
            )
            for criterion_id in criterion_ids
        ],
    )


def _detect_non_retriable_nav_error(result: dict[str, Any]) -> str | None:
    """Return the failure_reason the driver blamed on the target (DNS / cert / SSL / invalid URL).

    Ownership comes from the codes the driver reported for that reason, the same channel proxy
    ownership uses, never from the reason text: failure_reason is model-authored on some paths, so a
    quoted code is a sentence about a verdict rather than the verdict. A resolver-corroborated dead
    host is no exception: UnresolvableNavigationHost carries NO_ADDRESS_RECORD_NAV_ERROR_CODE as its
    own driver code, so it reaches target_owns_nav_codes through the same channel as any other.
    """
    return next(
        (reason for reason, codes in iter_failure_reason_codes(result) if target_owns_nav_codes(codes)),
        None,
    )


def _proxy_attributed_failure_reason(ember_ctx: EmberContext, reason: str | None, result: dict[str, Any]) -> str | None:
    """Name Skyvern's proxy hop in the recorded reason, so the run observation and every later reply
    that renders it inherit the attribution. A run the target also failed keeps its own reason: the
    stop decision owns that one.

    Ownership comes from the codes the driver reported on the result, never from ``reason`` itself:
    a task's failure_reason can be model-authored verbatim."""
    if (
        not reason
        or ember_ctx.last_test_non_retriable_nav_error is not None
        or not proxy_owns_nav_codes(block_nav_error_codes(result, reason))
    ):
        return reason
    return proxy_hop_failure_reason(
        ember_ctx,
        reason,
        ember_ctx.last_run_proxy_location,
        session_made_hop=ember_ctx.last_run_proxy_from_session,
    )


def _infrastructure_runner_error_codes(result: dict[str, Any]) -> list[str]:
    data = result.get("data")
    blocks = data.get("blocks") if isinstance(data, dict) else None
    if not isinstance(blocks, list):
        return []
    found: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        codes = block.get("error_codes")
        if not isinstance(codes, list):
            continue
        for code in codes:
            if isinstance(code, str) and code in INFRASTRUCTURE_RUNNER_ERROR_CODES and code not in found:
                found.append(code)
    return found


def _update_verification_evidence_from_run_result(ember_ctx: AgentContext, result: Mapping[str, object]) -> None:
    if isinstance(result, _ExecutionResult) and not result.execution.source_is_current(ember_ctx):
        return
    evidence = _workflow_verification_evidence(ember_ctx)
    data_value = result.get("data")
    data: Mapping[str, object] = data_value if isinstance(data_value, dict) else {}
    run_ok = bool(result.get("ok", False))
    full_workflow_verified = run_ok and ember_ctx.last_full_workflow_test_ok is True
    evidence.full_workflow_verified = full_workflow_verified
    evidence.test_attempted_but_incomplete = not full_workflow_verified

    run_id = data.get("workflow_run_id")
    if isinstance(run_id, str) and run_id.strip():
        evidence.workflow_run_id = run_id.strip()
    current_url = _valid_runtime_anchor_url(data.get("current_url"))
    if current_url is not None:
        evidence.current_url = current_url
        # Only a live read of the page verifies its state. A writer that omits the marker — a
        # dispatched run reading worker-persisted rows, or a new caller — must not claim otherwise,
        # so the absent case is the unverified one. The flag is only ever set True and survives an
        # earlier live read, so it has to move with the URL it describes: leaving it set beside a
        # worker-persisted URL would report a verification of a page this one is not.
        evidence.live_page_state_verified = data.get("current_url_live_observed") is True
        if data.get("observed_after_workflow_run") is True:
            evidence.current_url_observed_after_workflow_run = True
            evidence.current_url_may_encode_runtime_state = bool(urlparse(current_url).query)
    page_title = data.get("page_title")
    if isinstance(page_title, str) and page_title.strip():
        evidence.page_title = " ".join(page_title.split())[:160]

    if run_ok:
        evidence.merge_verified_blocks(_completed_run_block_labels(data))
        unverified = list(ember_ctx.last_unverified_block_labels or [])
        evidence.unverified_block_labels = list(dict.fromkeys(str(label) for label in unverified if str(label)))
        evidence.failed_block_labels = []
        # A completed-but-suspicious run (outcome unverified, null data, blocker)
        # keeps its failure reason so the evidence stays consistent with
        # test_attempted_but_incomplete instead of reading as a clean success.
        suspicious_reason = ember_ctx.last_test_failure_reason if ember_ctx.last_test_suspicious_success else None
        evidence.failure_reason = (
            " ".join(suspicious_reason.split())[:240]
            if isinstance(suspicious_reason, str) and suspicious_reason.strip()
            else None
        )
        if evidence.unverified_block_labels:
            evidence.verified_from_current_browser_state = True
        return

    failed_labels = _failed_run_block_labels(data)
    evidence.failed_block_labels = failed_labels
    failure_reason = ember_ctx.last_test_failure_reason or result.get("error")
    if isinstance(failure_reason, str) and failure_reason.strip():
        evidence.failure_reason = " ".join(failure_reason.split())[:240]


def _read_mapping_path(payload: dict[str, Any], path: str) -> Any:
    current: Any = payload
    for part in path.split("."):
        if not part or not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _record_run_blocks_result(
    ember_ctx: Any,
    result: dict[str, Any],
    completion_verification: CompletionVerificationResult | None = None,
    connect_failure_reason: str | None = None,
    record_outcome: bool = True,
) -> RecordedRunOutcome | None:
    """Record the run result on ctx without letting a second judge rewrite it."""
    _record_executed_block_labels(ember_ctx, result)
    run_ok = bool(result.get("ok", False))
    data = result.get("data")
    run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
    if isinstance(run_id, str) and run_id:
        ember_ctx.block_run_calls_this_turn = _runs_this_turn(ember_ctx) + 1
        ember_ctx.record_dispatched_run(run_id)
    # ADR-0025: interactive authoring has no post-run adjudicator. Keep the
    # argument temporarily for callers/tests while making it deliberately inert;
    # the unattended page-observation self-heal verifier remains a separate lane.
    ember_ctx.completion_verification_result = None
    ember_ctx.last_run_blocks_workflow_run_id = run_id if isinstance(run_id, str) else None
    ember_ctx.last_test_run_started = bool(run_id) or (isinstance(data, dict) and bool(data.get("blocks")))
    # A refusal before dispatch ran nothing, so `last_run` keeps naming the page the last actual run left.
    if run_id or not _is_undispatched_run(result):
        ember_ctx.last_run_browser_workflow_run_id = ember_ctx.last_run_blocks_workflow_run_id
        run_browser_session_id = data.get("browser_session_id") if isinstance(data, dict) else None
        if run_browser_session_id in ember_ctx.superseded_minted_browser_sessions:
            ember_ctx.last_run_blocks_browser_session_id = None
            ember_ctx.last_run_binding_unavailable_reason = _SUPERSEDED_LAST_RUN_REASON
        else:
            ember_ctx.last_run_blocks_browser_session_id = (
                run_browser_session_id if isinstance(run_browser_session_id, str) and run_browser_session_id else None
            )
            # The refusal sentence described the run these pointers used to name.
            ember_ctx.last_run_binding_unavailable_reason = None
    ember_ctx.last_successful_run_blocks_workflow_run_id = run_id if run_ok and isinstance(run_id, str) else None
    # Watchdog cancels normally count as ok=False; only a coincident total
    # timeout softens to ``None`` to keep the unvalidated WIP rescue open.
    cancelled_by_watchdog = result.get(_INTERNAL_RUN_CANCELLED_BY_WATCHDOG_KEY) is True
    timeout_latched = bool(ember_ctx.ember_total_timeout_exceeded)
    # A pause softens the same way: left at False the generic failed-test nudge rewrites the reply
    # into "the test failed" about a run that is alive and waiting, and ``None`` still bars a
    # verified proposal because that gate requires ``is True``.
    run_paused = isinstance(data, dict) and (data.get("control_signal") or {}).get("kind") == "watchdog_paused"
    # A run canceled from outside this chat tested nothing, so it softens like a pause.
    outside_cancel = outside_cancel_from_result(result)
    ember_ctx.last_test_ok = (
        None if run_paused or outside_cancel is not None or (cancelled_by_watchdog and timeout_latched) else run_ok
    )
    ember_ctx.last_full_workflow_test_ok = False
    # Re-affirmed per run below only when this run satisfies completion; never let a
    # prior run's terminal-ready latch leak into a run that did not verify.
    ember_ctx.verified_terminal_proposal_ready = False
    ember_ctx.last_unverified_block_labels = _unverified_current_workflow_labels(ember_ctx)
    ember_ctx.last_test_failure_reason = None
    ember_ctx.last_artifact_health_blocker_reason = None
    ember_ctx.last_artifact_health_blocker_labels = []
    ember_ctx.last_artifact_health_failure_classes = []
    ember_ctx.last_test_suspicious_success = False
    ember_ctx.last_run_outcome = None
    ember_ctx.last_test_anti_bot = None
    ember_ctx.last_failure_category_top = None
    ember_ctx.last_test_non_retriable_nav_error = None
    # Cleared per run beside its sibling: the flag is only assigned past the success-path return, so
    # without this one proxy failure would hold authoring repair off for the rest of the session.
    ember_ctx.last_test_proxy_owned_failure = False
    ember_ctx.last_infrastructure_tool_error = None
    ember_ctx.post_run_page_observation_tool = None
    ember_ctx.post_run_page_observation_url = None
    ember_ctx.post_run_page_observation_workflow_run_id = None
    ember_ctx.post_run_page_observation_after_failed_test = False
    ember_ctx.post_run_current_page_inspection_workflow_run_id = None
    record_pending_runtime_authoring_repair_context(
        ember_ctx,
        result,
        workflow_yaml=result.execution.workflow_yaml if isinstance(result, _ExecutionResult) else None,
    )

    structured_blocker = _run_blocks_structured_blocker_message(result, ember_ctx)
    anti_bot_match, empty_data_blocks, failure_categories, goal_path_omissions = _analyze_run_blocks(result, ember_ctx)
    infrastructure_runner_codes = _infrastructure_runner_error_codes(result)
    if infrastructure_runner_codes:
        ember_ctx.last_infrastructure_tool_error = ", ".join(infrastructure_runner_codes)
        # Prepended, not appended: `last_failure_category_top` reads entry zero, and the
        # infrastructure fault outranks whatever the block's prose was classified as.
        failure_categories = [
            {
                "category": "UNRECOVERABLE_TOOL_ERROR",
                "confidence_float": 1.0,
                "reasoning": (
                    "The code sandbox was unreachable "
                    f"({ember_ctx.last_infrastructure_tool_error}); no edit to the block can reach it."
                ),
            },
            *(failure_categories or []),
        ]
    artifact_flag_key = _artifact_challenge_flag_from_result(result, ember_ctx)
    anti_bot_source = first_carrier_backed_anti_bot_source(failure_categories) if anti_bot_match else None
    anti_bot_evidence_source = anti_bot_source.value if anti_bot_source else None
    record_gate_decision(
        ember_ctx,
        {
            "run_output_blocker_detected": bool(structured_blocker),
            "run_output_empty_data_blocks": bool(empty_data_blocks),
        },
    )
    if not anti_bot_match:
        anti_bot_match = _composition_anti_bot_reason(ember_ctx)
        if anti_bot_match:
            composition_source = composition_challenge_carrier(ember_ctx.composition_page_evidence)
            anti_bot_evidence_source = composition_source.value if composition_source else None
    if anti_bot_match and anti_bot_evidence_source:
        ember_ctx.last_test_anti_bot = anti_bot_match
        LOG.info(
            "ember anti-bot evidence stamp",
            anti_bot_evidence_source=anti_bot_evidence_source,
            stamp_seam="last_test_anti_bot",
        )
    elif anti_bot_match:
        LOG.info("ember anti-bot latch keyword-only-suppressed")
        anti_bot_match = None
    if failure_categories:
        carrier_categories = carrier_backed_anti_bot_categories(failure_categories)
        top = carrier_categories[0] if carrier_categories else None
        if isinstance(top, dict):
            top_category = top.get("category")
            if isinstance(top_category, str):
                ember_ctx.last_failure_category_top = top_category

    # Expose full failure classification in tool output for agent reasoning
    if failure_categories:
        data = result.get("data")
        if isinstance(data, dict):
            data["failure_categories"] = failure_categories

    terminal_challenge = _terminal_challenge_evidence(
        result,
        failure_categories=failure_categories,
        structured_blocker=structured_blocker,
        anti_bot_match=anti_bot_match,
        anti_bot_evidence_source=anti_bot_evidence_source,
        artifact_flag_key=artifact_flag_key,
        challenge_kind=_terminal_challenge_kind(ember_ctx, result),
    )

    artifact_reason, artifact_labels, artifact_classes = _artifact_health_blocker_from_result(result)
    if artifact_reason is not None:
        ember_ctx.last_artifact_health_blocker_reason = artifact_reason
        ember_ctx.last_artifact_health_blocker_labels = artifact_labels
        ember_ctx.last_artifact_health_failure_classes = artifact_classes
        data = result.get("data")
        if isinstance(data, dict):
            data["artifact_health_blocker"] = {
                "reason": artifact_reason,
                "failed_block_labels": artifact_labels,
                "failure_classes": artifact_classes,
            }

    if terminal_challenge is not None:
        _apply_terminal_challenge_latches(ember_ctx, result, terminal_challenge)
        run_ok = False

    if run_ok:
        recorded_outcome = _recorded_run_outcome(
            workflow_run_id=run_id if isinstance(run_id, str) else None,
            run_completed=run_ok,
        )
        unverified = _unverified_current_workflow_labels(ember_ctx)
        composition_unverified = _composition_unverified_current_workflow_labels(ember_ctx)
        result_blocks = data.get("blocks") if isinstance(data, dict) else None
        completed_block_labels = _completed_run_block_labels(data if isinstance(data, dict) else {})
        executed_block_labels = data.get("executed_block_labels") if isinstance(data, dict) else None
        recorded_planned_labels = data.get("planned_block_labels") if isinstance(data, dict) else None
        current_workflow_labels = _current_workflow_block_labels(ember_ctx)
        current_label_set = set(current_workflow_labels)
        planned_labels = (
            [label for label in recorded_planned_labels if isinstance(label, str)]
            if isinstance(recorded_planned_labels, list)
            else list(ember_ctx.last_executed_block_labels)
        )
        planned_labels_are_recorded = isinstance(recorded_planned_labels, list) or bool(
            ember_ctx.last_executed_block_labels
        )
        if not planned_labels and not planned_labels_are_recorded and isinstance(executed_block_labels, list):
            planned_labels = [
                label for label in executed_block_labels if isinstance(label, str) and label in current_label_set
            ]
        if not planned_labels and not planned_labels_are_recorded and not isinstance(executed_block_labels, list):
            planned_labels = [label for label in completed_block_labels if label in current_label_set]
        planned_labels = [label for label in planned_labels if label not in ember_ctx.untaken_branch_labels]
        executed_label_set = (
            {label for label in executed_block_labels if isinstance(label, str)}
            if isinstance(executed_block_labels, list)
            else set()
        )
        all_run_blocks_completed = (
            isinstance(result_blocks, list)
            and bool(result_blocks)
            and all(isinstance(block, dict) and block.get("status") == "completed" for block in result_blocks)
            and executed_label_set.issubset(completed_block_labels)
        )
        ember_ctx.last_unverified_block_labels = unverified
        ember_ctx.last_failed_workflow_yaml = None
        ember_ctx.last_test_failure_reason = None
        ember_ctx.last_test_suspicious_success = False
        latch_blocker = _latch_suppression_blocker_message(result, ember_ctx)
        # Absent rather than False on any turn that never reached the latch, so a span consumer can
        # tell "the latch saw no blocker" apart from "the latch never ran".
        record_gate_decision(ember_ctx, {"run_output_latch_blocker_detected": bool(latch_blocker)})
        terminal_ready = (
            not isinstance(result, _ExecutionResult) or result.execution.source_is_current(ember_ctx)
        ) and terminal_ready_for_latch(
            current_workflow_labels=current_workflow_labels,
            planned_block_labels=planned_labels,
            completed_block_labels=completed_block_labels,
            all_run_blocks_completed=all_run_blocks_completed,
            unverified=unverified,
            composition_unverified=composition_unverified,
            artifact_reason=artifact_reason,
            structured_blocker=latch_blocker,
            empty_data_blocks=empty_data_blocks,
        )
        ember_ctx.verified_terminal_proposal_ready = terminal_ready
        if frontier_dump_root() is not None:
            write_packet(
                "latch",
                {
                    "trust": trust_snapshot(ember_ctx),
                    "current_workflow_labels": current_workflow_labels,
                    "finally_block_label": _current_finally_block_label(ember_ctx),
                    "unverified": unverified,
                    "composition_unverified": composition_unverified,
                    "planned_block_labels": planned_labels,
                    "completed_block_labels": completed_block_labels,
                    "all_run_blocks_completed": all_run_blocks_completed,
                    "artifact_reason": artifact_reason,
                    "latch_blocker": latch_blocker,
                    "empty_data_blocks": empty_data_blocks,
                    "terminal_ready": terminal_ready,
                },
            )
        ember_ctx.last_full_workflow_test_ok = terminal_ready
        if ember_ctx.last_full_workflow_test_ok:
            ember_ctx.last_unverified_block_labels = []
            ember_ctx.last_good_workflow = ember_ctx.last_workflow
            ember_ctx.last_good_workflow_yaml = ember_ctx.last_workflow_yaml
            ember_ctx.last_good_private_workflow_settings = copy.deepcopy(
                ember_ctx.authored_private_workflow_settings
                if ember_ctx.authored_private_workflow_settings is not None
                else ember_ctx.private_workflow_settings
            )
        _update_verification_evidence_from_run_result(ember_ctx, result)
        _record_build_test_outcome(ember_ctx, result, recorded_outcome, goal_path_omissions)
        return _stash_recorded_run_outcome(ember_ctx, recorded_outcome)

    if outside_cancel is None:
        ember_ctx.last_failed_workflow_yaml = getattr(ember_ctx, "workflow_yaml", None)
    ember_ctx.last_test_non_retriable_nav_error = _detect_non_retriable_nav_error(result)

    data = result.get("data")
    if isinstance(data, dict):
        blocks = data.get("blocks")
        if isinstance(blocks, list):
            recovered_ids = recovered_agent_step_child_ids([block for block in blocks if isinstance(block, dict)])
            # Chronological rows: the reason shown is the newest block's, not the run's first stumble.
            for block in reversed(blocks):
                if (
                    isinstance(block, dict)
                    and block.get("failure_reason")
                    and block.get("workflow_run_block_id") not in recovered_ids
                ):
                    ember_ctx.last_test_failure_reason = str(block["failure_reason"])
                    break
    if ember_ctx.last_test_failure_reason is None:
        ember_ctx.last_test_failure_reason = next(iter_failure_reasons(result), None)
    if result.get("error") and ember_ctx.last_test_failure_reason is None:
        ember_ctx.last_test_failure_reason = str(result["error"])
    if connect_failure_reason:
        # User-facing surfaces read this; the result dict keeps the run's own reason for the
        # repair signature, the failure summary and loop detection.
        ember_ctx.last_test_failure_reason = connect_failure_reason
    if outside_cancel is not None:
        ember_ctx.last_test_failure_reason = outside_cancel_sentence(outside_cancel, include_block_reasons=False)
    else:
        # Scoped to the reason a reader will see, exactly as the attribution below is: a run whose first
        # block timed out and whose second hit the proxy shows the timeout, so calling that run
        # proxy-owned would put egress copy on it and hold authoring repair off the block that failed.
        ember_ctx.last_test_proxy_owned_failure = proxy_owns_nav_codes(
            block_nav_error_codes(result, ember_ctx.last_test_failure_reason)
        )
        ember_ctx.last_test_failure_reason = _proxy_attributed_failure_reason(
            ember_ctx, ember_ctx.last_test_failure_reason, result
        )
    _update_verification_evidence_from_run_result(ember_ctx, result)
    if not record_outcome:
        return None
    displayed_failure_reason = ember_ctx.last_test_failure_reason or str(result.get("error") or "The run failed.")
    recorded_outcome = RecordedRunOutcome(
        verdict="not_demonstrated",
        reason_code="blocker_reported",
        display_reason=run_outcome_display_reason(displayed_failure_reason),
        workflow_run_id=run_id if isinstance(run_id, str) else None,
        run_completed=False,
    )
    _record_build_test_outcome(ember_ctx, result, recorded_outcome, goal_path_omissions)
    return _stash_recorded_run_outcome(ember_ctx, recorded_outcome)


_EXECUTED_BLOCK_STATUSES = frozenset(status.value for status in BlockStatus if status != BlockStatus.skipped)
_RUN_FAILURE_BLOCK_STATUSES = frozenset(
    {BlockStatus.failed, BlockStatus.terminated, BlockStatus.canceled, BlockStatus.timed_out}
)


_OWN_FAILURE_BLOCK_STATUSES = _RUN_FAILURE_BLOCK_STATUSES - {BlockStatus.canceled}


def _outside_cancel_fact(
    final_status: str,
    run: WorkflowRun | None,
    results: Sequence[Mapping[str, object]],
) -> OutsideCancel | None:
    """A watchdog cancel never reaches the success path, and supersede and bind conflict write run.failure_reason,
    so a canceled run here with no failure reason and no block that failed on its own was canceled elsewhere."""
    if final_status != WorkflowRunStatus.canceled.value or run is None:
        return None
    if run.failure_reason:
        return None
    recovered_ids = recovered_agent_step_child_ids(results)
    rows = [row for row in results if row.get("workflow_run_block_id") not in recovered_ids]
    if any(row.get("status") in _OWN_FAILURE_BLOCK_STATUSES for row in rows):
        return None
    return OutsideCancel(
        canceled_at=run.finished_at,
        blocks_unfinished_when_read=[
            label
            for row in rows
            if row.get("status") == BlockStatus.running
            if isinstance(label := row.get("label"), str)
        ],
        block_reasons=[
            reason
            for row in rows
            if row.get("status") == BlockStatus.canceled
            if isinstance(reason := row.get("failure_reason"), str) and reason
        ],
    )


def _outcome_stamp_block_ids(rows: Sequence[WorkflowRunBlock]) -> list[str]:
    """Run-block ids the run verdict belongs to. Once a row failed, rows that completed or were skipped
    keep their own status rather than the failure's verdict and reason."""
    run_failed = any(row.status in _RUN_FAILURE_BLOCK_STATUSES for row in rows)
    return list(
        dict.fromkeys(
            row.workflow_run_block_id
            for row in rows
            if row.workflow_run_block_id
            and not (run_failed and row.status in (BlockStatus.completed, BlockStatus.skipped))
        )
    )


def _skipped_prefix_blocks(
    workflow_labels: Sequence[str],
    *,
    requested_labels: Sequence[str],
    labels_that_may_execute: Sequence[str],
    frontier_start_label: str | None,
    seeded_labels: Collection[str],
    output_sources: Mapping[str, SelectedOutputSource],
) -> list[SkippedPrefixBlock]:
    """Requested blocks before the frontier that this run will not execute, in workflow order."""
    if frontier_start_label not in workflow_labels:
        return []
    requested = set(requested_labels)
    may_execute = set(labels_that_may_execute)
    skipped: list[SkippedPrefixBlock] = []
    for label in workflow_labels[: workflow_labels.index(frontier_start_label)]:
        if label not in requested or label in may_execute:
            continue
        if label not in seeded_labels:
            skipped.append({"label": label, "kind": "not_run"})
            continue
        entry: SkippedPrefixBlock = {"label": label, "kind": "reused"}
        source = output_sources.get(label)
        if source is not None:
            entry["sourceWorkflowRunId"] = source.workflow_run_id
        skipped.append(entry)
    return skipped


def _preserved_machine_codes(ember_ctx: EmberContext, result: dict[str, Any]) -> list[tuple[int, int, str]]:
    """The machine codes to put back after scrubbing: a code that is itself a registered value stays scrubbed."""
    return [
        position for position in machine_code_positions(result) if not is_registered_scrub_value(ember_ctx, position[2])
    ]


def _commit_run_blocks_record(ember_ctx: EmberContext, result: dict[str, Any]) -> RecordedRunOutcome | None:
    """Commit the run's structured outcome once, marking the result so the shared seam does not redo it.

    The browser-loss stamp runs here rather than at the shared seam: the commit happens upstream of
    that seam, so a stamp applied there would never reach the committed record."""
    driver_codes = _preserved_machine_codes(ember_ctx, result)
    sanitized = redact_totp_runtime_values(scrub_secrets_from_structure(ember_ctx, result))
    if sanitized is not result:
        result.clear()
        result.update(sanitized)
    restore_machine_codes(result, driver_codes)
    connect_failure_reason = _stamp_run_side_connect_failure(ember_ctx, result)
    code_block_not_acquired_reason = None if connect_failure_reason else _stamp_code_block_not_acquired(result)
    recorded = _record_run_blocks_result(
        ember_ctx,
        result,
        completion_verification=None,
        connect_failure_reason=connect_failure_reason or code_block_not_acquired_reason,
    )
    result[_INTERNAL_RUN_OUTCOME_RECORDED_KEY] = True
    if isinstance(result, _ExecutionResult):
        result.execution.outcome = recorded
    return recorded


def _record_executed_block_labels(ember_ctx: EmberContext, result: dict[str, Any]) -> None:
    if isinstance(result, _ExecutionResult) and not result.execution.source_is_current(ember_ctx):
        return
    data = result.get("data")
    blocks = data.get("blocks") if isinstance(data, dict) else None
    if not isinstance(blocks, list):
        return
    fingerprints = workflow_block_fingerprints(ember_ctx.workflow_yaml or "", ember_ctx.persisted_workflow_yaml)
    for block in blocks:
        if not isinstance(block, dict) or block.get("status") not in _EXECUTED_BLOCK_STATUSES:
            continue
        label = block.get("label")
        if isinstance(label, str) and label:
            ember_ctx.executed_block_labels.add(label)
            block_fingerprints = fingerprints.get(label)
            if block_fingerprints is None:
                continue
            # The label's last row in this result decides: completed adds coverage, anything else drops it.
            if block.get("status") == BlockStatus.completed.value:
                ember_ctx.executed_block_fingerprints.setdefault(label, set()).update(block_fingerprints)
            else:
                ember_ctx.executed_block_fingerprints.get(label, set()).difference_update(block_fingerprints)


def _same_run_runtime_failure_class(ember_ctx: EmberContext, workflow_run_id: str | None) -> str | None:
    """The classifier's verdict on this run's failure, whether it is still pending or already
    finalized with page evidence, so an in-turn regrade keys the same identity as the first record;
    a later read whose turn contexts are already cleared has no verdict left to key on."""
    if not workflow_run_id:
        return None
    for repair_context in (
        ember_ctx.pending_code_authoring_runtime_repair_context,
        ember_ctx.last_code_authoring_repair_context,
    ):
        if repair_context is None:
            continue
        if is_runtime_authoring_repair_context(repair_context) and repair_context.workflow_run_id == workflow_run_id:
            return repair_context.runtime_failure_class
    return None


def blank_login_credential_input_keys(
    workflow_yaml: str | None,
    unbound_keys: Sequence[str],
    dispatched_input_values: Mapping[str, Any],
) -> list[str]:
    def is_blank(key: str, default_value: Any) -> bool:
        value = dispatched_input_values.get(key)
        return key in unbound_keys or not (default_value if value is None else value)

    return blank_required_login_inputs(workflow_yaml, is_blank)


def _build_recorded_build_test_outcome(
    ember_ctx: EmberContext,
    result: dict[str, Any],
    recorded_run_outcome: RecordedRunOutcome | None,
    declared_goal_path_omissions: Sequence[Mapping[str, str]] | None = None,
) -> RecordedBuildTestOutcome | None:
    raw_result_data = result.get("data")
    result_data = raw_result_data if isinstance(raw_result_data, dict) else {}
    requested_output_parameter_payloads: list[BuildTestPacketRequestedOutput] | None = (
        _packet_requested_outputs(
            result_data,
            _packet_string(result_data.get("workflow_run_id")),
            [],
        )
        or None
    )
    registered_output_parameter_payloads = (
        result_data.get("registered_output_parameter_values")
        if isinstance(result_data.get("registered_output_parameter_values"), list)
        else None
    )
    workflow_yaml = ember_ctx.workflow_yaml
    code_artifact_metadata = ember_ctx.code_artifact_metadata
    workflow_definition = getattr(ember_ctx.last_workflow, "workflow_definition", None)
    raw_requested_block_labels = getattr(ember_ctx, "last_requested_block_labels", None)
    execution = result.execution if isinstance(result, _ExecutionResult) else None
    historical_run = _is_run_version_result(result_data)
    if historical_run:
        # The chat's draft is not what a finished run executed, so none of its signatures describe this run.
        workflow_yaml = None
        code_artifact_metadata = {}
        workflow_definition = None
        raw_requested_block_labels = result_data.get("requested_block_labels")
    elif execution is not None:
        workflow_yaml = execution.workflow_yaml
        code_artifact_metadata = execution.metadata
        workflow_definition = execution.snapshot.workflow.workflow_definition
        raw_requested_block_labels = result_data.get("requested_block_labels")
    result_requested_block_labels = result_data.get("requested_block_labels")
    raw_requested_values: list[Any] = (
        raw_requested_block_labels
        if isinstance(raw_requested_block_labels, list)
        else (result_requested_block_labels if isinstance(result_requested_block_labels, list) else [])
    )
    requested_block_labels = [label for label in raw_requested_values if isinstance(label, str)]
    block_shape_hashes = block_shape_hashes_by_label(
        requested_block_labels,
        workflow_definition,
    )
    result_page_evidence = (
        result_data.get("post_run_page_evidence")
        if isinstance(result_data.get("post_run_page_evidence"), dict)
        else None
    )
    blank_login_input_keys = (
        blank_login_credential_input_keys(workflow_yaml, execution.unbound_keys, execution.dispatched_input_values)
        if execution
        else []
    )
    outcome = recorded_outcome_from_run_blocks_result(
        result,
        page_evidence=result_page_evidence or ember_ctx.composition_page_evidence,
        runtime_failure_class=_same_run_runtime_failure_class(
            ember_ctx, _packet_string(result_data.get("workflow_run_id"))
        ),
        recorded_run_outcome=recorded_run_outcome,
        completion_verification=None,
        authored_structure_signature=authored_structure_signature_from_workflow(
            workflow_yaml,
            code_artifact_metadata,
        ),
        requested_output_parameter_payloads=requested_output_parameter_payloads,
        registered_output_parameter_payloads=registered_output_parameter_payloads,
        declared_goal_path_omissions=declared_goal_path_omissions,
        unbound_required_parameter_keys=execution.unbound_keys
        if execution
        else ([] if historical_run else list(ember_ctx.unbound_required_parameter_keys)),
        block_parameter_keys=authored_block_parameter_keys_from_workflow(
            workflow_yaml,
            code_artifact_metadata,
        ),
        block_shape_hashes=block_shape_hashes,
        block_associations_by_label=execution.associations
        if execution
        else ({} if historical_run else getattr(ember_ctx, "runner_code_block_associations_by_label", {})),
        blank_login_credential_input_keys=blank_login_input_keys,
    )
    raw_blocks = result_data.get("blocks")
    ai_fallback_blocks = _packet_ai_fallback_blocks(raw_blocks if isinstance(raw_blocks, list) else [])
    if outcome is not None and ai_fallback_blocks:
        outcome = outcome.model_copy(update={"ai_fallback_blocks": ai_fallback_blocks})
    if outcome is not None and execution is not None:
        outcome = outcome.model_copy(
            update={
                "upstream_outputs_not_supplied": execution.outputs_not_supplied,
                "saved_profile_not_loaded": execution.saved_profile_not_loaded,
                "started_on_empty_page": bool(execution.empty_page_steps),
                "workflow_proxy_not_used": execution.workflow_proxy_not_used,
                "earlier_steps_not_run": execution.earlier_steps_not_run,
                "missed_fixed_ip": execution.missed_fixed_ip is True,
                "failed_after_lacking_start": outcome.verdict == "repairable_failure"
                and not result.get("ok")
                and _same_run_runtime_failure_class(ember_ctx, outcome.workflow_run_id) is None
                and lacked_start(result_data),
            }
        )
    return outcome


def _record_build_test_outcome(
    ember_ctx: EmberContext,
    result: dict[str, Any],
    recorded_run_outcome: RecordedRunOutcome | None,
    declared_goal_path_omissions: Sequence[Mapping[str, str]] | None = None,
) -> None:
    # Kept on the result so a post-enrichment regrade reads the same omission facts this grade did.
    result[_INTERNAL_GOAL_PATH_OMISSIONS_KEY] = list(declared_goal_path_omissions or [])
    outcome = _build_recorded_build_test_outcome(
        ember_ctx,
        result,
        recorded_run_outcome,
        declared_goal_path_omissions,
    )
    record_build_test_outcome(ember_ctx, outcome)
    if isinstance(result, _ExecutionResult):
        result.execution.build_outcome = ember_ctx.latest_recorded_build_test_outcome if outcome is not None else None


def _stash_recorded_run_outcome(ember_ctx: EmberContext, outcome: RecordedRunOutcome) -> RecordedRunOutcome:
    if outcome.workflow_run_id is None:
        # Only a run this turn dispatched. The last-run pointer can hold a run inherited from an
        # earlier turn, and stamping it here would attribute this turn's outcome to that run.
        last_run_id = ember_ctx.last_run_blocks_workflow_run_id
        if last_run_id is not None and last_run_id in ember_ctx.dispatched_run_ids_this_turn:
            outcome = replace(outcome, workflow_run_id=last_run_id)
    ember_ctx.last_run_outcome = outcome
    for workflow_run_block_id in ember_ctx.last_run_outcome_block_ids:
        attempt = ember_ctx.narrative_block_attempts.get(workflow_run_block_id)
        if attempt is None or (
            outcome.workflow_run_id is not None and attempt["workflowRunId"] != outcome.workflow_run_id
        ):
            continue
        attempt["outcome"] = outcome.verdict
        attempt["outcomeRole"] = outcome.role
        if outcome.display_reason is None:
            attempt.pop("outcomeReason", None)
        else:
            attempt["outcomeReason"] = outcome.display_reason
    LOG.info(
        "ember_run_outcome_recorded",
        workflow_run_id=outcome.workflow_run_id,
        verdict=outcome.verdict,
        reason_code=outcome.reason_code,
        display_reason=outcome.display_reason,
        role=outcome.role,
        run_completed=outcome.run_completed,
    )
    return outcome


def _recorded_run_outcome(
    *,
    workflow_run_id: str | None = None,
    run_completed: bool | None = None,
) -> RecordedRunOutcome:
    """Record the completed run status without interpreting whether it met the request."""
    return RecordedRunOutcome(
        verdict="not_evaluated",
        workflow_run_id=workflow_run_id,
        run_completed=run_completed,
    )


async def _send_run_started_update(ember_ctx: EmberContext, workflow_run_id: str) -> None:
    try:
        await ember_ctx.stream.send(
            EmberRunStartedUpdate(
                type=EmberStreamMessageType.RUN_STARTED,
                workflow_run_id=workflow_run_id,
                skipped_prefix=list(ember_ctx.skipped_prefix_by_run_id.get(workflow_run_id, [])),
                timestamp=datetime.now(UTC),
            )
        )
    except Exception:
        LOG.debug("ember run_started send failed", exc_info=True)


async def _send_test_browser_starting_update(ember_ctx: EmberContext) -> None:
    try:
        await ember_ctx.stream.send(
            EmberTestBrowserStartingUpdate(
                type=EmberStreamMessageType.TEST_BROWSER_STARTING,
                timestamp=datetime.now(UTC),
            )
        )
    except Exception:
        LOG.debug("ember test_browser_starting send failed", exc_info=True)


async def _send_run_outcome_update(
    ember_ctx: EmberContext,
    result: dict[str, Any],
    *,
    verdict: RunOutcomeVerdict,
    reason_code: RunOutcomeReasonCode | None,
    display_reason: str | None,
    role: RunOutcomeRole = "recorded",
) -> None:
    stream = ember_ctx.stream
    if stream is None:
        return
    data = result.get("data")
    run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
    browser_session_id = data.get("browser_session_id") if isinstance(data, dict) else None
    overall_status = data.get("overall_status") if isinstance(data, dict) else None
    control_signal = data.get("control_signal") if isinstance(data, dict) else None
    control_kind = control_signal.get("kind") if isinstance(control_signal, dict) else None
    terminal_disposition = control_kind if isinstance(control_kind, str) else overall_status
    narrator_state = ember_ctx.narrator_state
    iteration = narrator_state.current_iteration if narrator_state is not None else 0
    try:
        await stream.send(
            EmberRunOutcomeUpdate(
                type=EmberStreamMessageType.RUN_OUTCOME,
                workflow_run_id=run_id if isinstance(run_id, str) else "",
                workflow_run_block_ids=list(ember_ctx.last_run_outcome_block_ids),
                block_labels=list(ember_ctx.last_run_blocks_block_labels),
                verdict=verdict,
                role=role,
                reason_code=reason_code,
                display_reason=display_reason,
                browser_session_id=browser_session_id if isinstance(browser_session_id, str) else None,
                workflow_permanent_id=ember_ctx.workflow_permanent_id,
                turn_id=ember_ctx.turn_id,
                workflow_copilot_chat_id=ember_ctx.workflow_copilot_chat_id,
                continuity_source="workflow_run",
                terminal_disposition=terminal_disposition if isinstance(terminal_disposition, str) else None,
                iteration=iteration,
                timestamp=datetime.now(UTC),
            )
        )
    except Exception:
        LOG.debug("ember run_outcome send failed", exc_info=True)


def _mark_stored_post_run_failure_page(ember_ctx: Any) -> None:
    run_id = ember_ctx.last_run_blocks_workflow_run_id
    evidence = ember_ctx.composition_page_evidence
    if not post_run_inspection_cleanly_matches(evidence, run_id):
        return
    url = evidence.get("current_url") or evidence.get("inspected_url") or ""
    _mark_post_run_page_observed(
        ember_ctx,
        source_tool="inspect_page_for_composition",
        url=url,
        page_evidence=evidence,
        source_browser_session_id=evidence.get("source_browser_session_id"),
    )
    page_title = evidence.get("page_title")
    if isinstance(page_title, str) and page_title:
        _workflow_verification_evidence(ember_ctx).page_title = page_title[:160]


async def _resolve_captcha_solver_availability(ember_ctx: Any, result_url: str | None = None) -> None:
    """Answer once, where we are async, whether this deployment can clear a captcha on this page.

    The sync diagnosis and repair readers cannot await, and an unanswered question reads as no
    solver, so resolving it here is what keeps a clearable captcha from being treated as a wall.
    """
    evidence = getattr(ember_ctx, "composition_page_evidence", None)
    url = None
    if isinstance(evidence, dict):
        url = evidence.get("current_url") or evidence.get("inspected_url")
    # Composition evidence is only stored under the code-only browser policy, so an inline run's
    # terminal URL is what the probe and the later comparison both key on.
    url = url or result_url
    try:
        available = (
            await app.AGENT_FUNCTION.captcha_solving_available(getattr(ember_ctx, "organization_id", None), url) is True
        )
    except Exception:
        # Unresolved, not disabled: a transient provider failure must not be reported to the model
        # as an organization setting. None keeps every `is True` gate closed exactly as before.
        LOG.warning("ember captcha solver availability lookup failed; leaving it unresolved", exc_info=True)
        ember_ctx.captcha_solver_available = None
        ember_ctx.captcha_solver_available_for_url = url
        return
    ember_ctx.captcha_solver_available = available
    ember_ctx.captcha_solver_available_for_url = url


def _carry_prior_attempt_change_identity_into_result(
    ember_ctx: EmberContext, result: dict[str, Any], tool_name: str
) -> None:
    """Tell a repeat failing hand-back whether the code it just ran differs from the code that raised.
    The rendered source binding compares the latest attempt to the current definition, which on a
    repeat failure reads as a match and says nothing about the prior attempt."""
    data = result.get("data")
    if result.get("ok") or not isinstance(data, dict):
        return
    run_id = data.get("workflow_run_id")
    latest = ember_ctx.latest_recorded_build_test_outcome
    if not isinstance(run_id, str) or not isinstance(latest, RecordedBuildTestOutcome):
        return
    identity = prior_attempt_change_identity(
        ember_ctx,
        attempted_block_label=latest.attempted_block_label or "",
        current_workflow_run_id=run_id,
    )
    if identity is None:
        return
    data["prior_attempt_change_identity"] = identity.model_dump(mode="json")
    LOG.info(
        "ember carried prior-attempt change identity into failing run result",
        tool_name=tool_name,
        workflow_run_id=run_id,
        prior_workflow_run_id=identity.prior_workflow_run_id,
        block_label=identity.block_label,
        changed=identity.changed,
        basis=identity.basis,
    )


_RUN_SIDE_CONNECT_STATES: dict[str, BuildTestConnectFailureState] = {
    "browser_session_closed": "already_closed",
    "browser_session_startup_timeout": "provisioning_unavailable",
    "browser_session_expired_before_run": "already_closed",
}
_RUN_SIDE_CONNECT_CATEGORIES = frozenset({"BROWSER_ERROR", "BROWSER_SESSION_EXPIRED"})


def _run_side_connect_state(failure_category: object) -> BuildTestConnectFailureState | None:
    if not isinstance(failure_category, list):
        return None
    for entry in failure_category:
        if isinstance(entry, dict) and entry.get("category") in _RUN_SIDE_CONNECT_CATEGORIES:
            state = _RUN_SIDE_CONNECT_STATES.get(str(entry.get("reason_code") or ""))
            if state is not None:
                return state
    return None


def _stamp_run_side_connect_failure(ember_ctx: EmberContext, result: dict[str, Any]) -> str | None:
    """Attach the typed browser-loss fact the run itself persisted at its lease seam, beside the
    run's own failure text, and return the sentence the user should see. Nothing here is inferred:
    a run that failed for any other reason carries no BROWSER_ERROR reason code and stays untyped,
    however its session row happens to look afterwards."""
    if result.get("ok"):
        return None
    data = result.get("data")
    if not isinstance(data, dict) or data.get("build_test_connect_failure") is not None:
        return None
    if data.get("blocks") or data.get("control_signal") is not None:
        return None
    workflow_run_id = data.get("workflow_run_id")
    if not isinstance(workflow_run_id, str) or not workflow_run_id:
        return None
    state = _run_side_connect_state(data.get("failure_category"))
    if state is None:
        return None
    session_id = data.get("browser_session_id")
    failure = BuildTestConnectFailure(
        state=state,
        browser_session_id=session_id if isinstance(session_id, str) and session_id else None,
        workflow_run_id=workflow_run_id,
    )
    data["build_test_connect_failure"] = failure.model_dump(mode="json", exclude_none=True)
    return build_test_connect_failure_sentence(failure)


def _stamp_code_block_not_acquired(result: dict[str, Any]) -> str | None:
    data = result.get("data")
    if not isinstance(data, dict) or data.get("build_test_connect_failure") is not None:
        return None
    failure = connect_failure_from_run_blocks_result(result)
    if failure is None:
        return None
    data["build_test_connect_failure"] = failure.model_dump(mode="json", exclude_none=True)
    return build_test_connect_failure_sentence(failure)


async def _capture_delivered_output_files(ember_ctx: EmberContext, result: dict[str, Any]) -> None:
    """Record the files this run published. Only a CODE block's row qualifies: the secure worker and the AI fallback's
    publisher replace whatever that block wrote under generated_file_artifact_ids; any other output is authored data."""
    data = result.get("data")
    run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
    if not isinstance(run_id, str) or not run_id:
        return
    ember_ctx.delivered_output_files = None
    if not isinstance(result, _ExecutionResult) or not result.execution.dispatched_to_worker:
        return
    try:
        rows = await _chronological_run_block_rows(run_id, ember_ctx.organization_id)
        generated = generated_file_artifact_ids(row.output for row in rows if row.block_type == BlockType.CODE)
        artifacts = (
            await _fetch_registered_download_artifacts(
                run_id=run_id,
                organization_id=ember_ctx.organization_id,
                downloaded_artifact_ids=sorted(generated),
                generated_artifact_ids=frozenset(),
            )
            if generated
            else []
        )
    except Exception as exc:
        LOG.warning("ember delivered output file read failed", workflow_run_id=run_id, error_type=type(exc).__name__)
        return
    files = [
        DeliveredOutputFile(artifact_id=artifact.artifact_id, filename=_artifact_file_name(artifact))
        for artifact in artifacts
    ]
    ember_ctx.delivered_output_files = (run_id, files)
    LOG.info(
        "ember recorded delivered output files",
        workflow_run_id=run_id,
        generated_count=len(generated),
        delivered_count=len(files),
    )


def _is_undispatched_run(result: Mapping[str, object]) -> bool:
    data = result.get("data")
    return isinstance(data, dict) and data.get("run_dispatched") is False


def _skips_build_test_finalize(result: Mapping[str, object]) -> bool:
    data = result.get("data")
    return (
        isinstance(data, dict) and data.get("run_dispatched") is False and data.get(_PROPOSAL_BIND_REFUSED_KEY) is True
    )


async def _verify_and_record_run_blocks_result(
    ember_ctx: Any, result: dict[str, Any], _handler_start: float
) -> RecordedBuildTestOutcome | None:
    """Record and emit the run fact once; no authoring judge may rewrite it."""
    if _is_undispatched_run(result):
        # A denied dispatch is not a new failed run; retain the last actual run's evidence.
        return None
    if result.get(_INTERNAL_RUN_OUTCOME_RECORDED_KEY) is True:
        recorded = result.execution.outcome if isinstance(result, _ExecutionResult) else ember_ctx.last_run_outcome
    else:
        recorded = _commit_run_blocks_record(ember_ctx, result)
        await _capture_delivered_output_files(ember_ctx, result)
    if not result.get("ok"):
        _mark_stored_post_run_failure_page(ember_ctx)
        latest = ember_ctx.latest_recorded_build_test_outcome
        if isinstance(result, _ExecutionResult) and recorded is not None and latest is not None:
            if latest.workflow_run_id == recorded.workflow_run_id:
                result.execution.build_outcome = latest
    if recorded is not None:
        await _send_run_outcome_update(
            ember_ctx,
            result,
            verdict=recorded.verdict,
            role=recorded.role,
            reason_code=recorded.reason_code,
            display_reason=recorded.display_reason,
        )
    # The solver probe reaches the browser and can be cancelled by the turn deadline, so it runs
    # only after the outcome is committed and emitted, and still before the caller builds repair context.
    await _resolve_captcha_solver_availability(ember_ctx, _result_current_url(result))
    if recorded is None:
        return None
    build_test_outcome = (
        result.execution.build_outcome
        if isinstance(result, _ExecutionResult)
        else getattr(ember_ctx, "latest_recorded_build_test_outcome", None)
    )
    result_data = result.get("data")
    result_run_id = result_data.get("workflow_run_id") if isinstance(result_data, dict) else None
    if isinstance(build_test_outcome, RecordedBuildTestOutcome) and build_test_outcome.workflow_run_id == result_run_id:
        return build_test_outcome
    return None


def _record_diagnosis_repair_contract(
    ember_ctx: Any,
    *,
    source_tool: str,
    result: dict[str, Any],
    workflow_updated: bool = False,
) -> DiagnosisRepairContract:
    execution = result.execution if isinstance(result, _ExecutionResult) else None
    executed_workflow_yaml = execution.workflow_yaml if execution else None
    executed_parameter_values = execution.parameter_values if execution else None
    inject_runtime_authoring_repair_context(ember_ctx, result)
    contract = build_diagnosis_repair_contract(
        source_tool=source_tool,
        result=result,
        ctx=ember_ctx,
        workflow_updated=workflow_updated,
        executed_workflow_yaml=executed_workflow_yaml,
        executed_parameter_values=executed_parameter_values,
    )
    ember_ctx.latest_diagnosis_repair_contract = contract
    trace_data = contract.to_trace_data()
    LOG.info(
        "ember diagnosis repair contract shadow",
        **{f"diagnosis_repair_{key}": value for key, value in trace_data.items()},
    )
    with ember_span("diagnosis_repair_contract", data=trace_data):
        pass
    return contract


def _packet_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _packet_string_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str) and item] if isinstance(value, list) else []


def _packet_page_obstructions(value: Any, omission_notices: list[str]) -> list[PageObstruction]:
    if value is None:
        return []
    if not isinstance(value, list):
        omission_notices.append("failure.page_state.obstructions omitted: repair-context value was malformed.")
        return []
    obstructions: list[PageObstruction] = []
    malformed = 0
    for item in value:
        try:
            obstructions.append(PageObstruction.model_validate(model_visible_composition_evidence(item)))
        except ValueError:
            malformed += 1
    if malformed:
        omission_notices.append(
            f"failure.page_state.obstructions omitted: {malformed} malformed repair-context item(s)."
        )
    return obstructions


def _packet_workflow_readback(ember_ctx: EmberContext) -> tuple[str | None, str]:
    accepted = ember_ctx.last_workflow_yaml
    if isinstance(accepted, str) and accepted.strip():
        return accepted, "accepted_write_readback"
    persisted = ember_ctx.persisted_workflow_yaml
    if isinstance(persisted, str) and persisted.strip():
        return persisted, "turn_start_persisted_readback"
    return None, "unavailable"


def _packet_page_state(data: Mapping[str, Any], omission_notices: list[str]) -> BuildTestPacketPageState | None:
    repair_context = data.get("authoring_repair_context")
    run_id = _packet_string(data.get("workflow_run_id"))
    if run_id is None:
        if isinstance(repair_context, Mapping):
            omission_notices.append("failure.page_state omitted: page evidence has no recorded workflow run identity.")
        return None
    repair_run_id = (
        _packet_string(repair_context.get("workflow_run_id")) if isinstance(repair_context, Mapping) else None
    )
    if isinstance(repair_context, Mapping) and repair_run_id != run_id:
        omission_notices.append("failure.page_state omitted repair-context fields belonging to another or unknown run.")
    repair = repair_context if isinstance(repair_context, Mapping) and repair_run_id == run_id else {}
    omission_notices.extend(_packet_string_list(repair.get("page_obstruction_omission_notices")))
    current_url = _packet_string(repair.get("current_url")) or _packet_string(data.get("current_url"))
    title = _packet_string(repair.get("current_title")) or _packet_string(data.get("page_title"))
    page_state = BuildTestPacketPageState(
        current_origin=_packet_string(repair.get("current_origin")),
        current_url=current_url,
        title=title,
        evidence_source=_packet_string(repair.get("page_evidence_source")),
        observed_after_workflow_run=repair.get("observed_after_workflow_run") is True,
        rendered_value_excerpt=_packet_string(repair.get("rendered_value_excerpt")),
        form_summaries=_packet_string_list(repair.get("page_form_summaries")),
        value_bindings=_packet_string_list(repair.get("page_value_bindings")),
        result_summaries=_packet_string_list(repair.get("page_result_summaries")),
        action_summaries=_packet_string_list(repair.get("page_action_summaries")),
        challenge_summaries=_packet_string_list(repair.get("page_challenge_summaries")),
        obstruction_summaries=_packet_string_list(repair.get("page_obstruction_summaries")),
        obstructions=_packet_page_obstructions(repair.get("page_obstructions"), omission_notices),
    )
    repair_page_state = (
        page_state
        if any(
            (
                page_state.current_origin,
                page_state.current_url,
                page_state.title,
                page_state.evidence_source,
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
    if repair and repair_page_state is not None:
        return repair_page_state
    raw_page_evidence = data.get("post_run_page_evidence")
    if isinstance(raw_page_evidence, Mapping):
        evidence_page_state = build_test_page_state_from_evidence(
            raw_page_evidence, workflow_run_id=run_id, omission_notices=omission_notices
        )
        if evidence_page_state is not None:
            return evidence_page_state
    return repair_page_state


_OWN_BROWSER_NOTE = (
    "This run executed in a browser other than the one this chat's browser tools drive by default, "
    "so the page it left behind is not the page they answer from."
)
_SHARED_BROWSER_NOTE = "This run executed in this chat's browser, which the browser tools drive by default."


def _packet_run_browser(data: Mapping[str, Any]) -> BuildTestPacketRunBrowser | None:
    """Say which browser ran this, so a look at 'the page' can be aimed at the right one."""
    detached = data.get("run_detached_from_chat")
    if not isinstance(detached, bool):
        return None
    return BuildTestPacketRunBrowser(
        ran_outside_this_chats_browser=detached,
        note=_OWN_BROWSER_NOTE if detached else _SHARED_BROWSER_NOTE,
    )


def _packet_locator_observations(
    data: Mapping[str, Any], omission_notices: list[str]
) -> list[BuildTestPacketLocatorObservation]:
    raw = data.get("authored_locator_observations")
    if raw is None:
        omission_notices.append(
            "failure.locator_observations omitted: no post-action locator observation was attempted for this run."
        )
        return []
    observations: list[BuildTestPacketLocatorObservation] = []
    malformed = 0
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, Mapping):
            malformed += 1
            continue
        try:
            observations.append(BuildTestPacketLocatorObservation.model_validate(entry))
        except ValueError:
            malformed += 1
    if malformed:
        omission_notices.append(f"failure.locator_observations omitted {malformed} malformed item(s).")
    if not observations and not malformed:
        omission_notices.append("failure.locator_observations empty: the failed block names no literal locator.")
    return observations


def _packet_registered_outputs(
    ember_ctx: EmberContext,
    data: Mapping[str, Any],
    run_id: str | None,
    omission_notices: list[str],
) -> list[BuildTestPacketRegisteredOutput]:
    parameter_omission = _packet_string(data.get("registered_output_values_omission"))
    if parameter_omission is not None:
        omission_notices.append(f"requested output accounting omitted: {parameter_omission}.")
    raw_blocks = data.get("blocks")
    if run_id is None:
        return []
    if not isinstance(raw_blocks, list):
        raw_blocks = []
    recorded_outputs: list[BuildTestPacketRegisteredOutput] = []
    malformed = 0
    redacted = 0
    null_block_outputs = 0
    block_output_labels: set[str] = set()
    status_by_label: dict[str, str | None] = {}
    for raw_block in raw_blocks:
        if not isinstance(raw_block, Mapping):
            malformed += 1
            continue
        label = _packet_string(raw_block.get("label"))
        if label is not None:
            status_by_label[label] = _packet_string(raw_block.get("status"))
        if "output" not in raw_block:
            continue
        if label is not None:
            block_output_labels.add(label)
        if raw_block.get("output") is None:
            null_block_outputs += 1
            continue
        raw_output = raw_block.get("output")
        scrubbed_output = scrub_secrets_from_structure(ember_ctx, raw_output)
        output_redacted = scrubbed_output != raw_output
        try:
            recorded_outputs.append(
                BuildTestPacketRegisteredOutput(
                    label=label,
                    status=_packet_string(raw_block.get("status")),
                    output=scrubbed_output,
                )
            )
            if output_redacted:
                redacted += 1
        except ValueError:
            malformed += 1

    # A loop can persist partial output directly on WorkflowRunOutputParameter before its
    # WorkflowRunBlock row receives an output. Preserve that same-run value in the compact packet
    # without replacing a real recorded block output when one exists.
    fallback_by_label: dict[str, dict[str, Any]] = {}
    fallback_redacted_labels: set[str] = set()
    other_run = 0
    unbound = 0
    raw_registered = data.get("registered_output_parameter_values")
    for raw_output in raw_registered if isinstance(raw_registered, list) else []:
        if not isinstance(raw_output, Mapping):
            malformed += 1
            continue
        if _packet_string(raw_output.get("workflow_run_id")) != run_id:
            other_run += 1
            continue
        label = _packet_string(raw_output.get("block_label"))
        key = _packet_string(raw_output.get("output_parameter_key"))
        if label is None or key is None:
            unbound += 1
            continue
        if label in block_output_labels:
            continue
        raw_value = raw_output.get("value")
        scrubbed_value = scrub_secrets_from_structure(ember_ctx, raw_value)
        fallback_by_label.setdefault(label, {})[key] = scrubbed_value
        if scrubbed_value != raw_value:
            fallback_redacted_labels.add(label)
    fallback_outputs: list[BuildTestPacketRegisteredOutput] = []
    for label, fallback_output in fallback_by_label.items():
        try:
            fallback_outputs.append(
                BuildTestPacketRegisteredOutput(
                    label=label,
                    status=status_by_label.get(label),
                    output=fallback_output,
                )
            )
        except ValueError:
            malformed += 1
    # Partial-loop fallback is the irreplaceable evidence in a died-mid-loop run. Put it before
    # ordinary block outputs so both the normal 12-item cap and aggregate 6-item cap retain it.
    outputs = fallback_outputs + recorded_outputs
    if fallback_by_label:
        omission_notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}included "
            f"{len(fallback_by_label)} item(s) reconstructed from same-run output-parameter rows "
            "because no workflow run block output was recorded."
        )
    redacted += len(fallback_redacted_labels)
    if malformed:
        omission_notices.append(f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}omitted {malformed} non-JSON or malformed item(s).")
    if null_block_outputs:
        omission_notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}omitted {null_block_outputs} explicit null workflow run block "
            "output(s); registered output-parameter rows cannot replace them."
        )
    if other_run:
        omission_notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}omitted {other_run} item(s) belonging to another or unknown run."
        )
    if unbound:
        omission_notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}omitted {unbound} output-parameter item(s) "
            "with no run-snapshot block mapping."
        )
    if redacted:
        omission_notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}redacted {redacted} item(s) containing registered secret values."
        )
    return outputs


def _packet_requested_outputs(
    data: Mapping[str, Any], run_id: str | None, omission_notices: list[str]
) -> list[BuildTestPacketRequestedOutput]:
    raw_outputs = data.get("requested_output_parameter_definitions")
    if not isinstance(raw_outputs, list):
        omission = _packet_string(data.get("requested_output_definitions_omission"))
        if omission is not None:
            omission_notices.append(f"requested_outputs omitted: {omission}.")
        return []
    outputs: list[BuildTestPacketRequestedOutput] = []
    malformed = 0
    other_run = 0
    for raw_output in raw_outputs:
        if not isinstance(raw_output, Mapping):
            malformed += 1
            continue
        output_run_id = _packet_string(raw_output.get("workflow_run_id"))
        if run_id is None or output_run_id != run_id:
            other_run += 1
            continue
        try:
            outputs.append(
                BuildTestPacketRequestedOutput(
                    workflow_run_id=output_run_id,
                    output_parameter_id=_packet_string(raw_output.get("output_parameter_id")) or "",
                    output_parameter_key=_packet_string(raw_output.get("output_parameter_key")) or "",
                    description=_packet_string(raw_output.get("description")),
                    block_label=_packet_string(raw_output.get("block_label")),
                    block_type=_packet_string(raw_output.get("block_type")),
                )
            )
        except ValueError:
            malformed += 1
    if malformed:
        omission_notices.append(f"requested_outputs omitted {malformed} malformed item(s).")
    if other_run:
        omission_notices.append(f"requested_outputs omitted {other_run} item(s) belonging to another run.")
    return outputs


def _packet_downloads(
    ember_ctx: EmberContext,
    data: Mapping[str, Any],
    omission_notices: list[str],
) -> list[BuildTestPacketDownload]:
    run_id = _packet_string(data.get("workflow_run_id"))
    if run_id is None:
        return []
    raw_blocks = data.get("blocks")
    blocks = raw_blocks if isinstance(raw_blocks, list) else []
    outputs_by_label = {
        label: extracted
        for block in blocks
        if isinstance(block, Mapping)
        and isinstance((label := block.get("label")), str)
        and isinstance((extracted := block.get("extracted_data")), Mapping)
    }
    generated = generated_file_artifact_ids(
        block.get("extracted_data") for block in blocks if isinstance(block, Mapping)
    )
    artifact_ids = _collect_downloaded_artifact_ids(outputs_by_label, generated=frozenset())
    evidence = ember_ctx.registered_artifact_evidence
    names_by_id: dict[str, str | None] = {
        file["artifact_id"]: name
        for output in outputs_by_label.values()
        if isinstance(files := output.get("downloaded_files"), list)
        for file in files
        if isinstance(file, Mapping)
        and isinstance(file.get("artifact_id"), str)
        and (name := _packet_string(file.get("filename")))
    }
    entries_by_id: dict[str, RegisteredArtifactEntry] = {}
    if isinstance(evidence, RegisteredArtifactEvidence):
        if evidence.workflow_run_id == run_id:
            entries_by_id = {
                entry.artifact_id: entry for entry in evidence.entries if entry.artifact_id not in generated
            }
            names_by_id |= {
                artifact_id: name
                for artifact_id, entry in entries_by_id.items()
                if (name := _packet_string(entry.file_name))
            }
            artifact_ids.extend(artifact_id for artifact_id in entries_by_id if artifact_id not in artifact_ids)
            for notice in evidence.omission_notices:
                append_omission_notice(omission_notices, notice)
        elif any(names_by_id.get(artifact_id) is None for artifact_id in artifact_ids):
            omission_notices.append(
                f"{DOWNLOADS_NOTICE_PREFIX}omitted file names from artifact evidence belonging to another run."
            )
    downloads: list[BuildTestPacketDownload] = []
    for artifact_id in artifact_ids:
        entry = entries_by_id.get(artifact_id)
        downloads.append(
            BuildTestPacketDownload(
                artifact_id=artifact_id,
                file_name=names_by_id.get(artifact_id),
                generated=True if artifact_id in generated else None,
                text=entry.text if entry else None,
                page_count=entry.page_count if entry else None,
                char_count=entry.char_count if entry else None,
                truncated=entry.truncated if entry else None,
                text_layer_problem=entry.text_layer_problem if entry else None,
                row_count=entry.row_count if entry else None,
                empty_columns=list(entry.empty_columns) if entry and entry.empty_columns else None,
                error=entry.error if entry else None,
            )
        )
    return downloads


def _packet_unfinished_items(
    ember_ctx: EmberContext,
    run_id: str | None,
    recorded_outcome: RecordedBuildTestOutcome | None,
    declared_goal_path_omissions: object,
    omission_notices: list[str],
    unverified_block_labels: Sequence[str],
) -> list[BuildTestPacketUnfinishedItem]:
    latest_outcome = getattr(ember_ctx, "latest_recorded_build_test_outcome", None)
    outcome = recorded_outcome or (latest_outcome if isinstance(latest_outcome, RecordedBuildTestOutcome) else None)
    if run_id is None:
        if unverified_block_labels or outcome is not None:
            omission_notices.append("unfinished_items omitted: recorded unfinished evidence is not bound to this run.")
        return []
    outcome_matches_run = outcome is not None and outcome.workflow_run_id == run_id
    if not outcome_matches_run and (unverified_block_labels or outcome is not None):
        omission_notices.append("unfinished_items omitted: recorded unfinished evidence is not bound to this run.")
    unfinished: list[BuildTestPacketUnfinishedItem] = (
        [
            BuildTestPacketUnfinishedItem(kind="unverified_block", label=label)
            for label in dict.fromkeys(unverified_block_labels)
            if isinstance(label, str) and label
        ]
        if outcome_matches_run
        else []
    )
    # Keyed by owning block as well as path: two blocks can omit the same declared path, and
    # collapsing them here would tell repair to fix one and leave the other broken.
    missing_by_path: dict[tuple[str, str | None], str | None] = {}
    if outcome is not None and outcome.workflow_run_id == run_id:
        for fact in outcome.missing_requested_output_facts:
            output_path = _packet_string(fact.get("output_path"))
            if output_path is not None:
                block_label = _packet_string(fact.get("block_label"))
                missing_by_path[(output_path, block_label)] = _packet_string(fact.get("reason_code"))
    unfinished.extend(
        BuildTestPacketUnfinishedItem(
            kind="missing_requested_output",
            label=block_label,
            output_path=path,
            reason_code=reason_code,
        )
        for (path, block_label), reason_code in missing_by_path.items()
    )
    if run_id is not None and isinstance(declared_goal_path_omissions, list):
        observed_paths: set[tuple[str, str | None]] = set()
        for omission in declared_goal_path_omissions:
            if not isinstance(omission, Mapping):
                continue
            output_path = _packet_string(omission.get("output_path"))
            if output_path is None:
                continue
            observed_paths.add((output_path, _packet_string(omission.get("block_label"))))
        unfinished.extend(
            BuildTestPacketUnfinishedItem(
                kind="requested_output_observation",
                label=block_label,
                output_path=output_path,
            )
            for output_path, block_label in sorted(observed_paths, key=lambda item: (item[0], item[1] or ""))
        )
    return unfinished


def build_test_evidence_packet(
    ember_ctx: EmberContext,
    result: Mapping[str, Any],
    *,
    recorded_outcome: RecordedBuildTestOutcome | None = None,
) -> BuildTestEvidencePacket:
    raw_data = result.get("data")
    data = raw_data if isinstance(raw_data, Mapping) else {}
    omission_notices: list[str] = []
    raw_goal_path_omissions = result.get(_INTERNAL_GOAL_PATH_OMISSIONS_KEY)
    workflow_yaml, workflow_source = _packet_workflow_readback(ember_ctx)
    if isinstance(result, _ExecutionResult):
        workflow_yaml = result.execution.workflow_yaml
        workflow_source = f"{result.execution.snapshot.provenance}_execution_snapshot"
    workflow_yaml = strip_ember_yaml_headers(workflow_yaml)
    if workflow_yaml is not None:
        workflow_yaml = drop_submitted_note_fields(workflow_yaml, keep_notes=ember_sees_notes(ember_ctx))
    if workflow_yaml is None:
        omission_notices.append(
            "canonical_workflow_yaml omitted: no accepted or turn-start persistence readback exists."
        )

    attempted_labels = _packet_string_list(data.get("requested_block_labels"))
    executed_labels = _packet_string_list(data.get("executed_block_labels"))
    run_id = _packet_string(data.get("workflow_run_id"))
    run_status = _packet_string(data.get("overall_status"))
    if run_id is None:
        omission_notices.append("run.workflow_run_id omitted: no workflow run was recorded for this result.")
    if run_status is None:
        omission_notices.append("run.status omitted: no recorded run status exists for this result.")
    if run_id is not None and data.get("browser_start") is None:
        omission_notices.append(
            f"run.browser_start, run.fixed_ip and run.upstream_outputs_not_supplied omitted: {_TEST_START_NOT_RECORDED}"
        )
    if not attempted_labels:
        omission_notices.append("attempted_block_labels omitted: no block run attempt was recorded.")
    if not executed_labels:
        omission_notices.append("executed_block_labels omitted: no block execution was recorded.")

    raw_blocks = data.get("blocks")
    blocks = raw_blocks if isinstance(raw_blocks, list) else []
    block_rows = [block for block in blocks if isinstance(block, Mapping)]
    failed_block = None if outside_cancel_from_result(result) is not None else newest_failed_block(block_rows)
    action_trace = _packet_string_list(data.get("action_trace_summary"))
    action_observations = _packet_string_list(data.get("action_observations"))
    if not action_observations:
        omission_notices.append(ACTION_OBSERVATIONS_EMPTY)
    omission_notices.extend(_packet_string_list(data.get("block_fact_omission_notices")))
    omission_notices.extend(_packet_string_list(data.get("loop_inputs_omission_notices")))
    observed_block_end_urls = coerce_block_end_urls(data.get("observed_block_end_urls"), omission_notices)
    per_block_action_observations = coerce_block_action_observations(
        data.get("per_block_action_observations"), omission_notices
    )
    page_state = _packet_page_state(data, omission_notices)
    raw_page_evidence = data.get("post_run_page_evidence")
    page_capture = post_run_page_capture_from_result(
        data,
        raw_page_evidence if isinstance(raw_page_evidence, Mapping) else None,
    )
    if page_capture is None and recorded_outcome is not None:
        page_capture = recorded_outcome.page_capture
    failure: BuildTestPacketFailure | None = None
    if failed_block is not None or result.get("ok") is False:
        connect_failure = (
            recorded_outcome.connect_failure
            if recorded_outcome is not None
            else connect_failure_from_run_blocks_result(result)
        )
        if recorded_outcome is not None and recorded_outcome.workflow_run_id == run_id:
            failed_operation = recorded_outcome.failed_operation
            if failed_operation is not None and failed_operation.workflow_run_id != run_id:
                failed_operation = None
        else:
            failed_operation = failed_operation_from_run_blocks_result(result)
        if failed_operation is not None:
            if failed_operation.workflow_run_id is None:
                omission_notices.append(
                    "failure.failed_operation.workflow_run_id omitted: no run identity was recorded for the operation."
                )
            if failed_operation.workflow_run_block_id is None:
                omission_notices.append(
                    "failure.failed_operation.workflow_run_block_id omitted: no run-block identity was recorded for "
                    "the operation."
                )
            if failed_operation.block_label is None:
                omission_notices.append(
                    "failure.failed_operation.block_label omitted: no block label was recorded for the operation."
                )
            if failed_operation.failing_line is None:
                omission_notices.append(
                    "failure.failed_operation.failing_line omitted: no failing code line was recorded for the operation."
                )
        failed_output = failed_block.get("output") if failed_block is not None else None
        failure_page_state = failed_output.get("failure_page_state") if isinstance(failed_output, Mapping) else None
        if not isinstance(failure_page_state, Mapping):
            failure_page_state = {}
        failure = BuildTestPacketFailure(
            final_url=_packet_string(failure_page_state.get("final_url")),
            receiver_url=_packet_string(failure_page_state.get("receiver_url")),
            page_title=_packet_string(failure_page_state.get("page_title")),
            covering_element=_packet_string(failure_page_state.get("covering_element")),
            **recorded_observations(failed_output),
            workflow_run_block_id=(
                _packet_string(failed_block.get("workflow_run_block_id")) if failed_block is not None else None
            ),
            task_id=_packet_string(failed_block.get("task_id")) if failed_block is not None else None,
            step_id=_packet_string(failed_block.get("step_id")) if failed_block is not None else None,
            block_label=_packet_string(failed_block.get("label")) if failed_block is not None else None,
            block_type=_packet_string(failed_block.get("block_type")) if failed_block is not None else None,
            block_status=_packet_string(failed_block.get("status")) if failed_block is not None else run_status,
            reason=(
                _packet_string(failed_block.get("failure_reason"))
                if failed_block is not None
                else _packet_string(data.get("failure_reason")) or _packet_string(result.get("error"))
            ),
            error_codes=(_packet_string_list(failed_block.get("error_codes")) if failed_block is not None else []),
            failing_line=data.get("failing_code_line") if type(data.get("failing_code_line")) is int else None,
            failed_operation=failed_operation,
            connect_failure=connect_failure,
            action_trace=action_trace,
            page_state=page_state,
            locator_observations=_packet_locator_observations(data, omission_notices),
        )
        if not action_trace:
            omission_notices.append("failure.action_trace omitted: no failed action was recorded.")
        if page_state is None:
            omission_notices.append("failure.page_state omitted: no bounded same-run page state was recorded.")
        if failure.reason is None:
            omission_notices.append("failure.reason omitted: no recorded failure reason exists.")
    else:
        omission_notices.append(
            FAILURE_OMITTED_AGENT_STEP_CHILD
            if recovered_agent_step_child_ids(block_rows)
            else FAILURE_OMITTED_NONE_RECORDED
        )
        terminal_omission = _packet_string(data.get("terminal_page_evidence_omission"))
        if terminal_omission is not None:
            omission_notices.append(f"page_state terminal artifact omitted: {terminal_omission}.")
        elif page_state is None:
            omission_notices.append("page_state omitted: no bounded same-run terminal page state was recorded.")

    requested_outputs = _packet_requested_outputs(data, run_id, omission_notices)
    registered_outputs = _packet_registered_outputs(ember_ctx, data, run_id, omission_notices)
    if not registered_outputs:
        omission_notices.append(
            f"{REGISTERED_OUTPUTS_NOTICE_PREFIX}empty: no workflow run block output or registered output-parameter "
            "value was recorded."
        )
    downloads = _packet_downloads(ember_ctx, data, omission_notices)
    if not downloads:
        omission_notices.append(f"{DOWNLOADS_NOTICE_PREFIX}empty: no registered download artifact was recorded.")

    screenshot_present = (
        run_id is not None and isinstance(data.get("screenshot_base64"), str) and bool(data.get("screenshot_base64"))
    )
    screenshot_provenance = "data.screenshot_base64" if screenshot_present else None
    if not screenshot_present and run_id is not None:
        failed_screenshot = next(
            (
                block
                for block in blocks
                if isinstance(block, Mapping)
                and isinstance(block.get("screenshot_b64"), str)
                and bool(block.get("screenshot_b64"))
            ),
            None,
        )
        if failed_screenshot is not None:
            screenshot_present = True
            screenshot_provenance = "data.blocks[].screenshot_b64"
    if not screenshot_present:
        omission_notices.append(
            SCREENSHOT_OMITTED_NOT_KEPT
            if any(row.get("at_failure_evidence") == SCREENSHOTS_NOT_KEPT for row in block_rows)
            else "screenshot omitted: no final or failed-block screenshot was recorded."
        )

    unfinished_items = _packet_unfinished_items(
        ember_ctx,
        run_id,
        recorded_outcome,
        raw_goal_path_omissions,
        omission_notices,
        # The chat's unverified labels describe its current draft, not the version a finished run executed.
        unverified_block_labels=[] if _is_run_version_result(data) else ember_ctx.last_unverified_block_labels,
    )
    if not unfinished_items:
        omission_notices.append("unfinished_items empty: recorded outcome and workflow evidence identify none.")
    ai_fallback_blocks = (
        recorded_outcome.ai_fallback_blocks if recorded_outcome is not None else None
    ) or _packet_ai_fallback_blocks(blocks)
    if ai_fallback_blocks and len(ai_fallback_blocks) > _AI_FALLBACK_PACKET_MAX_BLOCKS:
        append_omission_notice(
            omission_notices,
            f"ai_fallback_blocks shortened: {len(ai_fallback_blocks) - _AI_FALLBACK_PACKET_MAX_BLOCKS} oldest "
            "item(s) omitted; get_run_results carries every block's ai_fallback.",
        )
        ai_fallback_blocks = ai_fallback_blocks[-_AI_FALLBACK_PACKET_MAX_BLOCKS:]

    packet = BuildTestEvidencePacket(
        workflow_permanent_id=ember_ctx.workflow_permanent_id,
        canonical_workflow_yaml=workflow_yaml,
        canonical_workflow_source=workflow_source,
        canonical_workflow_yaml_complete=workflow_yaml is not None,
        attempted_block_labels=attempted_labels,
        executed_block_labels=executed_labels,
        run=BuildTestPacketRun(
            browser_used=_packet_string(data.get("browser")),
            execution_source=data.get("execution_source"),
            loop_inputs=data.get(LOOP_INPUTS_KEY),
            browser_start=data.get("browser_start"),
            fixed_ip=_packet_string(data.get("fixed_ip")),
            workflow_run_id=run_id,
            browser_session_id=_packet_string(data.get("browser_session_id")),
            browser_family=_packet_string(data.get("browser_family")),
            status=run_status,
            browser=_packet_run_browser(data),
            credits_used=data.get("credits_used"),
            upstream_outputs_not_supplied=data.get(UPSTREAM_OUTPUTS_NOT_SUPPLIED_KEY),
        ),
        action_observations=action_observations,
        observed_block_end_urls=observed_block_end_urls,
        per_block_action_observations=per_block_action_observations,
        failure=failure,
        page_state=page_state if failure is None else None,
        page_capture=page_capture,
        requested_outputs=requested_outputs,
        registered_outputs=registered_outputs,
        downloads=downloads,
        screenshot=BuildTestPacketScreenshot(present=screenshot_present, provenance=screenshot_provenance),
        unfinished_items=unfinished_items,
        omission_notices=omission_notices,
        ai_fallback_blocks=ai_fallback_blocks,
    )
    return BuildTestEvidencePacket.model_validate(redact_totp_runtime_values(packet.model_dump(mode="json")))


def finalize_build_test_result(
    ember_ctx: EmberContext,
    *,
    source_tool: str,
    result: dict[str, Any],
    workflow_updated: bool = False,
    diagnosis_shadow_eligible: bool = True,
    recorded_outcome: RecordedBuildTestOutcome | None = None,
) -> dict[str, Any]:
    """Finalize diagnosis state and attach the one shared factual packet."""
    if _skips_build_test_finalize(result):
        return result
    # Tool seams sometimes deliberately suppress collection and return no recorded outcome.
    # Treat any non-record as absent rather than allowing a test double or failed observer to
    # contaminate the model-facing packet.
    if not isinstance(recorded_outcome, RecordedBuildTestOutcome):
        recorded_outcome = None
    contract: DiagnosisRepairContract | None = None
    if diagnosis_shadow_eligible:
        contract = _record_diagnosis_repair_contract(
            ember_ctx,
            source_tool=source_tool,
            result=result,
            workflow_updated=workflow_updated,
        )
    data = result.get("data")
    if not isinstance(data, dict):
        data = {}
        result["data"] = data
    packet = build_test_evidence_packet(
        ember_ctx,
        result,
        recorded_outcome=recorded_outcome,
    )
    if contract is not None and (contract.challenge is not None or contract.levers):
        packet = packet.model_copy(
            update={
                "challenge": contract.challenge,
                "levers": list(contract.levers),
                "challenge_notices": challenge_notices(contract.challenge, list(contract.levers)),
            }
        )
    # Both scrubs below reach the model, so the driver codes the run commit restored are restored again:
    # in the result, and in the packet's copy of the failed block's codes.
    driver_codes = _preserved_machine_codes(ember_ctx, result)
    driver_code_values = {code for _, _, code in driver_codes}
    packet_payload = packet.model_dump(mode="json", exclude_none=True)
    packet_failure = packet_payload.get("failure")
    packet_codes = packet_failure.get("error_codes") if isinstance(packet_failure, dict) else None
    packet_driver_codes = [(index, code) for index, code in enumerate(packet_codes or []) if code in driver_code_values]
    data[BUILD_TEST_PACKET_KEY] = scrub_secrets_from_structure(ember_ctx, packet_payload)
    sanitized = redact_totp_runtime_values(scrub_secrets_from_structure(ember_ctx, result))
    if sanitized is not result:
        result.clear()
        result.update(sanitized)
    restore_machine_codes(result, driver_codes)
    scrubbed_data = result.get("data")
    scrubbed_packet = scrubbed_data.get(BUILD_TEST_PACKET_KEY) if isinstance(scrubbed_data, dict) else None
    scrubbed_failure = scrubbed_packet.get("failure") if isinstance(scrubbed_packet, dict) else None
    scrubbed_codes = scrubbed_failure.get("error_codes") if isinstance(scrubbed_failure, dict) else None
    if isinstance(scrubbed_codes, list):
        for index, code in packet_driver_codes:
            if index < len(scrubbed_codes):
                scrubbed_codes[index] = code
    return result


async def hydrate_prior_run_packet(
    ember_ctx: EmberContext,
    *,
    workflow_run_id: str | None,
    queue_failure_frame: bool = False,
) -> dict[str, Any] | None:
    """The persisted facts of a run this turn did not perform, as the one shared packet. Diagnosis
    shadow recording is off: nothing was diagnosed here, the run already happened."""
    if not workflow_run_id:
        return None
    # A turn that cannot read its origin run still has to run. Reading, validating and projecting
    # all sit inside this, so a failure anywhere degrades to no packet rather than ending the turn.
    try:
        result = await _get_run_results(
            {"workflow_run_id": workflow_run_id},
            ember_ctx,
            read_live_page=False,
            admit_sensitive_origin_artifact=False,
        )
        if result.get("ok") is False:
            return None
        recorded_outcome = _build_recorded_build_test_outcome(ember_ctx, result, recorded_run_outcome=None)
        finalized = finalize_build_test_result(
            ember_ctx,
            source_tool="get_run_results",
            result=result,
            diagnosis_shadow_eligible=False,
            recorded_outcome=recorded_outcome,
        )
        data = finalized.get("data")
        packet = data.get(BUILD_TEST_PACKET_KEY) if isinstance(data, dict) else None
        if not isinstance(packet, dict):
            return None
        # The same bounded projection the tool path applies. This one is rendered into the user
        # turn, which the input budget does not trim, so an unbounded packet would reach the model.
        projected = project_build_test_packet_for_llm(BuildTestEvidencePacket.model_validate(packet)).model_dump(
            mode="json", exclude_none=True
        )
    except Exception:
        LOG.warning("ember prior-run packet unavailable", workflow_run_id=workflow_run_id, exc_info=True)
        return None
    if queue_failure_frame:
        try:
            enqueue_screenshot_from_result(ember_ctx, result, provenance=stored_run_frame_provenance(result))
        except Exception:
            LOG.warning("ember prior-run frame not queued", workflow_run_id=workflow_run_id, exc_info=True)
    # The prompt already carries the workflow in its own section; a second copy here would sit
    # unlabelled beside it, and disagree with it whenever the editor holds an unsaved draft.
    for field in ("canonical_workflow_yaml", "canonical_workflow_yaml_complete", "canonical_workflow_source"):
        projected.pop(field, None)
    notices = projected.get("omission_notices")
    if isinstance(notices, list):
        kept = [n for n in notices if not (isinstance(n, str) and "canonical_workflow_yaml" in n)]
        if kept:
            projected["omission_notices"] = kept
        else:
            projected.pop("omission_notices", None)
    return projected


def _diagnosis_repair_tool_error(ember_ctx: Any, source_tool: str, error: str) -> str:
    result = {"ok": False, "error": error}
    finalize_build_test_result(ember_ctx, source_tool=source_tool, result=result)
    return json.dumps(sanitize_tool_result_for_llm(source_tool, result))


def _run_blocks_span_data(
    block_labels: list[str],
    labels_to_execute: list[str],
    frontier_start_label: str | None,
    seeded_outputs: dict[str, Any],
    ctx: object,
) -> dict[str, Any]:
    return {
        "requested_block_labels": block_labels,
        "executed_block_labels": labels_to_execute,
        "frontier_start_label": frontier_start_label,
        "seeded_output_count": len(seeded_outputs or {}),
        "block_count": len(block_labels),
    }
