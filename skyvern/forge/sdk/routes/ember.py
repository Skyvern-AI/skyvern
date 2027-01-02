import asyncio
import contextlib
import contextvars
import hmac
import io
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Annotated, Any, Literal, TypeVar, cast, get_args
from urllib.parse import urlparse

import structlog
import yaml
from fastapi import (
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from opentelemetry import trace as otel_trace
from playwright.async_api import BrowserContext
from pydantic import ValidationError
from sse_starlette import EventSourceResponse

from skyvern import analytics
from skyvern.config import settings
from skyvern.constants import EMBER_RUN_CREATOR
from skyvern.exceptions import HttpException as VaultHttpException
from skyvern.exceptions import InvalidWorkflowReferenceId, SkyvernHTTPException, WorkflowPinnedByRunGroup
from skyvern.forge import app
from skyvern.forge.agent_functions import AuditEvent, EmberCancelSignals, record_request_audit_event
from skyvern.forge.sdk.agents.skills import ember_skill_session
from skyvern.forge.sdk.api.files import is_uploaded_file_id
from skyvern.forge.sdk.api.llm.api_handler import LLMAPIHandler
from skyvern.forge.sdk.api.llm.exceptions import LLMProviderError
from skyvern.forge.sdk.artifact.models import ArtifactType, LogEntityType
from skyvern.forge.sdk.cache.base import BaseCache
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.event_source_stream import EventSourceStream, FastAPIEventSourceStream
from skyvern.forge.sdk.core.signing_secrets import SigningScope, keyed_digest
from skyvern.forge.sdk.db.enums import WorkflowBuildSource
from skyvern.forge.sdk.db.exceptions import (
    CredentialSitesChangedError,
    DatabaseConnectionUnavailableError,
    DuplicateEmberTurnError,
    EmberProposalConflictError,
    EmberTurnRunningError,
    NotFoundError,
)
from skyvern.forge.sdk.ember.agent import (
    ACCOUNT_PICK_PROPOSAL_CHANGED_REPLY,
    completed_tool_names,
    run_ember_agent,
    stopped_turn_facts,
    turn_facts_for_context,
)
from skyvern.forge.sdk.ember.ask_user import (
    CREDENTIAL_DELETE_CONCURRENCY,
    CREDENTIAL_DELETE_RECORD_ATTEMPTS,
    CREDENTIAL_DELETE_RECORD_RETRY_DELAY,
    CREDENTIAL_DELETE_TIMEOUT,
    DETACHED_QUESTION_CLIENT_GRACE,
    CredentialDeleteOutcome,
    QuestionInteraction,
    QuestionResponse,
    question_claim_lease_expired,
    question_wait_is_live,
)
from skyvern.forge.sdk.ember.browser_ablation import EmberEvalMode
from skyvern.forge.sdk.ember.build_test_connect_failure import SUPERSEDED_BY_NEWER_TEST_REASON
from skyvern.forge.sdk.ember.canonical_ownership import workflow_content_fingerprint
from skyvern.forge.sdk.ember.config import EmberConfig
from skyvern.forge.sdk.ember.context import (
    AgentResult,
    EmberContext,
    ProposalDisposition,
    TurnNarrativePayload,
    clear_proposed_credential,
)
from skyvern.forge.sdk.ember.cost_telemetry import EmberCostLedger, current_ember_cost, ember_cost_scope
from skyvern.forge.sdk.ember.credential_generation import generate_registration_password
from skyvern.forge.sdk.ember.credential_pause import (
    MANUAL_SIGN_IN_CLAIM_SECONDS,
    MANUAL_SIGN_IN_SAVE_TIMEOUT_SECONDS,
    CredentialPauseRejection,
    OneTimeCodeClaim,
    OneTimeCodeFailure,
    OneTimeCodeSubmitted,
    SignedInProfile,
    SiteChangeClaim,
    ask_credential_site,
    check_credential_pause_resumable,
    claim_credential_generation,
    claim_credential_site_change,
    claim_manual_sign_in,
    claim_one_time_code,
    credential_pause_is_active,
    credential_pause_site_url,
    email_setup_card_credential_id,
    finish_credential_generation,
    finish_credential_site_change,
    finish_manual_sign_in,
    finish_one_time_code,
    longest_credential_pause_seconds,
    one_time_code_challenge,
    one_time_code_claim_live,
    pending_credential_requests,
    read_managed_address_setup,
    resolve_credential_pause,
    sign_in_site,
    start_manual_sign_in,
)
from skyvern.forge.sdk.ember.credential_resolution import load_credentials, loggable_origin
from skyvern.forge.sdk.ember.demonstration_recorder import (
    DemonstrationRecord,
    DemonstrationRecorder,
    DemonstrationRejection,
    active_demonstration,
    append_demonstration_control,
    claim_demonstration_recording,
    demonstration_action_labels,
    demonstration_cache,
    demonstration_file_ids,
    demonstration_limit_reached,
    demonstration_time_limit_reached,
    finish_shielded,
    load_demonstration_record,
    unfinished_computer_demonstration,
    validate_demonstration_for_replay,
    wait_for_demonstration_stop,
)
from skyvern.forge.sdk.ember.enforcement import EXPIRED_TURN_REPLY_SECONDS, TOTAL_TIMEOUT_SECONDS
from skyvern.forge.sdk.ember.eval_llm_overrides import (
    EMBER_EVAL_LLM_OVERRIDES_HEADER,
    EVAL_LLM_OVERRIDES_HEADER,
    EvalLLMOverrides,
    admit_eval_llm_overrides,
    current_eval_llm_overrides,
    eval_llm_override_scope,
)
from skyvern.forge.sdk.ember.goal_suggestion import suggest_goal_from_code
from skyvern.forge.sdk.ember.interruption import (
    INTERRUPTED_TERMINAL_REASON,
    InterruptedTurnFacts,
    cancel_notice,
    render_interrupted_message,
)
from skyvern.forge.sdk.ember.live_narrative import read_live_turn_narrative
from skyvern.forge.sdk.ember.llm_config import resolve_main_ember_handler, resolve_raw_secret_safety_handler
from skyvern.forge.sdk.ember.one_time_code_entry import enter_one_time_code, one_time_code_spellings
from skyvern.forge.sdk.ember.proposal_accept import (
    _accepted_workflow_title,
    _client_sent_no_proposal_token,
    _resolve_proposal_for_accept,
    accept_ember_proposal,
)
from skyvern.forge.sdk.ember.recoverable_failure import (
    RecoverableFailure,
    build_recoverable_failure,
    format_recoverable_failure_reply,
    iter_exception_chain,
    merge_failure_into_context,
)
from skyvern.forge.sdk.ember.repair_origin_run import RepairOriginRefusal, resolve_repair_origin_binding
from skyvern.forge.sdk.ember.request_policy import (
    UNSCREENED_MESSAGE_PLACEHOLDER,
    raw_secret_safety_log_fields,
    screen_raw_secret_safety,
)
from skyvern.forge.sdk.ember.review_gate import parse_execution_receipts, serialize_execution_receipts
from skyvern.forge.sdk.ember.running_browser import selected_running_browser_id
from skyvern.forge.sdk.ember.runtime import close_browser_session_quietly
from skyvern.forge.sdk.ember.steer import STEER_DOORBELL_TTL, ember_steer_key
from skyvern.forge.sdk.ember.tools.account_groups import recover_account_group_links, single_run_submit_enabled
from skyvern.forge.sdk.ember.tools.credential_deletion import (
    credential_delete_enabled,
    enforce_credential_delete_access,
)
from skyvern.forge.sdk.ember.tools.credentials import UNAPPROVED_CONNECTION_REASON_CODE
from skyvern.forge.sdk.ember.tools.login_browser import restart_demonstration_for_login
from skyvern.forge.sdk.ember.tools.workflow_copy import copy_refusal, recheck_workflow_copy
from skyvern.forge.sdk.ember.tools.workflow_update import (
    _validated_pending_workflow_proposal,
    ember_canvas_fingerprints,
    ember_workflow_yaml_matches,
    private_workflow_settings_from_proposal,
    proposal_canvas_rename,
    proposal_is_displayable,
    proposal_workflow_fingerprint,
    resolve_revision_title,
    shown_proposal_yaml,
    strip_ember_yaml_headers,
)
from skyvern.forge.sdk.ember.turn_outcome import (
    AccountPickTestResume,
    EmberComposerMode,
    account_pick_test_resume,
    build_minimal_turn_outcome,
    carried_account_choice_fields,
    with_ember_code_mode_metadata,
    with_turn_id,
)
from skyvern.forge.sdk.ember.workflow_credential_utils import workflow_connection_ids
from skyvern.forge.sdk.ember.workflow_yaml import (
    INHERITED_WORKFLOW_SETTINGS_FIELDS,
)
from skyvern.forge.sdk.ember.workflow_yaml import _process_workflow_yaml as _ember_process_workflow_yaml
from skyvern.forge.sdk.ember.workflow_yaml import _repair_next_block_label_chain as _repair_next_block_label_chain
from skyvern.forge.sdk.ember.workflow_yaml import (
    dump_workflow_yaml,
    effective_completion_contract,
    inherited_header_settings,
    merge_private_workflow_settings,
    omits_input_sensitivity,
    private_workflow_settings_from_yaml,
    submitted_private_workflow_settings,
    with_workflow_yaml_title,
)
from skyvern.forge.sdk.forge_log import _generated_log_value, exception_log_fields
from skyvern.forge.sdk.routes.agent_protocol import (
    _flatten_workflow_run_timeline,
    _read_workflow_and_run,
    client_visible_workflow,
    create_workflow,
)
from skyvern.forge.sdk.routes.browser_profiles import (
    _hard_delete_created_profile_after_store_failure,
    create_profile_from_running_session,
)
from skyvern.forge.sdk.routes.credentials import delete_organization_credential, vault_login_sites
from skyvern.forge.sdk.routes.routers import base_router
from skyvern.forge.sdk.schemas.credentials import (
    CreateCredentialRequest,
    Credential,
    CredentialType,
    NonEmptyPasswordCredential,
    PasswordCredential,
)
from skyvern.forge.sdk.schemas.ember import (
    EMBER_PRIVATE_SETTINGS_KEY,
    EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY,
    EMBER_PROPOSAL_INTERNAL_KEY_PREFIX,
    EMBER_PROPOSAL_METADATA_KEY,
    EMBER_PROPOSAL_TESTED_BLOCK_FINGERPRINTS_KEY,
    EMBER_PROPOSAL_UNVALIDATED_KEY,
    EMBER_PROPOSAL_YAML_KEY,
    MAX_ATTACHED_FILES_PER_MESSAGE,
    MAX_STEER_MESSAGES_PER_TURN,
    TURN_OPENER_SENDERS,
    EmberApplyProposedWorkflowRequest,
    EmberAttachedFile,
    EmberAudioUploadResponse,
    EmberBrowserAblationResponseUpdate,
    EmberCancelRequest,
    EmberCancelSource,
    EmberChat,
    EmberChatHistoryMessage,
    EmberChatHistoryResponse,
    EmberChatMessage,
    EmberChatRequest,
    EmberChatSender,
    EmberChatSummary,
    EmberClearProposedWorkflowRequest,
    EmberCredentialDeletionRequest,
    EmberCredentialGenerateRequest,
    EmberCredentialGenerateResult,
    EmberCredentialResponseRequest,
    EmberCredentialResponseResult,
    EmberDemonstrationActiveResult,
    EmberDemonstrationControlRequest,
    EmberDemonstrationControlResult,
    EmberDemonstrationInsertion,
    EmberDemonstrationRecordRequest,
    EmberDisableAutoAcceptRequest,
    EmberFailureKind,
    EmberGoalSuggestionRequest,
    EmberGoalSuggestionResponse,
    EmberInFlightTurn,
    EmberMessageFeedbackRequest,
    EmberMessageFeedbackResponse,
    EmberPendingTurn,
    EmberProcessingUpdate,
    EmberProposalMetadata,
    EmberProposalRunFacts,
    EmberQuestionResponseRequest,
    EmberSteerMessage,
    EmberSteerRequest,
    EmberStreamErrorUpdate,
    EmberStreamMessageType,
    EmberStreamResponseUpdate,
    EmberTurnControl,
    EmberVideoEvidenceArtifact,
    EmberWorkflowCopyRequest,
    WorkflowYAMLConversionRequest,
    WorkflowYAMLConversionResponse,
    client_visible_proposed_workflow,
    ember_proposal_metadata,
)
from skyvern.forge.sdk.schemas.ember_turn_outcome import (
    EmberRequestBrowserAllocations,
    EmberRunningBrowserSelection,
    PersistedEmberComposerMode,
    ResponseKind,
    TurnOutcome,
)
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.services.credential.credential_creation_service import (
    prepare_credential_create,
    store_new_credential,
)
from skyvern.forge.sdk.services.credential.credential_vault_service import CredentialVaultService
from skyvern.forge.sdk.services.ember_run_evidence import build_run_evidence, evidence_deadline
from skyvern.forge.sdk.services.request_principal import (
    enforce_principal_role,
    get_request_principal,
    human_user_id,
    is_interactive_human,
)
from skyvern.forge.sdk.services.route_authorization import (
    EMBER_MANAGE_ACTION,
    EMBER_UPDATE_ACTION,
    require_request_actions,
)
from skyvern.forge.sdk.streaming.user_control import mark_user_ever_controlled
from skyvern.forge.sdk.workflow.authoring_yaml import runs_in_list_order, workflow_to_authoring_yaml
from skyvern.forge.sdk.workflow.code_block_steps import derive_code_block_steps_in_yaml
from skyvern.forge.sdk.workflow.exceptions import BaseWorkflowHTTPException
from skyvern.forge.sdk.workflow.models.credential_release import normalize_extra_site_urls
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameterSensitivity
from skyvern.forge.sdk.workflow.models.workflow import Workflow
from skyvern.forge.sdk.workflow.private_settings import strip_private_workflow_settings
from skyvern.forge.sdk.workflow.runtime_secret_bridge import (
    one_time_code_handoff_id,
    publish_ember_secret_values,
)
from skyvern.forge.sdk.workflow.secret_encryption import (
    mask_workflow_for_api,
    preserve_workflow_definition_secrets,
)
from skyvern.forge.sdk.workflow.service import workflow_changed_fields
from skyvern.forge.sdk.workflow.workflow_definition_converter import convert_workflow_definition
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.workflows import (
    WorkflowDefinitionYAML,
    WorkflowRequest,
)
from skyvern.services import uploaded_file_service
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.secret_headers import merge_masked_headers
from skyvern.utils.url_validators import is_blocked_host, validate_webhook_url
from skyvern.utils.yaml_loader import safe_load_no_dates
from skyvern.webeye.browser_state import BrowserState

CHAT_HISTORY_CONTEXT_MESSAGES = 10

# Compatibility export for callers and tests that predate ownership moving to
# copilot.workflow_yaml. The legacy Ask runtime itself remains deleted.
_process_workflow_yaml = _ember_process_workflow_yaml

# Wall clock, unlike TOTAL_TIMEOUT_SECONDS: that budget excludes time parked in a
# credential pause, so a legitimately live turn can outlast it in real time.
RECONCILE_ABANDON_AFTER_SECONDS = (
    TOTAL_TIMEOUT_SECONDS + settings.EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS + EXPIRED_TURN_REPLY_SECONDS + 120
)
ALLOWED_EMBER_AUDIO_CONTENT_TYPES = {
    "audio/mp4",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/wave",
    "audio/webm",
    "audio/x-wav",
}

LOG = structlog.get_logger()
_T = TypeVar("_T")

_AUTO_ACCEPT_DEFERRED_FOR_UNFINISHED_RUN = (
    "I did not apply this change automatically because run {workflow_run_id} of the saved version has not finished "
    "yet. Accept the change when you are ready; it is saved as a new version and that run is not affected."
)
_AUTO_ACCEPT_DEFERRED_FOR_UNCHECKED_RUNS = (
    "I did not apply this change automatically because I could not check whether a run of the saved version is "
    "still waiting to start. Accept the change when you are ready; it is saved as a new version."
)
_AUTO_ACCEPT_DEFERRED_FOR_RUN_GROUP = (
    "I did not apply this change automatically because a group of account runs is still running the saved "
    "version. Accept the change when you are ready; it is saved as a new version and the running group is "
    "not affected."
)
_AUTO_ACCEPT_DEFERRED_FOR_FOLDER_ACCESS = (
    "I didn't save this automatically: it names a browser session, profile or workflow in a folder you can't run. "
    "Remove that reference, or ask someone with access to accept it."
)
_AUTO_ACCEPT_DEFERRED_FOR_UNKNOWN_REFERENCE = (
    "I didn't save this automatically: {reason} Choose a workflow or browser profile from this organization, "
    "then accept the change."
)


async def _resolve_ember_agent_handler(
    workflow_permanent_id: str,
    organization_id: str,
) -> LLMAPIHandler:
    handler = await resolve_main_ember_handler(workflow_permanent_id, organization_id)
    return handler or app.LLM_API_HANDLER


def _ember_ingress_log_fields(message: str) -> dict[str, int]:
    return {"message_length": len(message or "")}


@contextmanager
def _bind_ember_session_id(chat_id: str | EmberChat | None) -> Iterator[None]:
    # In-place mutation (not scoped()) preserves request-scoped fields the FastAPI middleware wrote.
    ctx = skyvern_context.current()
    if ctx is None or chat_id is None:
        yield
        return
    prev = ctx.copilot_session_id
    ctx.copilot_session_id = (
        _generated_log_value("copilot_session_id", chat_id.workflow_copilot_chat_id)
        if isinstance(chat_id, EmberChat)
        else chat_id
    )
    try:
        yield
    finally:
        ctx.copilot_session_id = prev


EMBER_CODE_MODE_OPT_OUT_EVENT = "copilot_code_mode_opt_out"
EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON = "copilot_recoverable_failure"
USER_CANCELLED_TERMINAL_REASON = "user_cancelled"
TEST_END_TO_END_TURN_MESSAGE = "Test this workflow end to end."
DIAGNOSE_RUN_TURN_MESSAGE = "Diagnose run {run_id} and repair the workflow."
CHECK_BACK_TURN_MESSAGE = "Check-back on run group {workflow_run_group_id}: the condition set for it was met."

# The id is interpolated into a row the transcript renders as a product utterance, so anything
# that could read as prose is refused rather than echoed.
_WORKFLOW_RUN_ID_RE = re.compile(r"\Awr_(?:[A-Za-z0-9]{1,40}|sched_[0-9a-f]{20,32}|recipe_[0-9]{1,40})\Z")

_UNUSABLE_DIAGNOSE_RUN_REFUSALS = frozenset(
    {
        RepairOriginRefusal.RUN_NOT_FOUND,
        RepairOriginRefusal.FOREIGN_ORGANIZATION,
        RepairOriginRefusal.WORKFLOW_MISMATCH,
    }
)


def _turn_opener_sender(chat_request: EmberChatRequest) -> EmberChatSender:
    if chat_request.product_action in ("diagnose_run", "check_back"):
        return EmberChatSender.PRODUCT
    return EmberChatSender.USER


def _turn_opener_message_for_persistence(
    chat_request: EmberChatRequest,
    *,
    canonical_message: str | None = None,
) -> str:
    # A product opener is a server template over a validated id, never caller prose, so it is stored final.
    if canonical_message is None or _turn_opener_sender(chat_request) == EmberChatSender.PRODUCT:
        return chat_request.message
    return canonical_message


async def _apply_diagnose_run_action(
    chat_request: EmberChatRequest,
    *,
    organization_id: str,
    workflow_permanent_id: str,
) -> None:
    """Replace the caller's prose with the server's own receipt, or refuse the action.

    The receipt is written before the first await, so no failure inside this function can reach a
    writer while the request still holds caller text under the product sender.
    """
    if chat_request.product_action != "diagnose_run":
        return
    if not chat_request.workflow_run_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="workflow_run_id is required to diagnose a run.",
        )
    if not _WORKFLOW_RUN_ID_RE.match(chat_request.workflow_run_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="workflow_run_id is not a valid run id.",
        )
    # The id is validated, so the receipt can be written now — ahead of the first await, whose
    # failure would otherwise reach the recovery writer with the caller's text still in place.
    chat_request.message = DIAGNOSE_RUN_TURN_MESSAGE.format(run_id=chat_request.workflow_run_id)
    binding = await resolve_repair_origin_binding(
        workflow_run_id=chat_request.workflow_run_id,
        organization_id=organization_id,
        workflow_permanent_id=workflow_permanent_id,
    )
    if binding.refusal in _UNUSABLE_DIAGNOSE_RUN_REFUSALS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="workflow_run_id does not name a run of this workflow.",
        )
    # Only a settled run has a packet to hydrate; without this the turn would reach the model
    # carrying nothing but the receipt.
    if not binding.finished:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="workflow_run_id names a run that is still in progress.",
        )


def _effective_ember_build_mode(
    chat_request: EmberChatRequest,
    *,
    code_mode_fallback: bool = False,
) -> EmberComposerMode | None:
    """None when the composer sent no mode: a unified turn has no mode to persist."""
    if chat_request.code_block is not None:
        return "code" if chat_request.code_block is True else "build"
    return "code" if code_mode_fallback else None


def _prior_global_llm_context(chat_messages: list[EmberChatMessage]) -> str | None:
    latest = next(
        (message.global_llm_context for message in reversed(chat_messages) if message.global_llm_context is not None),
        None,
    )
    # Credential proposals grant authority for one adjacent turn only. An
    # interrupted assistant row persists a null context, so do not scan past it
    # and revive an older proposal on the following turn.
    last_assistant_context = next(
        (message.global_llm_context for message in reversed(chat_messages) if message.turn_outcome is not None),
        None,
    )
    if last_assistant_context is None:
        return clear_proposed_credential(latest)
    return latest


def _latest_assistant_turn_outcome(chat_messages: list[EmberChatMessage]) -> TurnOutcome | None:
    for message in reversed(chat_messages):
        if message.sender == EmberChatSender.AI and message.turn_outcome is not None:
            return message.turn_outcome
    return None


def _assistant_execution_receipts(
    chat_messages: list[EmberChatMessage],
    proposal: dict[str, Any] | None,
) -> dict[str, set[str]]:
    # Each turn writes a cumulative snapshot that already retracts failed runs, so the newest one wins.
    for message in reversed(chat_messages):
        if message.sender == EmberChatSender.AI and message._narrative_payload_unreadable is True:
            # Its receipts may have retracted older ones, so an unreadable snapshot is the boundary.
            return {}
        payload = message.narrative_payload
        if message.sender == EmberChatSender.AI and isinstance(payload, dict) and "testedBlockFingerprints" in payload:
            return parse_execution_receipts(payload["testedBlockFingerprints"])
    if proposal is not None:
        return parse_execution_receipts(proposal.get(EMBER_PROPOSAL_TESTED_BLOCK_FINGERPRINTS_KEY))
    return {}


def _turn_receipts(agent_result: AgentResult | None, ctx_sink: Sequence[EmberContext]) -> dict[str, set[str]] | None:
    # None means the agent never built a context, so this turn changed no receipts.
    if agent_result is not None:
        return agent_result.executed_block_fingerprints
    if ctx_sink:
        return ctx_sink[0].executed_block_fingerprints
    return None


def _should_emit_ember_code_mode_opt_out(
    *,
    prior_turn_outcome: TurnOutcome | None,
    to_mode: EmberComposerMode | None,
) -> bool:
    if prior_turn_outcome is None or to_mode is None:
        return False
    from_mode = prior_turn_outcome.copilot_effective_mode
    if from_mode is None or from_mode == to_mode:
        return False
    return from_mode == "code" and to_mode == "build"


def _reason_category_for_ember_code_mode_opt_out(
    prior_turn_outcome: TurnOutcome,
) -> str:
    if (
        prior_turn_outcome.copilot_last_code_build_failed
        or prior_turn_outcome.terminal_reason == EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON
    ):
        return "failure"
    if prior_turn_outcome.copilot_pending_capability:
        return "missing_capability"
    return "confusion"


def _capture_ember_code_mode_opt_out(
    *,
    prior_turn_outcome: TurnOutcome | None,
    to_mode: EmberComposerMode | None,
    workflow_copilot_chat_id: str,
    workflow_permanent_id: str,
    organization_id: str,
    turn_id: str | None,
) -> None:
    if prior_turn_outcome is None or not _should_emit_ember_code_mode_opt_out(
        prior_turn_outcome=prior_turn_outcome,
        to_mode=to_mode,
    ):
        return
    try:
        analytics.capture(
            EMBER_CODE_MODE_OPT_OUT_EVENT,
            data={
                "from_mode": prior_turn_outcome.copilot_effective_mode,
                "to_mode": to_mode,
                "reason_category": _reason_category_for_ember_code_mode_opt_out(prior_turn_outcome),
                "last_code_build_failed": prior_turn_outcome.copilot_last_code_build_failed,
                "pending_capability": prior_turn_outcome.copilot_pending_capability,
                "org_id": organization_id,
                "workflow_permanent_id": workflow_permanent_id,
                "workflow_copilot_chat_id": workflow_copilot_chat_id,
                "turn_id": turn_id,
                "prior_turn_id": prior_turn_outcome.copilot_turn_id,
            },
            distinct_id=workflow_copilot_chat_id,
        )
    except Exception:
        LOG.warning(
            "Failed to capture ember code mode opt-out event",
            workflow_copilot_chat_id=workflow_copilot_chat_id,
            organization_id=organization_id,
            exc_info=True,
        )


async def _resolve_ember_request_config(
    organization_id: str,
    chat_request: EmberChatRequest,
) -> EmberConfig:
    ember_config = await app.AGENT_FUNCTION.get_ember_config_for_request(
        organization_id,
        code_block_mode=chat_request.code_block,
    )
    return ember_config or EmberConfig()


async def _resolve_ember_api_key(request: Request, organization_id: str) -> str | None:
    request_key = request.headers.get("x-api-key") or await app.AGENT_FUNCTION.resolve_org_api_key(organization_id)
    return await app.AGENT_FUNCTION.resolve_ember_loopback_api_key(
        get_request_principal(), organization_id, request_key
    )


def _with_current_ember_code_mode_metadata(
    turn_outcome: TurnOutcome | None,
    *,
    effective_mode: EmberComposerMode | None,
    code_available: bool,
    turn_id: str | None,
) -> TurnOutcome | None:
    if turn_outcome is None:
        return None
    return with_ember_code_mode_metadata(
        turn_outcome,
        effective_mode=effective_mode,
        code_available=code_available,
        turn_id=turn_id,
    )


EMBER_CANCEL_TTL = timedelta(minutes=5)
# Polling cadence for the cancel-watcher sidecar. Worst-case latency from a
# user's Stop click to ``handler_task.cancel()`` is one cadence period plus
# the Redis round-trip — well under the 5-minute scenario this feature
# exists to fix, and far below any client-side timeout budget.
EMBER_CANCEL_POLL_SECONDS = 1.5


EMBER_CANCEL_KEY_PREFIX = "copilot_cancel"


def _ember_cancel_key(organization_id: str, cancel_token: str) -> str:
    return f"{EMBER_CANCEL_KEY_PREFIX}:{organization_id}:{cancel_token}"


EMBER_TURN_RUNNING_REFUSED = "Another Copilot turn is still running on this workflow, so this message was not sent."
EMBER_SUPERSEDE_REFUSED = (
    "Another member's Copilot turn is still running in this chat. Wait for it to finish, or ask an Admin to stop it."
)
EMBER_SWITCHED_OFF = (
    "Ember is off for your organization, because Ember saves your messages, its answers, and what it does on the pages."
)
DEMONSTRATIONS_SWITCHED_OFF = (
    "Recording a demonstration is off for your organization, because a recording saves what you click and type, and "
    "the pages that you're on."
)


async def _ember_control_allowed(organization_id: str, starter_user_id: str | None, control: EmberTurnControl) -> bool:
    try:
        return await app.AGENT_FUNCTION.ember_turn_control_allowed(
            get_request_principal(), organization_id, starter_user_id, control
        )
    except Exception:
        LOG.warning("Ember turn control check failed", organization_id=organization_id, control=control, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ember could not check whether you can do this. Retry shortly.",
            headers={"Retry-After": "2"},
        ) from None


async def _require_ember_turn_control(
    organization_id: str, turn: EmberPendingTurn | None, control: EmberTurnControl
) -> None:
    # Steer and credential-deletion reject an unmatched id downstream (409 or 404); so does an answer, unless the stored
    # question is already resolved, which returns that record (200) and writes nothing. Cancel accepts it, because the
    # token is the proof and an unmatched one only sets that token's stop flag.
    if turn is None:
        return
    if not await _ember_control_allowed(organization_id, turn.starter_user_id, control):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the person who started this Copilot turn, or an Admin, can stop it."
            if control == "cancel"
            else "Only the person who started this Copilot turn can respond to it.",
        )


async def _ember_turns_without_control(
    organization_id: str, chat: EmberChat | None, control: EmberTurnControl
) -> set[str]:
    """Turn ids on which the caller may not use `control`, so chat-history hides that control's fields."""
    # Fails closed (hide) on purpose, unlike _copilot_control_allowed's 503: a poll must not fail on a lookup.
    hidden: set[str] = set()
    allowed_by_starter: dict[str | None, bool] = {}
    for turn in chat.pending_turns.values() if chat else []:
        if turn.starter_user_id not in allowed_by_starter:
            try:
                allowed = await app.AGENT_FUNCTION.ember_turn_control_allowed(
                    get_request_principal(), organization_id, turn.starter_user_id, control
                )
            except Exception:
                LOG.warning("Ember turn control check failed", organization_id=organization_id, exc_info=True)
                allowed = False
            allowed_by_starter[turn.starter_user_id] = allowed
        if not allowed_by_starter[turn.starter_user_id]:
            hidden.add(turn.turn_id)
    return hidden


async def _require_demonstration_control(
    organization_id: str, demonstration: DemonstrationRecord | None, control: EmberTurnControl
) -> None:
    # A demonstration drives its starter's browser session, so it follows the same rule as a running turn.
    if demonstration is None:
        return
    if not await _ember_control_allowed(organization_id, demonstration.human_user_id, control):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the person who started this demonstration, or an Admin, can stop it."
            if control == "cancel"
            else "Only the person who started this demonstration can use it.",
        )


async def _cancel_already_requested(cache: EmberCancelSignals | None, organization_id: str, cancel_token: str) -> bool:
    if cache is None:
        return False
    try:
        return bool(await cache.get(_ember_cancel_key(organization_id, cancel_token)))
    except Exception:
        LOG.debug("Ember cancel flag read failed; treating the turn as live", exc_info=True)
        return False


async def _turns_a_new_turn_supersedes(
    cache: EmberCancelSignals | None,
    organization_id: str,
    workflow_copilot_chat_id: str,
    pending_turns: Iterable[EmberPendingTurn],
    turn_id: str,
    own_cancel_token: str | None,
) -> list[EmberPendingTurn]:
    # A turn already told to stop is skipped: its entry can outlive a dead task until reconcile claims it,
    # and an Admin Stop has to unblock the chat before then. So is one whose outcome is already saved.
    live = [
        entry
        for entry in pending_turns
        if entry.turn_id != turn_id
        and entry.cancel_token
        and entry.cancel_token != own_cancel_token
        and entry.recovering_at is None
        and not await _cancel_already_requested(cache, organization_id, entry.cancel_token)
    ]
    if not live:
        return live
    ended = await app.DATABASE.workflow_params.get_ended_ember_turn_ids(
        organization_id, workflow_copilot_chat_id, [entry.turn_id for entry in live]
    )
    return [entry for entry in live if entry.turn_id not in ended]


def _cancelled_tokens(
    cache: EmberCancelSignals | None, organization_id: str
) -> Callable[[list[str]], Awaitable[set[str]]]:
    async def cancelled(tokens: list[str]) -> set[str]:
        return {token for token in tokens if await _cancel_already_requested(cache, organization_id, token)}

    return cancelled


async def _require_control_of_superseded_turns(organization_id: str, turns: list[EmberPendingTurn]) -> None:
    # Starting a turn stops these, so the caller needs the right to stop each one.
    for turn in turns:
        if not await _ember_control_allowed(organization_id, turn.starter_user_id, "cancel"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=EMBER_SUPERSEDE_REFUSED)


def _pending_turn_with_cancel_token(chat: EmberChat, cancel_token: str) -> EmberPendingTurn | None:
    return next((turn for turn in chat.pending_turns.values() if turn.cancel_token == cancel_token), None)


def _pending_turn_with_question(chat: EmberChat, interaction_id: str) -> EmberPendingTurn | None:
    return next(
        (
            turn
            for turn in chat.pending_turns.values()
            if any(item.interaction_id == interaction_id for item in turn.question_interactions)
        ),
        None,
    )


def _ember_idempotency_digest(
    organization_id: str,
    workflow_copilot_chat_id: str,
    idempotency_key: str | None,
) -> str | None:
    if not idempotency_key:
        return None
    scoped_value = f"{organization_id}\0{workflow_copilot_chat_id}\0{idempotency_key}".encode()
    return keyed_digest(SigningScope.api_only, scoped_value)


def _coerce_cancel_source(flag: str | bytes | None) -> EmberCancelSource | None:
    """Read the cancel source out of the flag value the cancel route wrote.

    Rows written before the source existed hold ``"1"``, which names no gesture.
    """
    if isinstance(flag, bytes):
        flag = flag.decode(errors="replace")
    if flag in get_args(EmberCancelSource):
        return cast(EmberCancelSource, flag)
    return None


async def _watch_for_cancel(
    cache: EmberCancelSignals,
    organization_id: str,
    cancel_token: str,
    handler_task: asyncio.Task,
    observed: list[bool],
    observed_source: list[EmberCancelSource | None] | None = None,
) -> None:
    """Cancel ``handler_task`` when the matching Redis flag flips truthy.

    Sets ``observed[0] = True`` before issuing the cancel so the handler's
    ``except CancelledError`` block can tell a user cancel apart from
    server shutdown — only the user path writes a stop-report row.
    """
    key = _ember_cancel_key(organization_id, cancel_token)
    while not handler_task.done():
        await asyncio.sleep(EMBER_CANCEL_POLL_SECONDS)
        try:
            flag = await cache.get(key)
        except Exception:
            LOG.debug("Ember cancel-watcher get failed; will retry", exc_info=True)
            continue
        if flag:
            source = _coerce_cancel_source(flag)
            LOG.info(
                "Ember cancel signal observed; cancelling handler task",
                cancel_token=cancel_token,
                organization_id=organization_id,
                cancel_source=source,
            )
            observed[0] = True
            if observed_source is not None:
                observed_source[0] = source
            handler_task.cancel()
            return


async def _stop_older_live_turns(
    cache: EmberCancelSignals,
    organization_id: str,
    chat: EmberChat,
    turn_id: str,
    superseded_turns: list[EmberPendingTurn],
) -> None:
    for entry in superseded_turns:
        if not entry.cancel_token:
            continue
        key = _ember_cancel_key(organization_id, entry.cancel_token)
        with contained_effect("ember older-turn stop", workflow_copilot_chat_id=chat.workflow_copilot_chat_id):
            # A Stop click may already have written its gesture; keep it.
            if not await cache.get(key):
                await cache.set(key, "superseded", ex=EMBER_CANCEL_TTL)
                LOG.info(
                    "ember_turn_superseded",
                    workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                    turn_id=turn_id,
                    superseded_turn_id=entry.turn_id,
                )


RouteExit = Literal["completed", "error", "cancelled", "duplicate", "refused"]


def _ember_eval_cost_enabled(organization_id: str) -> bool:
    return settings.EMBER_EVAL_COST_ENABLED and organization_id in settings.EMBER_EVAL_COST_ORGANIZATION_IDS


def _ember_eval_cost_headers(ledger: EmberCostLedger | None) -> dict[str, str]:
    if ledger is None:
        return {}
    receipt = {"receipt_id": uuid.uuid4().hex, "llm_cost": ledger.snapshot()}
    value = json.dumps(receipt, separators=(",", ":"))
    return {"X-Ember-Eval-LLM-Cost": value, "X-Copilot-Eval-LLM-Cost": value}


class _FirstEventTimingStream:
    def __init__(self, stream: EventSourceStream, started_at: float, *, include_eval_cost: bool = False) -> None:
        self._stream = stream
        self._started_at = started_at
        self._include_eval_cost = include_eval_cost
        self.first_event_seconds: float | None = None

    async def send(self, data: Any) -> bool:
        if isinstance(data, EmberStreamResponseUpdate):
            overrides = current_eval_llm_overrides()
            data = data.model_copy(
                update={
                    "eval_llm_config_overrides": dict(overrides.config_keys) if overrides else None,
                    "eval_llm_config_overrides_sha256": overrides.sha256 if overrides else None,
                    "llm_cost": current_ember_cost() if self._include_eval_cost else None,
                }
            )
        is_status_ack = isinstance(data, EmberProcessingUpdate) and data.status in {
            "Processing...",
            "Thinking...",
        }
        if self.first_event_seconds is None and not is_status_ack:
            self.first_event_seconds = time.monotonic() - self._started_at
        return await self._stream.send(data)

    async def is_disconnected(self) -> bool:
        return await self._stream.is_disconnected()

    async def close(self) -> None:
        await self._stream.close()


async def _ensure_terminal_frame(
    stream: EventSourceStream,
    already_emitted: bool,
    turn_id: str | None = None,
    organization_id: str | None = None,
    workflow_permanent_id: str | None = None,
    workflow_copilot_chat_id: str | None = None,
) -> None:
    """Emit a fallback ERROR frame if the turn hasn't sent a terminal one.

    Shielded so cancellation on the outer scope doesn't abort the send;
    swallows BaseException so a failed cleanup never masks the original.
    """
    if already_emitted:
        return
    LOG.warning(
        "Ember turn ended without terminal frame",
        organization_id=organization_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_copilot_chat_id=workflow_copilot_chat_id,
        turn_id=turn_id,
    )
    try:
        await asyncio.shield(
            stream.send(
                EmberStreamErrorUpdate(
                    type=EmberStreamMessageType.ERROR,
                    error="The assistant didn't finish this turn. Please try again.",
                    failure_kind="server",
                    turn_id=turn_id,
                    narrative_summary=None,
                )
            )
        )
    except BaseException:
        LOG.debug(
            "Ember fallback terminal frame send failed",
            organization_id=organization_id,
            workflow_permanent_id=workflow_permanent_id,
            workflow_copilot_chat_id=workflow_copilot_chat_id,
            turn_id=turn_id,
            exc_info=True,
        )


_KNOWN_PROPOSAL_DISPOSITIONS: frozenset[str] = frozenset(get_args(ProposalDisposition))


def _proposal_disposition(agent_result: AgentResult | None) -> ProposalDisposition:
    if agent_result is None:
        return "no_proposal"
    disposition = agent_result.proposal_disposition
    # ``_make_agent_result`` forwards untyped kwargs, so an out-of-vocabulary value can reach here;
    # downstream copy indexes this hard, and the review-gated fallback never grants an auto-apply.
    if disposition in _KNOWN_PROPOSAL_DISPOSITIONS:
        return disposition
    return "no_proposal" if agent_result.updated_workflow is None else "review_untested"


def _preserved_draft_disposition(
    agent_result: AgentResult | None = None, *, draft_present: bool
) -> ProposalDisposition | None:
    """The disposition naming the draft awaiting the user, or None when none is. Only a draft this
    turn authored may borrow this turn's disposition; one carried over from an earlier turn is named
    without it, since this turn's disposition says nothing about how that draft was reached."""
    if not draft_present:
        return None
    turn_authored_the_draft = agent_result is not None and agent_result.updated_workflow is not None
    return _proposal_disposition(agent_result) if turn_authored_the_draft else "no_proposal"


def _effective_auto_accept(auto_accept: bool | None, agent_result: AgentResult | None) -> bool:
    """Only auto-applicable proposals may honor an explicit ``auto_accept=True``; a verified build
    never commits on the user's behalf, it lands as a pending proposal for the review gate. A
    recorded build-test failure downgrades the disposition before the result reaches this gate."""
    if agent_result is None or agent_result.cancelled is True or agent_result.run_card_saved_workflow is not None:
        return False
    if agent_result.updated_workflow is None and not agent_result.has_staged_proposal:
        return False
    if _proposal_disposition(agent_result) != "auto_applicable":
        return False
    return auto_accept is True


def _rollback_target(original_workflow: Workflow | None, agent_result: AgentResult | None) -> Workflow | None:
    if agent_result is not None and agent_result.run_card_saved_workflow is not None:
        return agent_result.run_card_saved_workflow
    return original_workflow


def _should_restore_persisted_workflow(auto_accept: bool | None, agent_result: AgentResult | None) -> bool:
    """Restore when a mid-turn canonical write isn't covered by an accepted proposal."""
    if agent_result is None:
        return False
    if not (agent_result.workflow_was_persisted or agent_result.canonical_was_persisted_due_to_param_change):
        return False
    if agent_result.updated_workflow is None:
        return True
    return not _effective_auto_accept(auto_accept, agent_result)


def _should_commit_staged_workflow(auto_accept: bool | None, agent_result: AgentResult | None) -> bool:
    """Auto-accept commits the final staged workflow even after a mid-turn degraded
    write: a later blocks-only edit stages without persisting, so only this terminal
    commit reconciles canonical with the proposal the user sees."""
    if agent_result is None or not _effective_auto_accept(auto_accept, agent_result):
        return False
    return agent_result.has_staged_proposal


def _record_recoverable_failure_span_attrs(
    failure: RecoverableFailure,
    *,
    proposal_disposition: ProposalDisposition,
) -> None:
    current_span = otel_trace.get_current_span()
    current_span.set_attribute("ember.error_recovered", True)
    current_span.set_attribute("ember.error_failure_kind", failure.failure_kind)
    current_span.set_attribute("ember.error_id", failure.internal_error_id)
    if failure.exception_type:
        current_span.set_attribute("ember.error_exception_type", failure.exception_type)
    current_span.set_attribute("ember.error_workflow_modified", failure.workflow_modified)
    current_span.set_attribute("ember.error_reply_proposal_disposition", proposal_disposition)


def _http_exception_failure_kind(exc: HTTPException) -> EmberFailureKind | None:
    """A 5xx is ours (the LLM returned nothing usable, or the route broke); a 4xx is a real refusal
    the caller should see reflected as the product's own answer."""
    return "server" if exc.status_code >= 500 else None


def _make_error_narrative_payload(turn_id: str | None, turn_index: int | None, message: str) -> TurnNarrativePayload:
    return {
        "turnId": turn_id,
        "turnIndex": turn_index if turn_index is not None else 0,
        "designStarted": False,
        "designEnded": True,
        "draft": None,
        "blocks": [],
        "terminal": "error",
        "terminalMessage": message,
        "narrativeSummary": message,
        "priorBlockCount": None,
        "designActivity": [],
        "startedAt": None,
        "endedAt": None,
    }


def _with_terminal_narrative_metadata(
    narrative_payload: TurnNarrativePayload | None,
    *,
    cancelled: bool,
    proposal_disposition: ProposalDisposition,
) -> TurnNarrativePayload | None:
    if narrative_payload is None:
        return None
    return {
        **narrative_payload,
        "cancelled": cancelled,
        "proposalDisposition": proposal_disposition,
    }


def _build_recoverable_route_agent_result(
    error: BaseException,
    *,
    workflow_modified: bool,
    clear_proposed_workflow: bool,
    authoring_barred: bool = False,
    global_llm_context: str | None,
    turn_id: str | None = None,
    turn_index: int | None = None,
    prior_turn_outcome: TurnOutcome | None = None,
    executed_block_fingerprints: dict[str, set[str]] | None = None,
) -> tuple[AgentResult, RecoverableFailure]:
    failure = build_recoverable_failure(error, workflow_modified=workflow_modified)
    user_response = format_recoverable_failure_reply(failure)
    connected_account_choices = prior_turn_outcome.connected_account_choices if prior_turn_outcome is not None else None
    narrative_payload = _make_error_narrative_payload(turn_id, turn_index, user_response)
    if connected_account_choices:
        narrative_payload["connectedAccountChoices"] = [
            choice.model_dump(mode="json") for choice in connected_account_choices
        ]
    if executed_block_fingerprints is not None:
        narrative_payload["testedBlockFingerprints"] = serialize_execution_receipts(executed_block_fingerprints)
    agent_result = AgentResult(
        user_response=user_response,
        updated_workflow=None,
        global_llm_context=clear_proposed_credential(merge_failure_into_context(global_llm_context, failure)),
        workflow_was_persisted=False,
        proposal_disposition="no_proposal",
        clear_proposed_workflow=clear_proposed_workflow and not authoring_barred,
        authoring_barred=authoring_barred,
        turn_id=turn_id,
        narrative_payload=narrative_payload,
        executed_block_fingerprints=executed_block_fingerprints or {},
        turn_outcome=build_minimal_turn_outcome(
            user_response,
            response_kind=ResponseKind.RECOVER,
            reason_code=failure.failure_kind,
            terminal_reason=EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON,
        ).model_copy(update=carried_account_choice_fields(prior_turn_outcome)),
    )
    _record_recoverable_failure_span_attrs(failure, proposal_disposition="no_proposal")
    return agent_result, failure


async def _clear_proposed_workflow(chat: Any) -> None:
    metadata = ember_proposal_metadata(chat.proposed_workflow)
    if metadata is not None or (
        isinstance(chat.proposed_workflow, dict) and EMBER_PROPOSAL_METADATA_KEY in chat.proposed_workflow
    ):
        try:
            await app.DATABASE.workflow_params.clear_ember_candidate(
                organization_id=chat.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                expected_owner_turn_id=metadata.owner_turn_id if metadata is not None else None,
                expected_revision=metadata.revision if metadata is not None else None,
            )
        except EmberProposalConflictError:
            # The row moved on: whatever holds it now is newer than the proposal being cleared,
            # and clearing is not worth failing the turn the user is waiting on.
            LOG.info(
                "ember_candidate_clear_conflict",
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            )
            return
    else:
        try:
            await app.DATABASE.workflow_params.update_ember_chat(
                organization_id=chat.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                proposed_workflow=None,
            )
        except EmberProposalConflictError:
            # The branch above was chosen from an in-memory read; the row gained an owned
            # candidate since, and that candidate is newer than the one being cleared.
            LOG.info(
                "ember_candidate_clear_conflict",
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                branch="untyped",
            )
            return
    # Keep the in-memory chat in sync — a same-turn recovery retry reads
    # chat.proposed_workflow again and must not see the pre-write value.
    chat.proposed_workflow = None


def _build_proposed_workflow_data(updated_workflow: Workflow, agent_result: AgentResult) -> dict[str, Any]:
    proposed_data = dict(updated_workflow.model_dump(mode="json"))
    private_settings = submitted_private_workflow_settings(
        agent_result.private_workflow_settings, private_workflow_settings_from_yaml(agent_result.workflow_yaml)
    )
    private_settings.update(
        {
            key: value
            for key, value in agent_result.private_workflow_settings.items()
            if key in ("extra_http_headers", "cdp_connect_headers")
        }
    )
    strip_private_workflow_settings(proposed_data)
    proposed_data.pop("extra_http_headers", None)
    proposed_data.pop("cdp_connect_headers", None)
    proposed_data.pop("proxy_location", None)
    proposed_data.update(private_settings)
    if private_settings:
        proposed_data[EMBER_PRIVATE_SETTINGS_KEY] = private_settings
    if agent_result.workflow_yaml:
        proposed_data[EMBER_PROPOSAL_YAML_KEY] = strip_ember_yaml_headers(
            with_workflow_yaml_title(agent_result.workflow_yaml, updated_workflow.title)
        )
    code_artifact_metadata = getattr(agent_result, "code_artifact_metadata", None)
    if code_artifact_metadata:
        proposed_data[EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY] = code_artifact_metadata
    if _proposal_disposition(agent_result) == "review_untested":
        proposed_data[EMBER_PROPOSAL_UNVALIDATED_KEY] = True
    proposed_data[EMBER_PROPOSAL_TESTED_BLOCK_FINGERPRINTS_KEY] = serialize_execution_receipts(
        agent_result.executed_block_fingerprints
    )
    return proposed_data


def _input_sensitivities(proposal: dict[str, Any]) -> dict[str, Any]:
    parameters = (proposal.get("workflow_definition") or {}).get("parameters") or []
    return {
        parameter["key"]: parameter.get("sensitivity", WorkflowParameterSensitivity.PERMISSIVE)
        for parameter in parameters
    }


def _inherited_settings(proposal: dict[str, Any]) -> dict[str, Any]:
    return {
        name: proposal.get(name, Workflow.model_fields[name].default) for name in INHERITED_WORKFLOW_SETTINGS_FIELDS
    }


def _offers_stored_draft(
    stored: object, stored_yaml: str | None, offered: dict[str, Any], answered_yaml: str | None
) -> bool:
    return (
        isinstance(stored, dict)
        and (
            stored_yaml == offered.get(EMBER_PROPOSAL_YAML_KEY)
            # A rename saved since publication re-titles a turn that answered with the stored bytes;
            # Accept resolves the rename.
            or (stored_yaml is not None and stored_yaml == strip_ember_yaml_headers(answered_yaml))
        )
        and private_workflow_settings_from_proposal(stored) == private_workflow_settings_from_proposal(offered)
        # The YAML can leave a sensitivity or a setting out, so equal bytes can still offer a different one.
        and _input_sensitivities(stored) == _input_sensitivities(offered)
        and _inherited_settings(stored) == _inherited_settings(offered)
    )


def _client_visible_proposal(proposal: dict[str, Any], stored: Workflow | None) -> dict[str, Any]:
    submitted = private_workflow_settings_from_proposal(proposal)
    private_settings = submitted_private_workflow_settings(stored.model_dump(mode="json")) if stored else {}
    private_settings.update(
        merge_private_workflow_settings(
            submitted,
            inherited_settings=inherited_header_settings(stored) if stored else None,
        )
    )
    for name in ("extra_http_headers", "cdp_connect_headers"):
        if name in submitted and submitted[name] is None:
            private_settings[name] = {}
    visible = {**proposal, **private_settings}
    workflow_yaml, definition = proposal.get(EMBER_PROPOSAL_YAML_KEY), proposal.get("workflow_definition")
    if workflow_yaml and isinstance(definition, dict):
        visible["workflow_definition"] = {
            **definition,
            "completion_contract": effective_completion_contract(workflow_yaml, stored),
        }
    return client_visible_proposed_workflow(visible)


async def _client_visible_updated_workflow(
    updated_workflow: Workflow, agent_result: AgentResult, *, saved: Workflow | None
) -> dict[str, Any]:
    if saved is not None:
        # A draft always says version 1, and the editor's next save names the version that it holds. The latest
        # version can already be another person's, so this is the row that the turn's own save returned.
        return (await client_visible_workflow(saved)).model_dump(mode="json")
    return await _client_visible_response_proposal(
        _build_proposed_workflow_data(updated_workflow, agent_result),
        workflow_permanent_id=updated_workflow.workflow_permanent_id,
        organization_id=updated_workflow.organization_id,
    )


async def _client_visible_response_proposal(
    proposal: dict[str, Any], *, workflow_permanent_id: str, organization_id: str
) -> dict[str, Any]:
    stored = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id, organization_id=organization_id
    )
    visible = _client_visible_proposal(proposal, stored)
    return {key: value for key, value in visible.items() if not key.startswith(EMBER_PROPOSAL_INTERNAL_KEY_PREFIX)}


async def _stored_draft_of_turn(chat: EmberChat, turn_id: str) -> dict[str, Any] | None:
    current_chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=chat.organization_id,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
    )
    proposal = current_chat.proposed_workflow if current_chat is not None else None
    metadata = ember_proposal_metadata(proposal)
    return proposal if metadata is not None and metadata.owner_turn_id == turn_id else None


def _output_policy_blocked_final_response(agent_result: AgentResult) -> bool:
    diagnostics = getattr(agent_result, "output_policy_diagnostics", None)
    return isinstance(diagnostics, dict) and diagnostics.get("final_output_policy_allowed") is False


async def _proposal_ownership_is_current(chat: Any, agent_result: AgentResult) -> bool:
    """Whether the candidate this result authored is still the one the chat row holds.

    A turn that lost the candidate must not commit canonical state, so this is asked before the
    auto-accept write as well as before the proposal write.
    """
    if agent_result.proposal_owner_turn_id is None or agent_result.proposal_revision is None:
        return True
    current_chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=chat.organization_id,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
    )
    if current_chat is None:
        raise NotFoundError(f"workflow copilot chat {chat.workflow_copilot_chat_id}")
    chat.proposed_workflow = current_chat.proposed_workflow
    current_metadata = ember_proposal_metadata(current_chat.proposed_workflow)
    return (
        current_metadata is not None
        and current_metadata.owner_turn_id == agent_result.proposal_owner_turn_id
        and current_metadata.revision == agent_result.proposal_revision
    )


def _discard_superseded_proposal(agent_result: AgentResult) -> None:
    if agent_result.narrative_payload is not None:
        agent_result.narrative_payload.pop("nextStep", None)
    agent_result.updated_workflow = None
    agent_result.has_staged_proposal = False
    agent_result.proposal_disposition = "no_proposal"
    agent_result.clear_proposed_workflow = False


def _record_offered_test_proposal(
    chat_request: EmberChatRequest,
    chat: EmberChat,
    agent_result: AgentResult,
    canvas_fingerprint: str | None,
) -> None:
    outcome = agent_result.turn_outcome
    metadata = ember_proposal_metadata(chat.proposed_workflow)
    # Only the unapproved-connection blocker pauses the Test on an account; a model-asked picker is a question.
    # A recovery outcome only carries an earlier turn's picker, so it keeps that turn's token.
    if (
        chat_request.product_action != "test_end_to_end"
        or outcome is None
        or outcome.response_kind == ResponseKind.RECOVER
        or outcome.reason_code != UNAPPROVED_CONNECTION_REASON_CODE
        or not outcome.connected_account_choices
        or metadata is None
        or _proposal_disposition(agent_result) == "no_proposal"
        or (metadata.owner_turn_id, metadata.revision)
        != (agent_result.proposal_owner_turn_id, agent_result.proposal_revision)
    ):
        return
    agent_result.turn_outcome = outcome.model_copy(
        update={
            "test_proposal_owner_turn_id": metadata.owner_turn_id,
            "test_proposal_revision": metadata.revision,
            "test_proposal_workflow_run_id": metadata.workflow_run_id,
            "test_proposal_canvas_fingerprint": canvas_fingerprint,
            "test_proposal_click_approver": _test_click_approver(chat_request),
        }
    )


def _retitle_new_revision(
    proposed_workflow_data: dict[str, Any], updated_workflow: Workflow, agent_result: AgentResult, title: str
) -> None:
    if title == updated_workflow.title:
        return
    proposed_workflow_data["title"] = title
    stored_yaml = proposed_workflow_data.get(EMBER_PROPOSAL_YAML_KEY)
    if isinstance(stored_yaml, str):
        proposed_workflow_data[EMBER_PROPOSAL_YAML_KEY] = strip_ember_yaml_headers(
            with_workflow_yaml_title(stored_yaml, title)
        )
    updated_workflow.title = title
    if isinstance(agent_result.workflow_yaml, str):
        agent_result.workflow_yaml = with_workflow_yaml_title(agent_result.workflow_yaml, title)


async def _persist_proposed_workflow_state(
    chat: Any,
    agent_result: AgentResult,
    restored: bool,
    keep_pending_proposal: bool = False,
    opening_workflow_title: str | None = None,
) -> None:
    updated_workflow = agent_result.updated_workflow
    if agent_result.proposal_adopted or not await _proposal_ownership_is_current(chat, agent_result):
        _discard_superseded_proposal(agent_result)
        return
    auto_accept_effective = _effective_auto_accept(chat.auto_accept, agent_result)
    if not auto_accept_effective and updated_workflow:
        proposed_workflow_data = _build_proposed_workflow_data(updated_workflow, agent_result)
        if agent_result.proposal_owner_turn_id is not None and agent_result.proposal_revision is not None:
            stored_metadata = ember_proposal_metadata(chat.proposed_workflow)
            stored_yaml = (
                chat.proposed_workflow.get(EMBER_PROPOSAL_YAML_KEY)
                if isinstance(chat.proposed_workflow, dict)
                else None
            )
            same_bytes = _offers_stored_draft(
                chat.proposed_workflow, stored_yaml, proposed_workflow_data, agent_result.workflow_yaml
            )
            if same_bytes:
                # Same candidate: keep the bytes publication stored and overlay only this turn's
                # markers. Those bytes carry the resolved title and Accept reparses them as they are.
                proposed_workflow_data = {
                    **chat.proposed_workflow,
                    **{
                        key: value
                        for key, value in proposed_workflow_data.items()
                        if key.startswith(EMBER_PROPOSAL_INTERNAL_KEY_PREFIX) and key != EMBER_PROPOSAL_YAML_KEY
                    },
                }
                if _proposal_disposition(agent_result) != "review_untested":
                    # The marker is only ever added, so a candidate published untested and since
                    # tested would keep claiming otherwise — and the auto-accept cleanup deletes
                    # whatever still carries it.
                    proposed_workflow_data.pop(EMBER_PROPOSAL_UNVALIDATED_KEY, None)
            try:
                if same_bytes or stored_metadata is None:
                    updated_chat = await app.DATABASE.workflow_params.enrich_ember_candidate(
                        organization_id=chat.organization_id,
                        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                        proposal=proposed_workflow_data,
                        expected_owner_turn_id=agent_result.proposal_owner_turn_id,
                        expected_revision=agent_result.proposal_revision,
                        disposition=_proposal_disposition(agent_result),
                    )
                else:
                    # The turn's end writes each code block's outline into the YAML. That draft still runs the
                    # same, so it keeps its test run.
                    only_outlines_added = stored_yaml is not None and _offers_stored_draft(
                        chat.proposed_workflow,
                        derive_code_block_steps_in_yaml(stored_yaml),
                        proposed_workflow_data,
                        agent_result.workflow_yaml,
                    )
                    # The turn's answer is a different workflow — a salvaged last-good shape after a
                    # later edit failed. That is a new candidate, not a marker update, so it takes a
                    # revision of its own; enriching would be refused for changing the bytes and
                    # would leave the failed draft durable behind the card.
                    _retitle_new_revision(
                        proposed_workflow_data,
                        updated_workflow,
                        agent_result,
                        resolve_revision_title(
                            updated_workflow.title,
                            canonical_title=None,
                            opening_title=opening_workflow_title,
                            canvas_rename=agent_result.proposal_canvas_rename,
                        ),
                    )
                    updated_chat = await app.DATABASE.workflow_params.publish_ember_candidate(
                        organization_id=chat.organization_id,
                        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                        proposal=proposed_workflow_data,
                        owner_turn_id=agent_result.proposal_owner_turn_id,
                        canonical_fingerprint=stored_metadata.canonical_fingerprint,
                        canonical_title=stored_metadata.canonical_title,
                        disposition=_proposal_disposition(agent_result),
                        expected_owner_turn_id=agent_result.proposal_owner_turn_id,
                        expected_revision=agent_result.proposal_revision,
                        keep_workflow_run=only_outlines_added,
                    )
                    republished = ember_proposal_metadata(updated_chat.proposed_workflow)
                    if republished is not None:
                        # The terminal frame carries this token, so it has to name the revision the
                        # user is about to act on.
                        agent_result.proposal_revision = republished.revision
            except EmberProposalConflictError:
                # Losing this race means the stored candidate is already someone else's and is
                # already correct. The turn gives up its claim and still delivers its reply.
                LOG.info(
                    "ember_candidate_enrich_conflict",
                    workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                    proposal_owner_turn_id=agent_result.proposal_owner_turn_id,
                    proposal_revision=agent_result.proposal_revision,
                )
                _discard_superseded_proposal(agent_result)
                return
            stored_proposal = updated_chat.proposed_workflow
            if stored_proposal is not None:
                proposed_workflow_data = stored_proposal
        else:
            try:
                canonical = await app.DATABASE.workflows.get_workflow_by_permanent_id(
                    workflow_permanent_id=chat.workflow_permanent_id,
                    organization_id=chat.organization_id,
                )
                if canonical is None:
                    LOG.warning(
                        "ember_candidate_publication_skipped_missing_canonical_workflow",
                        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                        workflow_permanent_id=chat.workflow_permanent_id,
                    )
                    _discard_superseded_proposal(agent_result)
                    notice = "This draft was not saved because the workflow no longer exists."
                    agent_result.user_response = (
                        f"{agent_result.user_response.rstrip()}\n\n{notice}"
                        if agent_result.user_response.strip()
                        else notice
                    )
                    agent_result.narrative_summary = agent_result.user_response
                    if agent_result.narrative_payload is not None:
                        agent_result.narrative_payload = {
                            **agent_result.narrative_payload,
                            "terminalMessage": agent_result.user_response,
                            "narrativeSummary": agent_result.user_response,
                        }
                    return
                _retitle_new_revision(
                    proposed_workflow_data,
                    updated_workflow,
                    agent_result,
                    resolve_revision_title(
                        updated_workflow.title,
                        canonical_title=canonical.title,
                        opening_title=opening_workflow_title,
                        canvas_rename=agent_result.proposal_canvas_rename,
                    ),
                )
                updated_chat = await app.DATABASE.workflow_params.publish_ember_candidate(
                    organization_id=chat.organization_id,
                    workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                    proposal=proposed_workflow_data,
                    owner_turn_id=agent_result.turn_id or uuid.uuid4().hex,
                    canonical_fingerprint=proposal_workflow_fingerprint(canonical),
                    canonical_title=canonical.title,
                    disposition=_proposal_disposition(agent_result),
                    expected_owner_turn_id=None,
                    expected_revision=None,
                )
            except EmberProposalConflictError:
                LOG.info(
                    "ember_candidate_publication_conflict",
                    workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                )
                _discard_superseded_proposal(agent_result)
                return
            published_proposal = updated_chat.proposed_workflow
            if published_proposal is None:
                raise RuntimeError("Candidate publication returned no proposal")
            metadata = ember_proposal_metadata(published_proposal)
            if metadata is None:
                raise RuntimeError("Candidate publication returned no ownership token")
            agent_result.proposal_owner_turn_id = metadata.owner_turn_id
            agent_result.proposal_revision = metadata.revision
            agent_result.proposal_workflow_run_id = metadata.workflow_run_id
            proposed_workflow_data = published_proposal
        # Keep the in-memory chat in sync — a same-turn recovery retry reads
        # chat.proposed_workflow again and must not see the pre-write value.
        chat.proposed_workflow = proposed_workflow_data
    elif chat.proposed_workflow is not None and (
        (restored and not keep_pending_proposal)
        or agent_result.clear_proposed_workflow
        or _should_commit_staged_workflow(chat.auto_accept, agent_result)
    ):
        # Null any persisted proposed_workflow the assistant just invalidated
        # so a reload does not resurrect a stale Accept/Reject card. Runs
        # under both auto_accept values — a stale proposal can survive an
        # auto-accept toggle. The staged-commit clause always wins over
        # keep_pending_proposal: this turn's own auto-accept commit already
        # overwrote canonical, so an earlier pending proposal is now stale
        # regardless of the client's preservation request.
        await _clear_proposed_workflow(chat)
    elif (
        # This intentionally checks the raw setting, not
        # ``auto_accept_effective``: no-proposal OutputPolicy blocks are not
        # auto-applicable, but ordinary auto-accept turns still need to clear a
        # stale unvalidated card once no UI renders a review panel for it.
        # keep_pending_proposal still wins: auto_accept doesn't cover
        # review_untested/review_tested, so a gate-worthy card can coexist
        # with auto_accept=True and must survive the same as any other bypass.
        chat.auto_accept is True
        and not keep_pending_proposal
        and chat.proposed_workflow is not None
        and chat.proposed_workflow.get(EMBER_PROPOSAL_UNVALIDATED_KEY) is True
        and not _output_policy_blocked_final_response(agent_result)
        and not agent_result.authoring_barred
    ):
        # The leftover unvalidated proposal is no longer attached to the chat
        # tail; clear it so reload doesn't resurrect a stale Accept/Reject card.
        await _clear_proposed_workflow(chat)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _assistant_row_for_turn(chat: EmberChat, turn_id: str) -> EmberChatMessage | None:
    # Reads the whole chat to find one turn's row, on every finalize. Fine at current per-chat message
    # counts; if histories grow, index turn_outcome->>'copilot_turn_id' and query for it directly.
    messages = await app.DATABASE.workflow_params.get_ember_chat_messages(
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
    )
    return next(
        (
            message
            for message in messages
            if message.sender == EmberChatSender.AI
            and message.turn_outcome is not None
            and message.turn_outcome.copilot_turn_id == turn_id
        ),
        None,
    )


async def _assistant_row_exists_for_turn(chat: EmberChat, turn_id: str) -> bool:
    return await _assistant_row_for_turn(chat, turn_id) is not None


def _is_interrupted_recovery_row(message: EmberChatMessage) -> bool:
    return message.turn_outcome is not None and message.turn_outcome.terminal_reason == INTERRUPTED_TERMINAL_REASON


async def _claim_turn_finalisation(chat: EmberChat, turn_id: str) -> bool:
    """Whether the live turn still owns its post-agent writes; False once reconcile has claimed it."""
    claim = await app.DATABASE.workflow_params.claim_pending_ember_turn_for_finalisation(
        organization_id=chat.organization_id,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        turn_id=turn_id,
    )
    if claim == "reconciling":
        return False
    if claim == "claimed":
        return True
    # Reconcile drops the marker only after writing its interrupted row, so a missing marker
    # beside that row means reconcile already finished this turn.
    existing = await _assistant_row_for_turn(chat, turn_id)
    return existing is None or not _is_interrupted_recovery_row(existing)


async def _clear_pending_turn(chat: EmberChat, turn_id: str) -> None:
    # A failed clear is self-healing: the reconcile pass sees the turn already
    # answered, skips recovery and retries the clear.
    with contextlib.suppress(Exception):
        await app.DATABASE.workflow_params.clear_pending_ember_turn(
            organization_id=chat.organization_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            turn_id=turn_id,
        )


async def _persist_turn_messages(
    *,
    chat: EmberChat,
    turn_id: str | None,
    user_message: str,
    audio_artifact_id: str | None,
    user_row_already_persisted: bool,
    assistant_content: str,
    global_llm_context: str | None,
    turn_outcome: TurnOutcome | None,
    narrative_payload: TurnNarrativePayload | None,
    sender: EmberChatSender,
    attached_files: list[EmberAttachedFile] | None = None,
    request_cancel_token: str | None = None,
) -> EmberChatMessage | None:
    """The only writer of a copilot turn's chat rows; idempotent per ``turn_id``.

    Returns None when the assistant row for this turn already exists, and always
    drops the turn's pending marker last so a crash mid-write stays recoverable.
    """
    if turn_id is not None and turn_outcome is not None and not turn_outcome.copilot_turn_id:
        turn_outcome = with_turn_id(turn_outcome, turn_id)

    pending_user_message_id: str | None = None
    if turn_id is not None:
        stored_chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
            chat.organization_id, chat.workflow_copilot_chat_id
        )
        if isinstance(stored_chat, EmberChat):
            pending = stored_chat.pending_turns.get(turn_id)
            if pending is not None:
                pending_user_message_id = pending.user_message_id
                request_cancel_token = pending.cancel_token or request_cancel_token
                if turn_outcome is not None and pending.request_browser_allocations is not None:
                    turn_outcome = turn_outcome.model_copy(
                        update={"request_browser_allocations": pending.request_browser_allocations}
                    )
                if pending.question_interactions:
                    if narrative_payload is None:
                        narrative_payload = _make_error_narrative_payload(turn_id, None, assistant_content)
                    await recover_account_group_links(
                        chat.organization_id, chat.workflow_copilot_chat_id, pending.question_interactions
                    )
                    # A card whose cleanup timed out still awaits an answer the ended turn can never take, so it is
                    # saved interrupted; every chat reader gets the saved message, so it never holds skill text.
                    narrative_payload["questionInteractions"] = [
                        (
                            item.model_copy(update={"status": "interrupted"}) if item.awaiting_answer else item
                        ).model_dump(mode="json", exclude={"skill_write_review": {"skill_md"}})
                        for item in pending.question_interactions
                    ]
                delivered_steers = [
                    item.model_dump(mode="json") for item in pending.steer_messages if item.delivered_at is not None
                ]
                if delivered_steers:
                    if narrative_payload is None:
                        narrative_payload = _make_error_narrative_payload(turn_id, None, assistant_content)
                    narrative_payload["steerMessages"] = delivered_steers

    if turn_outcome is not None:
        turn_outcome = turn_outcome.model_copy(
            update={
                **({"user_message_id": pending_user_message_id} if pending_user_message_id is not None else {}),
                **({"request_cancel_token": request_cancel_token} if request_cancel_token is not None else {}),
            }
        )

    if not user_row_already_persisted:
        user_row = await asyncio.shield(
            app.DATABASE.workflow_params.create_ember_chat_message(
                organization_id=chat.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                sender=sender,
                content=user_message,
                audio_artifact_id=audio_artifact_id,
                attached_files=attached_files,
            )
        )
        user_message_id = getattr(user_row, "workflow_copilot_chat_message_id", None)
        if turn_outcome is not None and turn_outcome.user_message_id is None and user_message_id is not None:
            turn_outcome = turn_outcome.model_copy(update={"user_message_id": user_message_id})

    assistant_message: EmberChatMessage | None = None
    existing = await _assistant_row_for_turn(chat, turn_id) if turn_id is not None else None
    if existing is not None:
        LOG.info(
            "Ember turn already has an assistant row; skipping duplicate persist",
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            turn_id=turn_id,
        )
    else:
        assistant_message = await asyncio.shield(
            app.DATABASE.workflow_params.create_ember_chat_message(
                organization_id=chat.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                sender=EmberChatSender.AI,
                content=assistant_content,
                global_llm_context=global_llm_context,
                turn_outcome=turn_outcome,
                narrative_payload=narrative_payload,
            )
        )

    if turn_id is not None:
        await _clear_pending_turn(chat, turn_id)
    return assistant_message


async def _marked_superseded(chat: EmberChat, facts: InterruptedTurnFacts | None) -> InterruptedTurnFacts | None:
    """Stamp the supersede marker when the run this turn was testing already carries it.

    Read inside the persist coroutine so a cancelled handler still writes the row it shields.
    """
    if facts is None or not facts.run_id or facts.superseded_by_newer_test:
        return facts
    try:
        run = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id=facts.run_id,
            organization_id=chat.organization_id,
        )
    except Exception:
        LOG.warning("Could not read the interrupted turn's run", workflow_run_id=facts.run_id, exc_info=True)
        return facts
    if run is None or run.failure_reason != SUPERSEDED_BY_NEWER_TEST_REASON:
        return facts
    return facts.model_copy(update={"superseded_by_newer_test": True})


def _interruption_facts(
    chat: EmberChat,
    workflow: Workflow | None,
    agent_result: AgentResult | None,
    *,
    authored_edits_saved: bool | None,
) -> InterruptedTurnFacts:
    run_id = agent_result.cancellation_workflow_run_id if agent_result is not None else None
    return InterruptedTurnFacts(
        recorded_at=datetime.now(UTC).isoformat(),
        iteration=agent_result.cancellation_iteration if agent_result is not None else None,
        workflow_permanent_id=chat.workflow_permanent_id,
        workflow_version=workflow.version if workflow is not None else None,
        authored_edits_saved=authored_edits_saved,
        last_recorded_build_test_phase=(
            agent_result.cancellation_last_recorded_phase if agent_result is not None else None
        ),
        run_id=run_id,
    )


def _interrupted_turn_outcome(
    turn_id: str | None,
    *,
    idempotency_digest: str | None,
    prior_turn_outcome: TurnOutcome | None,
    effective_mode: PersistedEmberComposerMode | None = None,
    code_available: bool | None = None,
    running_browser: EmberRunningBrowserSelection | None = None,
) -> TurnOutcome:
    return TurnOutcome(
        response_kind=ResponseKind.RECOVER,
        reason_code=INTERRUPTED_TERMINAL_REASON,
        terminal_reason=INTERRUPTED_TERMINAL_REASON,
        copilot_runtime="agent",
        copilot_turn_id=turn_id,
        idempotency_digest=idempotency_digest,
        **carried_account_choice_fields(prior_turn_outcome),
        copilot_effective_mode=effective_mode,
        copilot_code_available=code_available or False,
        interrupted_row_final=True,
        running_browser=running_browser,
    )


async def _persist_interrupted_turn(
    chat: EmberChat,
    turn_id: str,
    *,
    facts: InterruptedTurnFacts | None,
    idempotency_digest: str | None = None,
    user_message: str = "",
    user_row_already_persisted: bool = True,
    sender: EmberChatSender = EmberChatSender.USER,
    effective_mode: PersistedEmberComposerMode | None = None,
    code_available: bool | None = None,
    request_cancel_token: str | None = None,
    executed_block_fingerprints: dict[str, set[str]] | None = None,
    running_browser: EmberRunningBrowserSelection | None = None,
) -> None:
    """Write the assistant row for a turn that stopped before it finished.

    Idempotent per ``turn_id`` through ``_persist_turn_messages``, so the live cancel
    exits and a later reconcile pass over the same turn cannot both leave a row.
    """
    chat_messages = await app.DATABASE.workflow_params.get_ember_chat_messages(
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
    )
    facts = await _marked_superseded(chat, facts)
    message = render_interrupted_message(
        facts, preserved_draft=_preserved_draft_disposition(draft_present=chat.proposed_workflow is not None)
    )
    error_payload = _make_error_narrative_payload(turn_id, None, message)
    if executed_block_fingerprints is not None:
        error_payload["testedBlockFingerprints"] = serialize_execution_receipts(executed_block_fingerprints)
    narrative_payload = _with_terminal_narrative_metadata(
        error_payload,
        # An interrupted turn halted; it did not fail. The FE reads this flag to
        # keep the row out of failure treatment.
        cancelled=True,
        proposal_disposition=_proposal_disposition(None),
    )
    await _persist_turn_messages(
        chat=chat,
        turn_id=turn_id,
        user_message=user_message,
        audio_artifact_id=None,
        user_row_already_persisted=user_row_already_persisted,
        sender=sender,
        assistant_content=message,
        global_llm_context=None,
        turn_outcome=_interrupted_turn_outcome(
            turn_id,
            idempotency_digest=idempotency_digest,
            prior_turn_outcome=_latest_assistant_turn_outcome(chat_messages),
            effective_mode=effective_mode,
            code_available=code_available,
            running_browser=running_browser,
        ),
        narrative_payload=narrative_payload,
        request_cancel_token=request_cancel_token,
    )


async def _persist_cancel_turn(
    stream: EventSourceStream,
    chat: EmberChat,
    organization_id: str,
    original_workflow: Workflow | None,
    user_message: str,
    agent_result: AgentResult | None,
    audio_artifact_id: str | None = None,
    turn_id: str | None = None,
    keep_pending_proposal: bool = False,
    prior_global_llm_context: str | None = None,
    user_row_already_persisted: bool = False,
    record_as_interrupted: bool = False,
    cancel_source: EmberCancelSource | None = None,
    sender: EmberChatSender = EmberChatSender.USER,
    effective_mode: PersistedEmberComposerMode | None = None,
    code_available: bool | None = None,
    request_cancel_token: str | None = None,
    ctx_sink: Sequence[EmberContext] = (),
) -> None:
    """Persist a cancelled turn and emit a terminal SSE response frame.

    Pass the agent's ``AgentResult`` for cancels during the agent run so
    rollback uses the same ``workflow_was_persisted`` source of truth as
    the success path; pass ``None`` for pre-agent cancels. A pre-agent cancel
    carries ``prior_global_llm_context`` forward so durable state survives.

    ``record_as_interrupted`` keeps the rollback and proposal handling but records the
    turn as interrupted, for a cancellation no user asked for.
    """
    turn_outcome: TurnOutcome | None
    narrative_summary: str | None
    narrative_payload: TurnNarrativePayload | None
    workflow_applied = False
    canonical_rolled_back = False
    published_draft: dict[str, Any] | None = None
    published_disposition: ProposalDisposition | None = None
    if agent_result is None:
        # A cancel landing in the agent's own cleanup leaves no result, but the context it built
        # still holds what the turn's tools completed. An interrupted turn keeps its own record.
        sink_ctx = ctx_sink[0] if ctx_sink and not record_as_interrupted else None
        tool_calls = completed_tool_names(sink_ctx) if sink_ctx is not None else []
        acted_ctx = (
            sink_ctx
            if sink_ctx is not None
            and (tool_calls or sink_ctx.edited_block_labels_this_turn or sink_ctx.dispatched_run_ids_this_turn)
            else None
        )
        # The chat row was read at turn start, so a draft this turn published mid-turn is read back from the store.
        if (
            sink_ctx is not None
            and sink_ctx.has_staged_proposal
            and turn_id is not None
            and sink_ctx.proposal_owner_turn_id == turn_id
        ):
            published_draft = await asyncio.shield(_stored_draft_of_turn(chat, turn_id))
            stored_metadata = ember_proposal_metadata(published_draft)
            if published_draft is not None and stored_metadata is not None:
                chat.proposed_workflow = published_draft
                # The stored disposition is what the review card's pill reads; a stop never auto-applies.
                published_disposition = (
                    "review_tested" if stored_metadata.disposition == "review_tested" else "review_untested"
                )
        user_response = cancel_notice(
            stop_button=cancel_source == "stop_button",
            # Otherwise only a draft that survives the clear below is still awaiting the user.
            preserved_draft=published_disposition
            or _preserved_draft_disposition(draft_present=chat.proposed_workflow is not None and keep_pending_proposal),
            canonical_rolled_back=False,
            stopped=stopped_turn_facts(acted_ctx) if acted_ctx is not None else None,
        )
        updated_workflow = None
        updated_global_llm_context = clear_proposed_credential(prior_global_llm_context)
        total_tokens = None
        response_type = "REPLY"
        resolved_model = None
        output_policy_diagnostics = None
        turn_outcome = TurnOutcome(
            response_kind=ResponseKind.RECOVER,
            reason_code=USER_CANCELLED_TERMINAL_REASON,
            terminal_reason=USER_CANCELLED_TERMINAL_REASON,
            copilot_runtime="agent",
            copilot_turn_id=turn_id,
            cancel_source=cancel_source,
            copilot_effective_mode=effective_mode,
            copilot_code_available=code_available or False,
            tool_calls=tool_calls,
            running_browser=ctx_sink[0].running_browser_record if ctx_sink else None,
        )
        response_turn_id = turn_id
        narrative_summary = user_response
        narrative_payload = _make_error_narrative_payload(turn_id, None, user_response)
        if acted_ctx is not None:
            narrative_payload["turnFacts"] = turn_facts_for_context(acted_ctx, None)
        if chat.proposed_workflow is not None and not keep_pending_proposal and published_draft is None:
            await asyncio.shield(_clear_proposed_workflow(chat))
    else:
        restored = _should_restore_persisted_workflow(chat.auto_accept, agent_result)
        restore_failed = False
        if restored:
            try:
                await asyncio.shield(
                    _restore_workflow_definition(_rollback_target(original_workflow, agent_result), organization_id)
                )
            except Exception:
                LOG.warning(
                    "Workflow restore failed inside cancel-turn handler",
                    organization_id=organization_id,
                    exc_info=True,
                )
                restore_failed = True
        canonical_rolled_back = restored and not restore_failed
        # A failed rollback means canonical may still hold the mid-turn write — don't
        # honor keep_pending_proposal against an unverified "nothing changed" state.
        effective_keep_pending_proposal = keep_pending_proposal and not restore_failed
        # Broader than "restored-alone" (any no-new-proposal cancel); an agent-explicit
        # clear_proposed_workflow still wins below when this branch is skipped instead.
        if (
            agent_result.updated_workflow is None
            and chat.proposed_workflow is not None
            and not effective_keep_pending_proposal
            and not agent_result.proposal_adopted
        ):
            await asyncio.shield(_clear_proposed_workflow(chat))
        else:
            await asyncio.shield(
                _persist_proposed_workflow_state(
                    chat,
                    agent_result,
                    restored,
                    keep_pending_proposal=effective_keep_pending_proposal,
                    opening_workflow_title=getattr(original_workflow, "title", None),
                )
            )
        user_response = agent_result.user_response
        updated_workflow = agent_result.updated_workflow
        updated_global_llm_context = agent_result.global_llm_context
        total_tokens = agent_result.total_tokens
        response_type = agent_result.response_type
        resolved_model = agent_result.resolved_model
        output_policy_diagnostics = agent_result.output_policy_diagnostics
        turn_outcome = agent_result.turn_outcome
        if turn_outcome is not None and cancel_source is not None:
            turn_outcome = turn_outcome.model_copy(update={"cancel_source": cancel_source})
        response_turn_id = turn_id or agent_result.turn_id
        narrative_summary = agent_result.narrative_summary
        narrative_payload = agent_result.narrative_payload
        if narrative_payload is not None:
            narrative_payload.pop("nextStep", None)
        workflow_applied = _staged_commit_landed()
        # An interrupted turn overwrites this notice below with its own, so composing one here
        # would build a string that never ships.
        if agent_result.cancelled is True and not record_as_interrupted:
            user_response = cancel_notice(
                base=user_response,
                stop_button=cancel_source == "stop_button",
                preserved_draft=_preserved_draft_disposition(
                    agent_result, draft_present=chat.proposed_workflow is not None
                ),
                canonical_rolled_back=canonical_rolled_back,
                stopped=agent_result.cancellation_stopped_facts,
            )
        # The reload leg reads the payload text, so it must name the same report the row stores.
        if narrative_payload is not None and narrative_payload.get("terminalMessage") != user_response:
            narrative_payload = {
                **narrative_payload,
                "terminalMessage": user_response,
                "narrativeSummary": user_response,
            }
            narrative_summary = user_response

    if record_as_interrupted:
        facts = await _marked_superseded(
            chat,
            _interruption_facts(
                chat,
                original_workflow,
                agent_result,
                authored_edits_saved=False if canonical_rolled_back else None,
            ),
        )
        user_response = render_interrupted_message(
            facts,
            preserved_draft=_preserved_draft_disposition(
                agent_result, draft_present=chat.proposed_workflow is not None
            ),
        )
        turn_outcome = _interrupted_turn_outcome(
            turn_id or response_turn_id,
            idempotency_digest=turn_outcome.idempotency_digest if turn_outcome is not None else None,
            prior_turn_outcome=turn_outcome,
            effective_mode=effective_mode,
            code_available=code_available,
            running_browser=ctx_sink[0].running_browser_record if ctx_sink else None,
        )
        # Hydration prefers narrativeSummary, so a cancel-rendered summary left in place
        # would outlive the reply it was rendered for.
        narrative_summary = user_response
        narrative_payload = (
            {**narrative_payload, "terminalMessage": user_response, "narrativeSummary": user_response}
            if narrative_payload is not None
            else _make_error_narrative_payload(turn_id or response_turn_id, None, user_response)
        )
    receipts = _turn_receipts(agent_result, ctx_sink)
    if narrative_payload is not None and receipts is not None:
        narrative_payload = {**narrative_payload, "testedBlockFingerprints": serialize_execution_receipts(receipts)}

    proposal_disposition = published_disposition or _proposal_disposition(agent_result)
    narrative_payload = _with_terminal_narrative_metadata(
        narrative_payload,
        cancelled=True,
        proposal_disposition=proposal_disposition,
    )

    assistant_message = await _persist_turn_messages(
        chat=chat,
        turn_id=turn_id,
        user_message=user_message,
        audio_artifact_id=audio_artifact_id,
        user_row_already_persisted=user_row_already_persisted,
        sender=sender,
        assistant_content=user_response,
        global_llm_context=updated_global_llm_context,
        turn_outcome=turn_outcome,
        narrative_payload=narrative_payload,
        request_cancel_token=request_cancel_token,
    )
    response_time = assistant_message.created_at if assistant_message else datetime.now(UTC)
    proposed_workflow_metadata = ember_proposal_metadata(chat.proposed_workflow)

    async def send_cancel_response() -> None:
        # Reading the run facts inside the shield keeps a cancel arriving during that read from
        # taking the terminal frame with it.
        proposed_workflow_run = await _terminal_proposal_run_facts(chat, proposed_workflow_metadata, organization_id)
        visible_workflow: dict[str, Any] | None = None
        if updated_workflow is not None and agent_result is not None:
            visible_workflow = await _client_visible_updated_workflow(
                updated_workflow, agent_result, saved=_staged_commit()
            )
        elif published_draft is not None:
            visible_workflow = await _client_visible_response_proposal(
                published_draft, workflow_permanent_id=chat.workflow_permanent_id, organization_id=organization_id
            )
        await stream.send(
            EmberStreamResponseUpdate(
                type=EmberStreamMessageType.RESPONSE,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                message=user_response,
                updated_workflow=visible_workflow,
                response_time=response_time,
                total_tokens=total_tokens,
                response_type=response_type,
                resolved_model=resolved_model,
                proposal_disposition=proposal_disposition,
                workflow_applied=workflow_applied,
                proposed_workflow_metadata=proposed_workflow_metadata,
                proposed_workflow_run=proposed_workflow_run,
                cancelled=True,
                output_policy_diagnostics=output_policy_diagnostics,
                turn_id=response_turn_id,
                narrative_summary=narrative_summary,
                narrative_payload=narrative_payload,
                work_plan=agent_result.work_plan if agent_result is not None else None,
            )
        )

    try:
        await asyncio.shield(send_cancel_response())
    except BaseException:
        LOG.warning(
            "Stopped awaiting the cancel RESPONSE frame send; persistence already committed",
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            exc_info=True,
        )


async def _honor_auto_accept_turned_off_mid_turn(chat: Any) -> None:
    # ``chat`` was read when the turn started. Only a switch to off is honored: a turn that staged for
    # review told the model so, and a mid-turn opt-in must not apply that draft unseen.
    if chat.auto_accept is not True:
        return
    current_chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=chat.organization_id,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
    )
    if current_chat is not None and current_chat.auto_accept is not True:
        chat.auto_accept = current_chat.auto_accept


async def _finalise_normal_turn(
    stream: EventSourceStream,
    chat: Any,
    organization_id: str,
    original_workflow: Workflow | None,
    chat_request: EmberChatRequest,
    agent_result: AgentResult,
    turn_id: str | None = None,
    user_row_already_persisted: bool = False,
    attached_files: list[EmberAttachedFile] | None = None,
    picker_canvas_fingerprint: str | None = None,
) -> None:
    """Atomic post-agent finalisation: rollback, proposal, chat rows, RESPONSE.

    Wrapped by the caller in ``asyncio.shield`` so a late user cancel cannot
    interrupt these writes mid-way and leave chat history with a partial turn
    (e.g. proposed_workflow updated but no AI message persisted).
    """
    user_response = agent_result.user_response
    updated_global_llm_context = agent_result.global_llm_context
    idempotency_digest = _ember_idempotency_digest(
        organization_id,
        chat.workflow_copilot_chat_id,
        getattr(chat_request, "idempotency_key", None),
    )
    if (idempotency_digest or chat_request.check_back_arm_id) and agent_result.turn_outcome is not None:
        agent_result.turn_outcome = agent_result.turn_outcome.model_copy(
            update={"idempotency_digest": idempotency_digest, "check_back_arm_id": chat_request.check_back_arm_id}
        )

    # Persist rollback / proposed-workflow state and the chat
    # messages regardless of whether the SSE client is still
    # connected: the user needs to see the reply on reconnect.
    # SKY-8986: client disconnect used to short-circuit this block
    # and leave the chat history without the AI response.
    #
    # SKY-9143: restore runs outside the auto_accept wrapper so
    # auto-accept turns that ended without a viable proposal still
    # roll back a mid-turn _update_workflow write. The Accept/Reject
    # panel state below stays gated on auto_accept — the frontend
    # applies proposals via applyWorkflowUpdate when auto-accept is
    # on.
    await _honor_auto_accept_turned_off_mid_turn(chat)
    restored = _should_restore_persisted_workflow(chat.auto_accept, agent_result)
    restore_failed = False
    if restored:
        try:
            await _restore_workflow_definition(_rollback_target(original_workflow, agent_result), organization_id)
        except Exception:
            LOG.warning("ember restore failed in _finalise_normal_turn", exc_info=True)
            restore_failed = True

    if not await _proposal_ownership_is_current(chat, agent_result):
        # This turn no longer owns the candidate, so it has no standing to commit canonical state.
        _discard_superseded_proposal(agent_result)

    applied_workflow = agent_result.updated_workflow
    staged_commit_landed = False
    should_commit = _should_commit_staged_workflow(chat.auto_accept, agent_result)
    holding_run_id = (
        await _run_holding_version(organization_id, chat.workflow_permanent_id, chat_request.workflow_id)
        if should_commit and single_run_submit_enabled()
        else None
    )
    if holding_run_id is not None:
        LOG.info(
            "ember auto-accept deferred while a run of the saved version is unfinished",
            auto_accept_deferred_reason="workflow_run_unfinished",
            holding_workflow_run_id=holding_run_id,
        )
        otel_trace.get_current_span().set_attribute("ember.auto_accept_deferred_reason", "workflow_run_unfinished")
        agent_result.proposal_disposition = "review_tested"
        deferred = (
            _AUTO_ACCEPT_DEFERRED_FOR_UNFINISHED_RUN.format(workflow_run_id=holding_run_id)
            if holding_run_id
            else _AUTO_ACCEPT_DEFERRED_FOR_UNCHECKED_RUNS
        )
        agent_result.user_response = f"{user_response}\n\n{deferred}"
        user_response = agent_result.user_response
    elif should_commit:
        try:
            applied_workflow = await _commit_staged_workflow(
                organization_id=organization_id,
                workflow_id=chat_request.workflow_id,
                workflow_permanent_id=chat.workflow_permanent_id,
                staged_workflow=agent_result.staged_workflow,
                proposal=_build_proposed_workflow_data(agent_result.staged_workflow, agent_result)
                if agent_result.staged_workflow is not None
                else None,
                metadata=ember_proposal_metadata(chat.proposed_workflow),
            )
            staged_commit_landed = True
            marker = _STAGED_COMMIT_LANDED.get()
            if marker is not None:
                marker[0] = applied_workflow
        except WorkflowPinnedByRunGroup:
            # Nothing landed, so there is nothing to roll back. The draft waits for a manual Accept, which
            # saves a new version and leaves the running group's version alone.
            LOG.info(
                "ember auto-accept deferred while a workflow run group runs this version",
                auto_accept_deferred_reason="workflow_run_group_running",
            )
            otel_trace.get_current_span().set_attribute(
                "ember.auto_accept_deferred_reason", "workflow_run_group_running"
            )
            agent_result.proposal_disposition = "review_tested"
            agent_result.user_response = f"{user_response}\n\n{_AUTO_ACCEPT_DEFERRED_FOR_RUN_GROUP}"
            user_response = agent_result.user_response
        except HTTPException as exc:
            if exc.status_code != status.HTTP_403_FORBIDDEN:
                raise
            # The folder check runs before any write, so nothing landed; keep the draft for review instead of
            # failing the turn, so the user can edit out the hidden reference.
            LOG.info(
                "ember auto-accept deferred by folder access",
                auto_accept_deferred_reason="workflow_folder_access",
            )
            otel_trace.get_current_span().set_attribute("ember.auto_accept_deferred_reason", "workflow_folder_access")
            agent_result.proposal_disposition = "review_tested"
            agent_result.user_response = f"{user_response}\n\n{_AUTO_ACCEPT_DEFERRED_FOR_FOLDER_ACCESS}"
            user_response = agent_result.user_response
        except InvalidWorkflowReferenceId as exc:
            # Rejected before any write, like the folder check above.
            LOG.info(
                "ember auto-accept deferred by an unknown reference id",
                auto_accept_deferred_reason="unknown_reference_id",
            )
            otel_trace.get_current_span().set_attribute("ember.auto_accept_deferred_reason", "unknown_reference_id")
            agent_result.proposal_disposition = "review_tested"
            agent_result.user_response = (
                f"{user_response}\n\n{_AUTO_ACCEPT_DEFERRED_FOR_UNKNOWN_REFERENCE.format(reason=exc.message)}"
            )
            user_response = agent_result.user_response
        except Exception:
            # Undo any mid-turn degraded write so a failed commit fails the turn
            # atomically instead of leaving canonical on a partial intermediate.
            LOG.warning("ember auto-accept commit failed; rolling back canonical", exc_info=True)
            with contextlib.suppress(Exception):
                await _restore_workflow_definition(_rollback_target(original_workflow, agent_result), organization_id)
            raise

    await _persist_proposed_workflow_state(
        chat,
        agent_result,
        restored,
        # A failed rollback means canonical may still hold the mid-turn write —
        # don't honor keep_pending_proposal against an unverified "nothing changed" state.
        keep_pending_proposal=chat_request.keep_pending_proposal and not restore_failed,
        opening_workflow_title=getattr(original_workflow, "title", None),
    )
    # Proposal persistence can add a reason when no safe candidate could be published.
    user_response = agent_result.user_response
    _record_offered_test_proposal(chat_request, chat, agent_result, picker_canvas_fingerprint)
    # Read after persisting, never before: persisting drops this turn's proposal when a newer
    # candidate owns the row, and the frame below must not pair a dropped draft with that
    # candidate's token.
    updated_workflow = agent_result.updated_workflow
    proposal_disposition = _proposal_disposition(agent_result)
    # Only the store's write answers this: the staged commit is a turn's one canonical write, and it stays
    # applied even when a newer candidate then supersedes the proposal. Auto-accept state is not a write.
    workflow_applied = staged_commit_landed or _staged_commit_landed()
    next_step = agent_result.narrative_payload.get("nextStep") if agent_result.narrative_payload else None
    if updated_workflow is not None and next_step is not None and agent_result.proposal_owner_turn_id is not None:
        next_step["draftTurnId"] = agent_result.proposal_owner_turn_id
    narrative_payload = _with_terminal_narrative_metadata(
        agent_result.narrative_payload,
        cancelled=False,
        proposal_disposition=proposal_disposition,
    )
    narrative_summary = agent_result.narrative_summary

    assistant_message = await _persist_turn_messages(
        chat=chat,
        turn_id=turn_id,
        user_message=_turn_opener_message_for_persistence(chat_request),
        audio_artifact_id=chat_request.audio_artifact_id,
        user_row_already_persisted=user_row_already_persisted,
        sender=_turn_opener_sender(chat_request),
        assistant_content=user_response,
        global_llm_context=updated_global_llm_context,
        turn_outcome=agent_result.turn_outcome,
        narrative_payload=narrative_payload,
        attached_files=attached_files,
        request_cancel_token=chat_request.cancel_token,
    )

    proposed_workflow_metadata = ember_proposal_metadata(chat.proposed_workflow)
    proposed_workflow_run = await _terminal_proposal_run_facts(chat, proposed_workflow_metadata, organization_id)
    response_data = {
        "type": EmberStreamMessageType.RESPONSE,
        "workflow_copilot_chat_id": chat.workflow_copilot_chat_id,
        "message": user_response,
        "updated_workflow": await _client_visible_updated_workflow(
            updated_workflow, agent_result, saved=applied_workflow if staged_commit_landed else _staged_commit()
        )
        if updated_workflow
        else None,
        "response_time": assistant_message.created_at if assistant_message else datetime.now(UTC),
        "total_tokens": agent_result.total_tokens,
        "response_type": agent_result.response_type,
        "resolved_model": agent_result.resolved_model,
        "proposal_disposition": proposal_disposition,
        "workflow_applied": workflow_applied,
        "proposed_workflow_metadata": proposed_workflow_metadata,
        "proposed_workflow_run": proposed_workflow_run,
        "output_policy_diagnostics": agent_result.output_policy_diagnostics,
        "turn_id": agent_result.turn_id,
        "narrative_summary": narrative_summary,
        "narrative_payload": narrative_payload,
        "work_plan": agent_result.work_plan,
    }
    browser_ablation_metadata = (
        agent_result.browser_ablation_metadata if isinstance(agent_result, AgentResult) else None
    )
    changed_fields = (
        workflow_changed_fields(original_workflow, applied_workflow)
        if workflow_applied and applied_workflow is not None
        else ()
    )
    if changed_fields:
        await app.AGENT_FUNCTION.record_audit_event(
            get_request_principal(),
            AuditEvent(
                organization_id=organization_id,
                action="workflow.update",
                resource_type="workflow",
                resource_id=chat.workflow_permanent_id,
                changed_fields=changed_fields,
            ),
        )

    if isinstance(browser_ablation_metadata, dict):
        await stream.send(
            EmberBrowserAblationResponseUpdate(
                **response_data,
                **browser_ablation_metadata,
            )
        )
    else:
        await stream.send(EmberStreamResponseUpdate(**response_data))


async def _run_holding_version(organization_id: str, workflow_permanent_id: str, workflow_id: str) -> str | None:
    """An unfinished run reads its version row when its worker starts, so an in-place save would change what it runs.
    A failed lookup returns "" and holds the version, so the change waits for a manual Accept instead of failing."""
    try:
        return await app.DATABASE.workflow_runs.get_unfinished_run_id_on_version(
            organization_id, workflow_permanent_id, workflow_id
        )
    except Exception:
        LOG.warning("Could not check for unfinished runs before auto-accept", exc_info=True)
        return ""


async def _commit_staged_workflow(
    *,
    organization_id: str,
    workflow_id: str,
    workflow_permanent_id: str,
    staged_workflow: Workflow | None,
    proposal: dict[str, Any] | None = None,
    metadata: EmberProposalMetadata | None = None,
) -> Workflow | None:
    """Overwrite the current workflow version in place (auto-accept path).

    Manual Accept via /workflow/copilot/apply-proposed-workflow creates a new
    version instead. Field list must stay in lockstep with ``_update_workflow``.
    """
    if staged_workflow is None:
        return None
    if proposal is not None:
        request = await _resolve_proposal_for_accept(
            proposal, organization_id=organization_id, workflow_permanent_id=staged_workflow.workflow_permanent_id
        )
        stored = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=staged_workflow.workflow_permanent_id, organization_id=organization_id
        )
        staged_workflow = staged_workflow.model_copy(
            update={
                name: getattr(request, name) if name in request.model_fields_set else getattr(stored, name)
                for name in (
                    "extra_http_headers",
                    "cdp_connect_headers",
                    "proxy_location",
                    "totp_identifier",
                    "totp_verification_url",
                    "webhook_callback_url",
                )
            }
        )
        definition = staged_workflow.workflow_definition.model_copy(
            update={"completion_contract": request.workflow_definition.completion_contract}
        )
        staged_workflow = staged_workflow.model_copy(update={"workflow_definition": definition})
    # The staged title was resolved when the turn parsed its YAML; a rename that landed after that
    # outranks it, under the same rule manual Accept applies. This read is not best-effort: writing
    # the staged title without it would silently revert that rename, and the caller rolls back.
    canonical = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
    )
    preserve_workflow_definition_secrets(
        staged_workflow.workflow_definition,
        canonical.workflow_definition if canonical is not None else None,
    )
    title = _accepted_workflow_title(staged_workflow.title, canonical, metadata)
    # Auto-accept saves without the update route, so the staged definition gets the same reference check.
    await app.AGENT_FUNCTION.enforce_folder_access_for_references(
        get_request_principal(),
        "workflow.run",
        staged_workflow.model_dump(exclude={"folder_id", "workflow_id", "workflow_permanent_id"}),
    )
    return await app.WORKFLOW_SERVICE.update_workflow_definition(
        workflow_id=workflow_id,
        organization_id=organization_id,
        title=title,
        description=staged_workflow.description,
        workflow_definition=staged_workflow.workflow_definition,
        proxy_location=staged_workflow.proxy_location,
        webhook_callback_url=staged_workflow.webhook_callback_url,
        totp_verification_url=staged_workflow.totp_verification_url,
        totp_identifier=staged_workflow.totp_identifier,
        persist_browser_session=staged_workflow.persist_browser_session,
        reuse_browser_session=staged_workflow.reuse_browser_session,
        mask_secrets=staged_workflow.mask_secrets,
        pin_saved_session_ip=staged_workflow.pin_saved_session_ip,
        browser_profile_id=staged_workflow.browser_profile_id,
        browser_profile_key=staged_workflow.browser_profile_key,
        model=staged_workflow.model,
        max_screenshot_scrolling_times=staged_workflow.max_screenshot_scrolls,
        extra_http_headers=staged_workflow.extra_http_headers,
        cdp_connect_headers=staged_workflow.cdp_connect_headers,
        run_with=staged_workflow.run_with,
        ai_fallback=staged_workflow.ai_fallback,
        cache_key=staged_workflow.cache_key,
        adaptive_caching=staged_workflow.adaptive_caching,
        enable_self_healing=staged_workflow.enable_self_healing,
        code_version=staged_workflow.code_version,
        run_sequentially=staged_workflow.run_sequentially,
        sequential_key=staged_workflow.sequential_key,
        edited_by=EMBER_RUN_CREATOR,
        build_source=WorkflowBuildSource.ember,
        # A resolved proposal already names the contract, also when it names none.
        preserve_completion_contract=proposal is None,
        validate_code_block_templates=False,
        preserve_redacted_credential_references_from=canonical,
    )


_CANONICAL_ROLLED_BACK: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "copilot_canonical_rolled_back",
    default=None,
)

# The row that this turn's staged commit wrote, once it reached canonical. ``asyncio.shield`` copies the
# context, so a ``ContextVar.set`` inside the finalizer is invisible to the handler cleaning up
# after it raises; mutating a list both contexts already hold is what survives that copy.
_STAGED_COMMIT_LANDED: contextvars.ContextVar[list[Workflow | None] | None] = contextvars.ContextVar(
    "copilot_staged_commit_landed",
    default=None,
)


def _staged_commit() -> Workflow | None:
    marker = _STAGED_COMMIT_LANDED.get()
    return marker[0] if marker else None


def _staged_commit_landed() -> bool:
    """Did this turn's staged commit overwrite canonical? Answers the question the error paths
    used to infer from ``auto_accept``, which is the setting, not the event."""
    marker = _STAGED_COMMIT_LANDED.get()
    return bool(marker and marker[0])


async def _restore_workflow_definition(original_workflow: Workflow | None, organization_id: str) -> None:
    """Roll the workflow back to ``original_workflow``.

    Field list must stay in lockstep with ``_update_workflow``. May raise; callers
    treat a restore failure as best-effort (log and continue), not a hard error.

    Records success in ``_CANONICAL_ROLLED_BACK`` for the turn that set it. Every finalizer
    swallows a restore failure, so entering one is not evidence the edits are gone.
    """
    if not original_workflow:
        return
    # A rollback restores the canvas, not the name: naming and a manual rename are writes this turn
    # does not own. Best-effort, so preserving a name can never be what fails the rollback.
    try:
        current = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
            workflow_permanent_id=original_workflow.workflow_permanent_id,
            organization_id=organization_id,
        )
    except Exception:
        current = None
    restored_title = current.title if current is not None and current.title else original_workflow.title
    # Marked as set so an original without browser settings clears them; an absent key would carry the turn's.
    restored_definition = original_workflow.workflow_definition.model_copy(
        update={"browser_settings": original_workflow.workflow_definition.browser_settings}
    )
    await app.WORKFLOW_SERVICE.update_workflow_definition(
        workflow_id=original_workflow.workflow_id,
        organization_id=organization_id,
        # A rollback restores a state that saved; a file or reference deleted since must not block it.
        validate_block_image_files=False,
        validate_reference_ids=False,
        title=restored_title,
        description=original_workflow.description,
        workflow_definition=restored_definition,
        proxy_location=original_workflow.proxy_location,
        webhook_callback_url=original_workflow.webhook_callback_url,
        totp_verification_url=original_workflow.totp_verification_url,
        totp_identifier=original_workflow.totp_identifier,
        persist_browser_session=original_workflow.persist_browser_session,
        reuse_browser_session=original_workflow.reuse_browser_session,
        mask_secrets=original_workflow.mask_secrets,
        pin_saved_session_ip=original_workflow.pin_saved_session_ip,
        browser_profile_id=original_workflow.browser_profile_id,
        browser_profile_key=original_workflow.browser_profile_key,
        model=original_workflow.model,
        max_screenshot_scrolling_times=original_workflow.max_screenshot_scrolls,
        extra_http_headers=original_workflow.extra_http_headers,
        cdp_connect_headers=original_workflow.cdp_connect_headers,
        run_with=original_workflow.run_with,
        ai_fallback=original_workflow.ai_fallback,
        cache_key=original_workflow.cache_key,
        adaptive_caching=original_workflow.adaptive_caching,
        enable_self_healing=original_workflow.enable_self_healing,
        code_version=original_workflow.code_version,
        run_sequentially=original_workflow.run_sequentially,
        sequential_key=original_workflow.sequential_key,
        created_by=original_workflow.created_by,
        edited_by=original_workflow.edited_by,
        # The rollback restores who the saved version answers to, not whoever's request is rolling it back.
        edited_for=original_workflow.edited_for,
        requested_by=original_workflow.requested_by,
        build_source=original_workflow.build_source,
        preserve_completion_contract=False,
        validate_code_block_templates=False,
        preserve_redacted_credential_references_from=original_workflow,
        prior_definition=original_workflow.workflow_definition,
    )
    # A shielded finalizer runs in a child task with a copied context, so the marker has to be a
    # mutable object shared by reference rather than a value set through the ContextVar.
    marker = _CANONICAL_ROLLED_BACK.get()
    if marker is not None:
        marker[0] = True


def _blockless_submission_fallback(
    *,
    proposed_workflow: dict[str, Any] | None,
    submitted_workflow_yaml: str | None,
) -> str | None:
    """Hydrate an empty or unparsable submission from a usable proposal.

    Valid YAML with ``blocks: []`` remains an explicit user deletion.
    """
    submitted_workflow_yaml = strip_ember_yaml_headers(submitted_workflow_yaml)
    if submitted_workflow_yaml is not None and submitted_workflow_yaml.strip() != "":
        return None
    if not isinstance(proposed_workflow, dict):
        return None
    candidate = proposed_workflow.get(EMBER_PROPOSAL_YAML_KEY)
    candidate = strip_ember_yaml_headers(candidate) if isinstance(candidate, str) else None
    if _workflow_yaml_block_count(candidate) == 0:
        return None
    return candidate


def _prior_ember_workflow_yaml(
    *,
    proposed_workflow: dict[str, Any] | None,
    persisted_workflow_yaml: str | None,
) -> str | None:
    """Return the YAML the copilot last saw — the basis for the user-modified
    diff. Preference: the persisted proposal (`_copilot_yaml`) → the on-disk
    workflow. Returns ``None`` only when neither carries usable blocks."""
    if isinstance(proposed_workflow, dict):
        candidate = proposed_workflow.get(EMBER_PROPOSAL_YAML_KEY)
        candidate = strip_ember_yaml_headers(candidate) if isinstance(candidate, str) else None
        if _workflow_yaml_block_count(candidate) > 0:
            return candidate
    persisted_workflow_yaml = strip_ember_yaml_headers(persisted_workflow_yaml)
    if _workflow_yaml_block_count(persisted_workflow_yaml) > 0:
        return persisted_workflow_yaml
    return None


def _pending_proposal_connected_account_id(pending_proposal_yaml: str) -> str | None:
    """Zero or several bound accounts leave the choice to the picker rather than guessing one. An account a
    sending or uploading field uses is never picked by the button: the card or the run's own approval check decides
    it."""
    bound = workflow_connection_ids(pending_proposal_yaml)
    if len(bound) != 1 or bound[0] in workflow_connection_ids(pending_proposal_yaml, acting_only=True):
        return None
    return bound[0]


def _apply_test_end_to_end_action(
    chat_request: EmberChatRequest, pending_proposal_yaml: str, *, write_receipt: bool = True
) -> None:
    # The button's turn reads the server's own receipt line, never client prose; a resumed pick keeps the pick
    # text instead, because that is what resolves the account against the picker.
    if write_receipt:
        chat_request.message = TEST_END_TO_END_TURN_MESSAGE
    chat_request.workflow_yaml = strip_ember_yaml_headers(pending_proposal_yaml) or ""
    derived_account_id = (
        _pending_proposal_connected_account_id(pending_proposal_yaml)
        if chat_request.selected_connected_account_id is None
        else None
    )
    # The provenance flag is server-owned on this action, so it is stamped either way and a
    # client-sent value never survives to mislabel the selection.
    chat_request.selected_connected_account_id = chat_request.selected_connected_account_id or derived_account_id
    chat_request.selected_connected_account_from_pending_proposal = derived_account_id is not None


def _test_click_approver(chat_request: EmberChatRequest) -> str | None:
    principal = get_request_principal()
    return principal.user_id if chat_request.test_click_approved and principal is not None else None


def _stamp_test_click_approval(
    chat_request: EmberChatRequest, proposal: dict[str, Any], account_pick_test: AccountPickTestResume | None
) -> None:
    """Approve the Test only for a signed-in person and the exact proposal the client named; a resumed pick inherits
    its Test's approval only when the person who clicked is the one picking. A key caller, MCP included, never
    approves, so its test copy records nobody."""
    principal = get_request_principal()
    if account_pick_test is not None:
        expected = (
            (account_pick_test.proposal_owner_turn_id, account_pick_test.proposal_revision)
            if account_pick_test.click_approver is not None
            and principal is not None
            and account_pick_test.click_approver == principal.user_id
            else (None, None)
        )
        chat_request.test_proposal_owner_turn_id, chat_request.test_proposal_revision = expected
    metadata = ember_proposal_metadata(proposal)
    chat_request.test_click_approved = (
        is_interactive_human(principal)
        and metadata is not None
        and chat_request.test_proposal_owner_turn_id is not None
        and chat_request.test_proposal_revision is not None
        and (metadata.owner_turn_id, metadata.revision)
        == (chat_request.test_proposal_owner_turn_id, chat_request.test_proposal_revision)
    )


async def _require_picked_skill(chat_request: EmberChatRequest, organization_id: str) -> None:
    """Refuses a / pick Ember could not load in this chat, a Skyvern skill included."""
    name = chat_request.selected_skill_name
    if name is None:
        return
    # Before any skill is resolved, so the answer never says what a workflow the caller cannot read holds.
    await app.AGENT_FUNCTION.enforce_folder_access(
        get_request_principal(), "workflow.read", {"workflow_permanent_id": chat_request.workflow_permanent_id}
    )
    session = await ember_skill_session(organization_id, chat_request.workflow_permanent_id)
    if not session.loadable(name):
        LOG.info("ember_picked_skill_refused", organization_id=organization_id, name=name)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"The skill {name!r} is not available to Ember in this chat. Type / to pick a skill again.",
        )


def _account_pick_test_promotion(
    prior_turn_outcome: TurnOutcome | None,
    chat_request: EmberChatRequest,
    proposed_workflow: dict[str, Any] | None,
    canonical: Workflow,
) -> AccountPickTestResume | None:
    """The Test a pick resumes, or None for a plain pick turn; raises when the offered proposal was replaced."""
    if chat_request.product_action not in (None, "test_end_to_end") or proposed_workflow is None:
        return None
    resume = account_pick_test_resume(
        prior_turn_outcome, chat_request.message, chat_request.selected_connected_account_id
    )
    if resume is None:
        return None
    metadata = ember_proposal_metadata(proposed_workflow)
    if metadata is None or (metadata.owner_turn_id, metadata.revision) != (
        resume.proposal_owner_turn_id,
        resume.proposal_revision,
    ):
        LOG.info("ember_account_pick_test_refused", reason="offered_proposal_changed")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=ACCOUNT_PICK_PROPOSAL_CHANGED_REPLY)
    if metadata.workflow_run_id != resume.proposal_workflow_run_id:
        # A run was bound to the proposal after the picker was offered, so a re-pick on a carried picker must not
        # start another.
        LOG.info("ember_account_pick_test_not_resumed", reason="run_bound_since_picker")
        return None
    proposal_yaml = proposed_workflow.get(EMBER_PROPOSAL_YAML_KEY)
    if not isinstance(proposal_yaml, str) or resume.connection_id not in workflow_connection_ids(proposal_yaml):
        return None
    # A canvas edited since the picker (even back to the saved workflow) stays the model's input on a plain turn. The
    # editor may never have shown the proposal, so the canvas the Test turn submitted also counts as unchanged.
    if chat_request.workflow_yaml and not (
        ember_workflow_yaml_matches(
            chat_request.workflow_yaml,
            title_exempt_source=shown_proposal_yaml(proposed_workflow, proposal_yaml),
            inherited_proxy_location=canonical.proxy_location,
            inherited_code_version=canonical.code_version,
        )
        or (
            resume.picker_canvas_fingerprint is not None
            and resume.picker_canvas_fingerprint
            in ember_canvas_fingerprints(
                chat_request.workflow_yaml,
                inherited_proxy_location=canonical.proxy_location,
                inherited_code_version=canonical.code_version,
                editor_settings_digest=chat_request.editor_settings_digest,
            )
        )
    ):
        LOG.info("ember_account_pick_test_not_resumed", reason="canvas_edited_since_picker")
        return None
    LOG.info(
        "ember_account_pick_test_resumed",
        proposal_owner_turn_id=resume.proposal_owner_turn_id,
        proposal_revision=resume.proposal_revision,
    )
    return resume


def _workflow_yaml_block_count(workflow_yaml: str | None) -> int:
    if not workflow_yaml:
        return 0
    try:
        parsed_yaml = safe_load_no_dates(workflow_yaml)
    except Exception:
        return 0
    if not isinstance(parsed_yaml, dict):
        return 0

    workflow_definition = parsed_yaml.get("workflow_definition")
    if not isinstance(workflow_definition, dict):
        return 0
    blocks = workflow_definition.get("blocks")
    if not isinstance(blocks, list):
        return 0
    return len(blocks)


def _run_grant_workflow_yaml(workflow: Workflow | None) -> str | None:
    """The YAML the pre-dispatch credential gate may grant a run from.

    Derived only from the stored workflow row. The submitted YAML is the live canvas and carries
    copilot proposals the user has not accepted, so it must never reach this value.
    """
    if workflow is None:
        return None
    definition = workflow.workflow_definition
    if definition is None or not definition.blocks:
        return None
    return workflow_to_authoring_yaml(workflow)


def _ensure_ember_workflow_yaml(
    chat_request: EmberChatRequest,
    original_workflow: Workflow,
    *,
    persisted_workflow_yaml: str | None = None,
    submitted_private_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if submitted_private_settings is None:
        submitted_private_settings = private_workflow_settings_from_yaml(chat_request.workflow_yaml)
    private_settings = dict(submitted_private_settings)
    chat_request.workflow_yaml = strip_ember_yaml_headers(chat_request.workflow_yaml) or ""
    webhook_url = submitted_private_settings.get("webhook_callback_url")
    if webhook_url is not None and webhook_url != original_workflow.webhook_callback_url:
        try:
            if not isinstance(webhook_url, str):
                raise TypeError
            private_settings["webhook_callback_url"] = validate_webhook_url(
                webhook_url, field_name="webhook_callback_url"
            )
        except (SkyvernHTTPException, TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid private workflow setting: webhook_callback_url.",
            ) from None
    workflow_definition = original_workflow.workflow_definition
    if (
        _workflow_yaml_block_count(chat_request.workflow_yaml) == 0
        and workflow_definition is not None
        and workflow_definition.blocks
    ):
        if persisted_workflow_yaml is None:
            persisted_workflow_yaml = workflow_to_authoring_yaml(original_workflow)
        if persisted_workflow_yaml:
            LOG.warning(
                "Ember agent chat request had no workflow blocks; using persisted workflow YAML",
                workflow_permanent_id=chat_request.workflow_permanent_id,
                workflow_id=original_workflow.workflow_id,
                submitted_workflow_yaml_length=len(chat_request.workflow_yaml or ""),
                persisted_workflow_yaml_length=len(persisted_workflow_yaml),
                persisted_block_count=len(workflow_definition.blocks),
            )
            chat_request.workflow_yaml = strip_ember_yaml_headers(persisted_workflow_yaml) or ""
    if "proxy_location" in private_settings and chat_request.workflow_yaml:
        document = safe_load_no_dates(chat_request.workflow_yaml)
        document["proxy_location"] = private_settings["proxy_location"]
        chat_request.workflow_yaml = strip_ember_yaml_headers(dump_workflow_yaml(document)) or ""
    return private_settings


async def run_ember_turn(
    chat_request: EmberChatRequest,
    organization: Organization,
    raw_stream: EventSourceStream,
    *,
    resolve_api_key: Callable[[], Awaitable[str | None]],
    request_started_at: float,
    eval_case_header: str | None = None,
    eval_mode: EmberEvalMode | None = None,
    eval_entrypoint_url: str | None = None,
    eval_llm_overrides: EvalLLMOverrides | None = None,
    eval_cost_enabled: bool = False,
) -> None:
    """Run one Copilot turn and stream it to ``raw_stream``. On a mid-stream failure the workflow definition is
    rolled back to ``original_workflow`` so a half-persisted draft is not left behind."""
    stream = _FirstEventTimingStream(raw_stream, request_started_at, include_eval_cost=eval_cost_enabled)
    LOG.info(
        "Ember agent chat request",
        workflow_copilot_chat_id=chat_request.workflow_copilot_chat_id,
        workflow_permanent_id=chat_request.workflow_permanent_id,
        workflow_run_id=chat_request.workflow_run_id,
        **_ember_ingress_log_fields(chat_request.message),
        workflow_yaml_length=len(chat_request.workflow_yaml or ""),
        organization_id=organization.organization_id,
        product_action=chat_request.product_action,
    )

    # Canonical turn_id for the whole HTTP request. Generated before any
    # try-block so route-level error paths and the agent's TURN_START
    # envelope all carry the same identifier.
    turn_id = app.AGENT_FUNCTION.new_ember_turn_id()
    turn_id_for_log = turn_id
    route_exit: RouteExit = "error"
    turn_outcome_for_log: TurnOutcome | None = None
    failure_kind_for_log: str | None = None

    original_workflow: Workflow | None = None
    chat = None
    turn_started = False
    # Unconfirmed until resolution replaces them: a failure inside the lookup itself still reaches
    # recovery, which must not persist the user's row without the files they attached.
    new_attached_files = [
        EmberAttachedFile(file_id=file_id, filename="", available=False)
        for file_id in _normalized_attachment_ids(chat_request.attached_file_ids)
    ]
    # Snapshot before any write this turn — lets a recovery handler tell
    # "this turn's own write already superseded it" from "the write itself
    # is what failed", which agent_result.updated_workflow alone can't.
    proposed_workflow_at_turn_start: Any = None
    agent_result: AgentResult | None = None
    turn_ctx_sink: list[EmberContext] = []
    global_llm_context: str | None = None
    terminal_frame_emitted = False
    # Set before the shielded _finalise_normal_turn. A cancel arriving mid-write
    # raises at that await while the shielded write continues, so without this the
    # cancel handler would insert a second row for the same turn concurrently --
    # the read-then-create idempotency has no unique constraint to catch it.
    finalise_started = False
    # Set by ``_restore_workflow_definition`` itself, so it means the rollback landed rather
    # than that some finalizer tried one.
    canonical_rolled_back: list[bool] = [False]
    _CANONICAL_ROLLED_BACK.set(canonical_rolled_back)
    # Set by the finalizer once ``_commit_staged_workflow`` returns, so it means the commit
    # landed rather than that auto-accept was on when the turn started.
    staged_commit_landed: list[Workflow | None] = [None]
    _STAGED_COMMIT_LANDED.set(staged_commit_landed)
    cancel_watcher: asyncio.Task[None] | None = None
    current_code_available = False
    turn_index = 0
    effective_mode: PersistedEmberComposerMode | None = _effective_ember_build_mode(chat_request)
    prior_turn_outcome: TurnOutcome | None = None
    picker_canvas_fingerprint: str | None = None

    def capture_code_mode_opt_out_after_persist() -> None:
        if chat is None:
            return
        _capture_ember_code_mode_opt_out(
            prior_turn_outcome=prior_turn_outcome,
            to_mode=effective_mode,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            workflow_permanent_id=chat.workflow_permanent_id,
            organization_id=organization.organization_id,
            turn_id=turn_id,
        )

    # Released in the route's finally, after every post-agent write, so reconcile cannot mark the
    # row final while this handler can still write.
    finalisation_fence = contextlib.AsyncExitStack()
    ownership_claim: list[asyncio.Future[bool]] = []
    post_agent_writes: list[asyncio.Future[Any]] = []

    async def claim_turn_ownership() -> bool:
        if chat is None or not turn_started:
            return True
        await finalisation_fence.enter_async_context(
            app.DATABASE.workflow_params.hold_ember_turn_finalisation(chat.workflow_copilot_chat_id, turn_id)
        )
        owned = await _claim_turn_finalisation(chat, turn_id)
        if not owned:
            LOG.info(
                "Ember turn finished after reconcile claimed it; leaving its interrupted row final",
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                turn_id=turn_id,
            )
        return owned

    def turn_still_owned() -> Awaitable[bool]:
        # One claim per handler: a second concurrent acquire of the lock would wait on this one.
        if not ownership_claim:
            ownership_claim.append(asyncio.ensure_future(claim_turn_ownership()))
        return asyncio.shield(ownership_claim[0])

    async def turn_owned_or_left_to_reconcile() -> bool:
        # For error arms with nothing else to report: an unclaimed marker stays for reconcile.
        try:
            return await turn_still_owned()
        except Exception:
            LOG.warning("Could not claim the ember turn's finalisation", turn_id=turn_id, exc_info=True)
            return False

    def tracked_write(write: Coroutine[Any, Any, _T]) -> Awaitable[_T]:
        # Shielded writes outlive a cancelled handler; the finally waits for them before releasing the lock.
        task = asyncio.ensure_future(write)
        post_agent_writes.append(task)
        return asyncio.shield(task)

    async def _emit_unpersisted_failure(
        failure: RecoverableFailure,
        *,
        failure_kind: EmberFailureKind,
        writer_exc: BaseException,
    ) -> None:
        """Terminal frame for a turn whose own row could not be written.

        ``exc_info`` is the writer's failure; the ``diagnosed_`` fields name what failed the turn.
        """
        nonlocal failure_kind_for_log, route_exit, terminal_frame_emitted
        route_exit = "error"
        failure_kind_for_log = failure.failure_kind
        LOG.exception(
            "Ember could not persist this turn's terminal row",
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id if chat is not None else None,
            diagnosed_failure_kind=failure.failure_kind,
            diagnosed_internal_error_id=failure.internal_error_id,
            diagnosed_exception_type=failure.exception_type,
            writer_exception_type=type(writer_exc).__name__,
        )
        terminal_frame_emitted = True
        await stream.send(
            EmberStreamErrorUpdate(
                type=EmberStreamMessageType.ERROR,
                error=format_recoverable_failure_reply(failure),
                failure_kind=failure_kind,
                turn_id=turn_id,
                narrative_summary=None,
            )
        )

    async def _recover_from_route_exception(
        exc: BaseException,
        *,
        restore_log_context: str,
        translated_log_message: str,
        none_chat_log_message: str,
        none_chat_user_message: str,
        failure_kind: EmberFailureKind,
    ) -> None:
        """Shared by the LLMProviderError and generic Exception handlers below —
        only their log/user-facing strings and failure kind differ."""
        nonlocal failure_kind_for_log, route_exit, terminal_frame_emitted, turn_outcome_for_log
        route_exit = "error"
        failure_kind_for_log = failure_kind
        database_down = any(isinstance(item, DatabaseConnectionUnavailableError) for item in iter_exception_chain(exc))
        claim_failure: Exception | None = None
        if not database_down:
            try:
                if not await turn_still_owned():
                    return
            except Exception as error:
                claim_failure = error
        if database_down or claim_failure is not None:
            # Rolling the workflow back and writing the reply are both database work, against a
            # database that just exhausted a full reconnection budget. Report what is already
            # known rather than spending more of the caller's wait on writes that cannot land;
            # the pending turn is left for reconcile-on-read.
            #
            # A rollback this turn actually completed is the only thing that makes the agent's
            # edits gone; a finalizer that attempted one and failed leaves them in place, and
            # during an outage that is the likely shape. The staged commit is the normal
            # finalizer's alone, and a staged turn leaves ``workflow_was_persisted`` false even
            # after committing, so it has to be read separately or the reply denies a change the
            # user can see.
            committed_staged = _staged_commit_landed()
            rolled_back = canonical_rolled_back[0]
            persisted_directly = agent_result is not None and agent_result.workflow_was_persisted and not rolled_back
            failure = build_recoverable_failure(
                exc,
                workflow_modified=committed_staged or persisted_directly,
            )
            await _emit_unpersisted_failure(
                failure,
                failure_kind=failure_kind,
                writer_exc=claim_failure or exc,
            )
            return
        restored = chat is not None and _should_restore_persisted_workflow(
            chat.auto_accept,
            agent_result,
        )
        restore_failed = False
        if restored:
            try:
                await _restore_workflow_definition(
                    _rollback_target(original_workflow, agent_result), organization.organization_id
                )
            except Exception:
                LOG.warning(
                    f"Workflow restore failed inside {restore_log_context}",
                    organization_id=organization.organization_id,
                    exc_info=True,
                )
                restore_failed = True
        if chat is not None:
            # A landed staged commit modified the workflow even though it leaves
            # workflow_was_persisted False; the receipt below and the stale-card clear both
            # depend on that.
            workflow_modified = (
                agent_result is not None and agent_result.workflow_was_persisted and not restored
            ) or _staged_commit_landed()
            # Pre-bake restored here: the recovered AgentResult has workflow_was_persisted=False,
            # so _persist_proposed_workflow_state's own restored check would always read False.
            recovered_result, failure = _build_recoverable_route_agent_result(
                exc,
                workflow_modified=workflow_modified,
                # agent_result is the real completed result when the exception hit AFTER
                # run_copilot_agent returned (e.g. mid-finalisation) — honor its own
                # explicit clear decision the same way the non-recovery path does.
                clear_proposed_workflow=(
                    (restored and not chat_request.keep_pending_proposal)
                    or workflow_modified
                    or getattr(agent_result, "clear_proposed_workflow", False)
                    # A failed rollback leaves canonical's true state unverified — don't
                    # honor keep_pending_proposal against an assumption that didn't hold.
                    or restore_failed
                    # Compares against the turn-start snapshot, not agent_result.updated_workflow:
                    # that field only means a write was ATTEMPTED, not that it SUCCEEDED — if the
                    # write itself is what raised, chat.proposed_workflow never changed and an
                    # older, legitimately keep_pending_proposal-protected proposal must survive.
                    or chat.proposed_workflow is not proposed_workflow_at_turn_start
                ),
                authoring_barred=agent_result is not None and agent_result.authoring_barred,
                global_llm_context=global_llm_context,
                turn_id=turn_id,
                turn_index=turn_index,
                prior_turn_outcome=prior_turn_outcome,
                executed_block_fingerprints=_turn_receipts(agent_result, turn_ctx_sink),
            )
            recovered_result.turn_outcome = _with_current_ember_code_mode_metadata(
                recovered_result.turn_outcome,
                effective_mode=effective_mode,
                code_available=current_code_available,
                turn_id=turn_id,
            )
            failure_kind_for_log = failure.failure_kind
            turn_outcome_for_log = recovered_result.turn_outcome
            if agent_result is not None:
                # Without this turn's candidate token the recovered result reads as owning whatever
                # the row holds now, so its clear would take a candidate another turn published.
                recovered_result.proposal_owner_turn_id = agent_result.proposal_owner_turn_id
                recovered_result.proposal_revision = agent_result.proposal_revision
                recovered_result.proposal_adopted = agent_result.proposal_adopted
            elif turn_ctx_sink and turn_ctx_sink[0].proposal_adopted:
                recovered_result.proposal_adopted = True
            LOG.error(
                translated_log_message,
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                failure_kind=failure.failure_kind,
                internal_error_id=failure.internal_error_id,
                exception_type=failure.exception_type,
                exc_info=True,
            )
            opener_is_server_authored = _turn_opener_sender(chat_request) == EmberChatSender.PRODUCT
            recovery_chat_request = (
                chat_request
                if turn_started or opener_is_server_authored
                else chat_request.model_copy(update={"message": UNSCREENED_MESSAGE_PLACEHOLDER})
            )
            try:
                await tracked_write(
                    _finalise_normal_turn(
                        stream=stream,
                        chat=chat,
                        organization_id=organization.organization_id,
                        original_workflow=original_workflow,
                        chat_request=recovery_chat_request,
                        agent_result=recovered_result,
                        turn_id=turn_id,
                        user_row_already_persisted=turn_started,
                        # Only a turn that never started writes the user row here, and it must
                        # keep the files the normal start would have saved with it.
                        attached_files=new_attached_files,
                        picker_canvas_fingerprint=picker_canvas_fingerprint,
                    )
                )
            except Exception as writer_exc:
                # The writer reads history too, so an outage that caused ``exc`` can take this
                # recovery down with it. Report the cause already diagnosed rather than letting
                # a second failure replace it with an unattributed one.
                await _emit_unpersisted_failure(failure, failure_kind=failure_kind, writer_exc=writer_exc)
                return
            terminal_frame_emitted = True
            capture_code_mode_opt_out_after_persist()
        else:
            LOG.error(
                none_chat_log_message,
                organization_id=organization.organization_id,
                error=str(exc),
                exc_info=True,
            )
            terminal_frame_emitted = True
            await stream.send(
                EmberStreamErrorUpdate(
                    type=EmberStreamMessageType.ERROR,
                    error=none_chat_user_message,
                    failure_kind=failure_kind,
                    turn_id=turn_id,
                    narrative_summary=None,
                )
            )

    # Single-element list used as a closure flag (mutable bool by reference).
    # The watcher sets [0] = True before issuing handler_task.cancel() so the
    # except CancelledError block can distinguish a user-driven cancel from
    # operational cancels (server shutdown / deploy drain) and only persist
    # a stop-report chat row in the user case.
    user_cancel_observed: list[bool] = [False]
    # Which gesture asked for it, when the client said; None for a legacy
    # client or a cancel that named no source.
    user_cancel_source: list[EmberCancelSource | None] = [None]

    try:
        await stream.send(
            EmberProcessingUpdate(
                type=EmberStreamMessageType.PROCESSING_UPDATE,
                status="Processing...",
                timestamp=datetime.now(UTC),
            )
        )

        chat = await _get_or_create_ember_chat(
            organization_id=organization.organization_id,
            workflow_permanent_id=chat_request.workflow_permanent_id,
            workflow_copilot_chat_id=chat_request.workflow_copilot_chat_id,
        )
        proposed_workflow_at_turn_start = chat.proposed_workflow
        chat_request.workflow_copilot_chat_id = chat.workflow_copilot_chat_id
        if (principal := get_request_principal()) is not None and principal.unattended:
            # Nobody is watching this turn, so nothing it drafts is saved as the user's own save.
            chat.auto_accept = False
        superseded_turns = await _turns_a_new_turn_supersedes(
            app.AGENT_FUNCTION.ember_cancel_signals(),
            organization.organization_id,
            chat.workflow_copilot_chat_id,
            chat.pending_turns.values(),
            turn_id,
            chat_request.cancel_token,
        )
        # A client's own check for a running turn can race another client's start; this refusal can't.
        if chat_request.refuse_if_turn_running and superseded_turns:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=EMBER_TURN_RUNNING_REFUSED)
        await _require_control_of_superseded_turns(organization.organization_id, superseded_turns)
        # Before any await that could raise into the recovery writer: that writer opens the row
        # with the product sender, so the caller's prose must already be gone.
        await _apply_diagnose_run_action(
            chat_request,
            organization_id=chat.organization_id,
            workflow_permanent_id=chat.workflow_permanent_id,
        )
        chat_request.audio_artifact_id = await _validate_ember_audio_artifact_id(
            audio_artifact_id=chat_request.audio_artifact_id,
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        )

        chat_messages = await app.DATABASE.workflow_params.get_ember_chat_messages(
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        )
        turn_attached_files = await _resolve_ember_attached_files(
            file_ids=_turn_attachment_ids(chat_request, chat_messages),
            organization_id=organization.organization_id,
            known_filenames=_attachment_filenames_from_history(chat_messages),
            known_video_safety_statuses=_attachment_video_safety_statuses_from_history(chat_messages),
            known_video_processing_statuses=_attachment_video_processing_statuses_from_history(chat_messages),
            known_video_evidence=_attachment_video_evidence_from_history(chat_messages),
        )
        new_attached_files = [
            attached for attached in turn_attached_files if attached.file_id in set(chat_request.attached_file_ids)
        ]
        prior_turn_outcome = _latest_assistant_turn_outcome(chat_messages)
        ember_config = await _resolve_ember_request_config(
            organization.organization_id,
            chat_request,
        )
        current_code_available = ember_config.code_block_available
        effective_mode = "code" if ember_config.effective_code_block_mode else _effective_ember_build_mode(chat_request)
        global_llm_context = _prior_global_llm_context(chat_messages)

        original_workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=chat_request.workflow_permanent_id,
            organization_id=organization.organization_id,
        )

        if not original_workflow:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found")

        chat_request.workflow_id = original_workflow.workflow_id
        persisted_workflow_yaml = _run_grant_workflow_yaml(original_workflow)

        submitted_private_settings = private_workflow_settings_from_yaml(chat_request.workflow_yaml)
        account_pick_test = _account_pick_test_promotion(
            prior_turn_outcome, chat_request, chat.proposed_workflow, original_workflow
        )
        if account_pick_test is not None:
            chat_request.product_action = "test_end_to_end"
            chat_request.selected_connected_account_id = account_pick_test.connection_id
        canvas_rename: tuple[str, str] | None = None
        if chat_request.product_action == "test_end_to_end":
            # Read before the Test action and the blockless fallback replace the submitted canvas.
            test_canvas_yaml = chat_request.workflow_yaml
            picker_canvas_fingerprint = next(
                iter(
                    ember_canvas_fingerprints(
                        chat_request.workflow_yaml,
                        inherited_proxy_location=original_workflow.proxy_location,
                        inherited_code_version=original_workflow.code_version,
                        editor_settings_digest=chat_request.editor_settings_digest,
                    )
                ),
                None,
            )
        proposal_context = EmberContext(
            organization_id=organization.organization_id,
            workflow_id=original_workflow.workflow_id,
            workflow_permanent_id=chat.workflow_permanent_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            workflow_yaml=None
            if chat_request.product_action == "test_end_to_end"
            else strip_ember_yaml_headers(chat_request.workflow_yaml),
            persisted_workflow_yaml=persisted_workflow_yaml,
            saved_workflow=original_workflow,
            browser_session_id=None,
            stream=stream,
        )
        validated_pending = await _validated_pending_workflow_proposal(
            proposal_context,
            required_workflow_run_id=chat_request.workflow_run_id
            if chat_request.product_action == "diagnose_run"
            else None,
        )
        validated_proposal = validated_pending[0] if validated_pending is not None else None
        blockless_fallback = _blockless_submission_fallback(
            proposed_workflow=validated_proposal,
            submitted_workflow_yaml=chat_request.workflow_yaml,
        )
        if blockless_fallback is not None and chat.proposed_workflow is not None:
            chat_request.workflow_yaml = blockless_fallback

        # Provenance is server-owned on every turn, so a client-sent value can never label a
        # human pick as server-derived; only the action below sets it true.
        chat_request.selected_connected_account_from_pending_proposal = False
        chat_request.test_click_approved = False

        if chat_request.product_action == "test_end_to_end":
            if validated_proposal is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="No pending proposal to test end to end.",
                )
            _stamp_test_click_approval(chat_request, validated_proposal, account_pick_test)
            canvas_rename = proposal_canvas_rename(
                test_canvas_yaml, validated_proposal[EMBER_PROPOSAL_YAML_KEY], original_workflow.title
            )
            _apply_test_end_to_end_action(
                chat_request, validated_proposal[EMBER_PROPOSAL_YAML_KEY], write_receipt=account_pick_test is None
            )
            # The Test action runs the proposal under its own settings, never the editor's.
            submitted_private_settings = {}

        await stream.send(
            EmberProcessingUpdate(
                type=EmberStreamMessageType.PROCESSING_UPDATE,
                status="Thinking...",
                timestamp=datetime.now(UTC),
            )
        )

        # No early exit on disconnect (SKY-8986): the agent runs to
        # completion even after the SSE stream drops so its reply is
        # persisted to the chat history and visible after reconnect.

        private_workflow_settings = _ensure_ember_workflow_yaml(
            chat_request,
            original_workflow,
            persisted_workflow_yaml=persisted_workflow_yaml,
            submitted_private_settings=submitted_private_settings,
        )

        prior_ember_workflow_yaml = _prior_ember_workflow_yaml(
            proposed_workflow=validated_proposal,
            persisted_workflow_yaml=persisted_workflow_yaml,
        )
        prior_executed_block_fingerprints = _assistant_execution_receipts(chat_messages, validated_proposal)

        llm_api_handler = await _resolve_ember_agent_handler(
            chat_request.workflow_permanent_id, organization.organization_id
        )
        raw_secret_safety_handler = await resolve_raw_secret_safety_handler(
            chat_request.workflow_permanent_id,
            organization.organization_id,
        )
        api_key = await resolve_api_key()

        if not api_key:
            failure_kind_for_log = "configuration"
            LOG.warning(
                "Ember cannot resolve an org API token; refusing to start the agent",
                organization_id=organization.organization_id,
                workflow_permanent_id=chat.workflow_permanent_id,
            )
            # Mark the terminal frame before sending so a send failure cannot
            # trigger a second terminal frame from the outer exception handler.
            terminal_frame_emitted = True
            await stream.send(
                EmberStreamErrorUpdate(
                    type=EmberStreamMessageType.ERROR,
                    error="Ember is not configured for this organization. Contact support.",
                    failure_kind="configuration",
                    turn_id=turn_id,
                    narrative_summary=None,
                )
            )
            return

        # Zero-based turn ordinal. The current user message has not been
        # appended to chat_messages at this point, so ``sum(...)`` already
        # counts only prior user turns and equals the index of the
        # about-to-start turn.
        turn_index = sum(1 for m in chat_messages if m.sender in TURN_OPENER_SENDERS)

        # Prefer the FE-submitted yaml — canonical still has 0 blocks
        # mid-iteration before Accept and would mis-classify the chip.
        prior_block_count: int | None = None
        submitted_count = _workflow_yaml_block_count(chat_request.workflow_yaml)
        if submitted_count > 0:
            prior_block_count = submitted_count
        elif original_workflow is not None and original_workflow.workflow_definition is not None:
            prior_block_count = len(original_workflow.workflow_definition.blocks or [])

        registered_before: list[EmberPendingTurn] = []
        try:
            pending_user_message = await app.DATABASE.workflow_params.start_ember_turn(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                pending_turn=EmberPendingTurn(
                    turn_id=turn_id,
                    started_at=datetime.now(UTC),
                    cancel_token=chat_request.cancel_token,
                    question_client_grace_seconds=int(DETACHED_QUESTION_CLIENT_GRACE.total_seconds())
                    if chat_request.client_detached
                    else None,
                    starter_user_id=human_user_id(get_request_principal(), organization.organization_id),
                    request_browser_allocations=EmberRequestBrowserAllocations(
                        organization_id=organization.organization_id,
                        workflow_permanent_id=chat.workflow_permanent_id,
                        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                        turn_id=turn_id,
                        request_cancel_token=chat_request.cancel_token,
                        allocations=[],
                        recording_incomplete=False,
                        truncated=False,
                    )
                    if eval_llm_overrides is not None
                    else None,
                    pre_turn_workflow=original_workflow.model_dump(mode="json"),
                    pre_turn_requested_by=original_workflow.requested_by,
                    pre_turn_proposed_workflow=proposed_workflow_at_turn_start,
                    keep_pending_proposal=chat_request.keep_pending_proposal,
                    copilot_effective_mode=effective_mode,
                    copilot_code_available=current_code_available,
                    idempotency_digest=_ember_idempotency_digest(
                        organization.organization_id,
                        chat.workflow_copilot_chat_id,
                        chat_request.idempotency_key,
                    ),
                ),
                # The safety screen runs inside the agent guardrail, so user prose starts as a
                # placeholder; a product opener is saved as its final receipt.
                user_message=_turn_opener_message_for_persistence(
                    chat_request,
                    canonical_message=UNSCREENED_MESSAGE_PLACEHOLDER,
                ),
                audio_artifact_id=chat_request.audio_artifact_id,
                attached_files=new_attached_files,
                sender=_turn_opener_sender(chat_request),
                cancelled_tokens=_cancelled_tokens(
                    app.AGENT_FUNCTION.ember_cancel_signals(), organization.organization_id
                )
                if chat_request.refuse_if_turn_running
                else None,
                registered_before=registered_before,
            )
        except EmberTurnRunningError:
            route_exit = "refused"
            terminal_frame_emitted = True
            await stream.send(
                EmberStreamErrorUpdate(
                    type=EmberStreamMessageType.ERROR,
                    error=EMBER_TURN_RUNNING_REFUSED,
                    narrative_summary=None,
                )
            )
            return
        except DuplicateEmberTurnError as exc:
            route_exit = "duplicate"
            turn_id_for_log = exc.turn_id
            terminal_frame_emitted = True
            LOG.info(
                "Ember duplicate turn rejected",
                organization_id=organization.organization_id,
                workflow_permanent_id=chat_request.workflow_permanent_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                turn_id=exc.turn_id,
            )
            await stream.send(
                EmberStreamErrorUpdate(
                    type=EmberStreamMessageType.ERROR,
                    error="That account selection is already being processed.",
                    turn_id=exc.turn_id,
                    narrative_summary=None,
                )
            )
            return
        turn_started = True

        # Cancellation becomes user-actionable only after the durable safe opener exists.
        # This ordering closes the race where Stop could otherwise persist the unscreened
        # request while starting the turn.
        cancel_signals = app.AGENT_FUNCTION.ember_cancel_signals()
        if cancel_signals is not None and not chat_request.refuse_if_turn_running:
            # A turn that registered between the chat load and this insert is stopped too, if this caller may.
            known = {entry.turn_id for entry in superseded_turns}
            superseded_turns += [
                entry
                for entry in await _turns_a_new_turn_supersedes(
                    cancel_signals,
                    organization.organization_id,
                    chat.workflow_copilot_chat_id,
                    registered_before,
                    turn_id,
                    chat_request.cancel_token,
                )
                if entry.turn_id not in known
                and await _ember_control_allowed(organization.organization_id, entry.starter_user_id, "cancel")
            ]
        if cancel_signals is not None:
            await _stop_older_live_turns(cancel_signals, organization.organization_id, chat, turn_id, superseded_turns)
        if chat_request.cancel_token and cancel_signals is not None:
            handler_task = asyncio.current_task()
            if handler_task is not None:
                cancel_watcher = asyncio.create_task(
                    _watch_for_cancel(
                        cancel_signals,
                        organization.organization_id,
                        chat_request.cancel_token,
                        handler_task,
                        user_cancel_observed,
                        user_cancel_source,
                    )
                )

        async def persist_canonical_user_message(content: str) -> None:
            await app.DATABASE.workflow_params.replace_ember_chat_message(
                organization_id=organization.organization_id,
                workflow_copilot_chat_message_id=pending_user_message.workflow_copilot_chat_message_id,
                content=_turn_opener_message_for_persistence(chat_request, canonical_message=content),
                global_llm_context=None,
                turn_outcome=None,
                narrative_payload=None,
            )

        async def persist_unsafe_video_file_ids(file_ids: frozenset[str]) -> None:
            await app.DATABASE.workflow_params.mark_ember_video_attachments_unsafe(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                file_ids=file_ids,
            )

        async def persist_too_long_video_file_ids(file_ids: frozenset[str]) -> None:
            await app.DATABASE.workflow_params.mark_ember_video_attachments_too_long(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                file_ids=file_ids,
            )

        async def persist_video_evidence_artifacts(
            artifacts: dict[str, EmberVideoEvidenceArtifact],
        ) -> None:
            await app.DATABASE.workflow_params.persist_ember_video_evidence_artifacts(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                artifacts=artifacts,
            )

        async def persist_browser_allocation(allocation_id: str, browser_session_id: str | None) -> None:
            await app.DATABASE.workflow_params.record_ember_browser_allocation(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                workflow_permanent_id=chat.workflow_permanent_id,
                turn_id=turn_id,
                request_cancel_token=chat_request.cancel_token,
                allocation_id=allocation_id,
                browser_session_id=browser_session_id,
            )

        with _bind_ember_session_id(chat):
            agent_result = await run_ember_agent(
                stream=stream,
                organization_id=organization.organization_id,
                chat_request=chat_request,
                chat_history=convert_to_history_messages(chat_messages[-CHAT_HISTORY_CONTEXT_MESSAGES:]),
                prior_user_messages=convert_to_history_messages(chat_messages),
                attached_files=turn_attached_files,
                global_llm_context=global_llm_context,
                llm_api_handler=llm_api_handler,
                raw_secret_safety_handler=raw_secret_safety_handler,
                api_key=api_key,
                config=ember_config,
                turn_index=turn_index,
                turn_id=turn_id,
                prior_ember_workflow_yaml=prior_ember_workflow_yaml,
                prior_block_count=prior_block_count,
                stored_completion_criteria=None,
                prior_turn_outcome=prior_turn_outcome,
                persist_canonical_user_message=persist_canonical_user_message,
                persist_unsafe_video_file_ids=persist_unsafe_video_file_ids,
                persist_too_long_video_file_ids=persist_too_long_video_file_ids,
                persist_video_evidence_artifacts=persist_video_evidence_artifacts,
                browser_allocation_recorder=(persist_browser_allocation if eval_llm_overrides is not None else None),
                persisted_workflow_yaml=persisted_workflow_yaml,
                saved_workflow=original_workflow,
                opening_workflow_title=original_workflow.title,
                proposal_canvas_rename=canvas_rename,
                prior_executed_block_fingerprints=prior_executed_block_fingerprints,
                eval_capture_case_id=eval_case_header if settings.ENV == "local" else None,
                eval_mode=eval_mode,
                eval_entrypoint_url=eval_entrypoint_url,
                auto_accept=chat.auto_accept,
                private_workflow_settings=private_workflow_settings,
                running_browser_session_id=selected_running_browser_id(chat_messages),
                ctx_sink=turn_ctx_sink,
            )

        agent_result.turn_outcome = _with_current_ember_code_mode_metadata(
            agent_result.turn_outcome,
            effective_mode=effective_mode,
            code_available=current_code_available,
            turn_id=turn_id,
        )
        turn_outcome_for_log = agent_result.turn_outcome

        if getattr(agent_result, "cancelled", False):
            route_exit = "cancelled"
            # The agent absorbed the CancelledError and returned a result
            # carrying ``workflow_was_persisted`` so rollback proceeds normally.
            # Nobody pressed Stop on a cancellation the user never asked for, so
            # that turn is recorded as interrupted rather than as their intent.
            # Set before the shielded write for the same reason as the success path below.
            finalise_started = True
            cancelled_agent_result = agent_result

            async def persist_cancel_if_owned() -> bool:
                nonlocal terminal_frame_emitted
                if not await turn_still_owned():
                    return False
                await _persist_cancel_turn(
                    stream=stream,
                    chat=chat,
                    organization_id=organization.organization_id,
                    original_workflow=original_workflow,
                    user_message=chat_request.message,
                    agent_result=cancelled_agent_result,
                    audio_artifact_id=chat_request.audio_artifact_id,
                    turn_id=turn_id,
                    keep_pending_proposal=chat_request.keep_pending_proposal,
                    user_row_already_persisted=turn_started,
                    sender=_turn_opener_sender(chat_request),
                    record_as_interrupted=not user_cancel_observed[0],
                    cancel_source=user_cancel_source[0],
                    effective_mode=effective_mode,
                    code_available=current_code_available,
                    request_cancel_token=chat_request.cancel_token,
                )
                # Set inside the shield: a cancelled handler skips the line after its await,
                # and the finally would send a second, false terminal frame.
                terminal_frame_emitted = True
                return True

            if not await tracked_write(persist_cancel_if_owned()):
                return
            capture_code_mode_opt_out_after_persist()
            LOG.info(
                "Ember agent turn cancelled",
                workflow_copilot_chat_id=chat_request.workflow_copilot_chat_id,
                workflow_permanent_id=chat_request.workflow_permanent_id,
                turn_id=turn_id,
                user_cancel_observed=user_cancel_observed[0],
                cancel_source=user_cancel_source[0],
            )
            return

        # Atomic finalisation — a late cancel that fires here cannot tear
        # the success-path writes apart mid-way (no half-written turn,
        # no duplicate user/AI rows). The ownership claim sits inside the
        # shield for the same reason.
        finalise_started = True
        finalised_agent_result = agent_result

        async def finalise_if_owned() -> bool:
            nonlocal terminal_frame_emitted
            if not await turn_still_owned():
                return False
            await _finalise_normal_turn(
                stream=stream,
                chat=chat,
                organization_id=organization.organization_id,
                original_workflow=original_workflow,
                chat_request=chat_request,
                agent_result=finalised_agent_result,
                turn_id=turn_id,
                user_row_already_persisted=turn_started,
                picker_canvas_fingerprint=picker_canvas_fingerprint,
            )
            terminal_frame_emitted = True
            return True

        if not await tracked_write(finalise_if_owned()):
            return
        capture_code_mode_opt_out_after_persist()
        route_exit = "completed"
    except DemonstrationRejection as rejection:
        if turn_started:
            await _recover_from_route_exception(
                rejection,
                restore_log_context="demonstration replay handler",
                translated_log_message="Demonstration replay refusal translated to recoverable Ember reply",
                none_chat_log_message="Demonstration replay refused after the Ember turn started",
                none_chat_user_message=rejection.detail,
                failure_kind="server",
            )
            return
        route_exit = "refused"
        terminal_frame_emitted = True
        LOG.warning(
            "Ember demonstration replay claim refused",
            status_code=rejection.status_code,
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=(
                chat.workflow_copilot_chat_id if chat is not None else chat_request.workflow_copilot_chat_id
            ),
            turn_id=turn_id,
        )
        await stream.send(
            EmberStreamErrorUpdate(
                type=EmberStreamMessageType.ERROR,
                error=rejection.detail,
                failure_kind=None,
                turn_id=turn_id,
                narrative_summary=None,
            )
        )
    except HTTPException as exc:
        failure_kind_for_log = _http_exception_failure_kind(exc)
        http_exception_log = LOG.error if exc.status_code >= 500 else LOG.warning
        http_exception_log(
            "Ember turn failed with HTTPException",
            status_code=exc.status_code,
            detail=exc.detail,
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=(
                chat.workflow_copilot_chat_id if chat is not None else chat_request.workflow_copilot_chat_id
            ),
            turn_id=turn_id,
            workflow_permanent_id=chat_request.workflow_permanent_id,
            exc_info=exc.status_code >= 500,
        )
        if (
            chat is not None
            and _should_restore_persisted_workflow(
                chat.auto_accept,
                agent_result,
            )
            and await turn_owned_or_left_to_reconcile()
        ):
            try:
                await _restore_workflow_definition(
                    _rollback_target(original_workflow, agent_result), organization.organization_id
                )
            except Exception:
                LOG.warning(
                    "Workflow restore failed inside HTTPException handler",
                    organization_id=organization.organization_id,
                    exc_info=True,
                )
        terminal_frame_emitted = True
        await stream.send(
            EmberStreamErrorUpdate(
                type=EmberStreamMessageType.ERROR,
                error=exc.detail,
                failure_kind=failure_kind_for_log,
                turn_id=turn_id,
                narrative_summary=None,
            )
        )
    except LLMProviderError as exc:
        await _recover_from_route_exception(
            exc,
            restore_log_context="LLMProviderError handler",
            translated_log_message="LLM provider error translated to recoverable Ember reply",
            none_chat_log_message="LLM provider error (Ember)",
            none_chat_user_message="Failed to process your request. Please try again.",
            failure_kind="provider",
        )
    except asyncio.CancelledError:
        route_exit = "cancelled"
        turn_outcome_for_log = agent_result.turn_outcome if agent_result is not None else None
        if not await turn_owned_or_left_to_reconcile():
            raise
        if chat is not None and _should_restore_persisted_workflow(
            chat.auto_accept,
            agent_result,
        ):
            try:
                await tracked_write(
                    _restore_workflow_definition(
                        _rollback_target(original_workflow, agent_result), organization.organization_id
                    )
                )
            except Exception:
                LOG.warning(
                    "Workflow restore failed inside cancel-error handler",
                    organization_id=organization.organization_id,
                    exc_info=True,
                )
        if user_cancel_observed[0] and chat is not None and agent_result is None:
            # No agent_result reached the route: the cancel landed before the agent started or after it
            # built its ctx, so receipts come from the ctx sink and rollback is skipped.
            try:
                await tracked_write(
                    _persist_cancel_turn(
                        stream=stream,
                        chat=chat,
                        organization_id=organization.organization_id,
                        original_workflow=None,
                        user_message=chat_request.message,
                        agent_result=None,
                        audio_artifact_id=chat_request.audio_artifact_id,
                        turn_id=turn_id,
                        keep_pending_proposal=chat_request.keep_pending_proposal,
                        prior_global_llm_context=global_llm_context,
                        user_row_already_persisted=turn_started,
                        cancel_source=user_cancel_source[0],
                        sender=_turn_opener_sender(chat_request),
                        effective_mode=effective_mode,
                        code_available=current_code_available,
                        request_cancel_token=chat_request.cancel_token,
                        ctx_sink=turn_ctx_sink,
                    )
                )
            except Exception as writer_exc:
                # This handler has no sibling: the route-level ``except Exception`` is its peer,
                # so without this the stop report dies with no attributable frame at all.
                await _emit_unpersisted_failure(
                    build_recoverable_failure(writer_exc, workflow_modified=False),
                    failure_kind="server",
                    writer_exc=writer_exc,
                )
                return
            terminal_frame_emitted = True
            LOG.info(
                "Ember agent cancelled by user before returning a result",
                workflow_copilot_chat_id=chat_request.workflow_copilot_chat_id,
                workflow_permanent_id=chat_request.workflow_permanent_id,
                turn_id=turn_id,
                cancel_source=user_cancel_source[0],
            )
            return
        else:
            # Operational cancel (worker shutdown, deploy drain). Don't manufacture
            # a stop-report chat row — chat history should not record an
            # operational cancel as user intent. When finalisation already started,
            # its shielded write owns this turn's row and wins; if it dies before
            # committing, the pending turn is left for reconcile-on-read to recover.
            LOG.info(
                "Ember agent task cancelled (operational or post-finalisation)",
                workflow_copilot_chat_id=chat_request.workflow_copilot_chat_id,
                workflow_permanent_id=chat_request.workflow_permanent_id,
                turn_id=turn_id,
                user_cancel_observed=user_cancel_observed[0],
                finalise_started=finalise_started,
            )
            if chat is not None and turn_started and not finalise_started:
                # Shielded so the row lands even though this await re-raises the
                # cancellation immediately; nothing may follow it in this branch.
                # A write that cannot reach the database leaves the pending turn for
                # reconcile-on-read; the cancellation still has to propagate.
                with contained_effect(
                    "interrupted-turn row for an operational cancel",
                    workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                    turn_id=turn_id,
                ):
                    await tracked_write(
                        _persist_interrupted_turn(
                            chat,
                            turn_id,
                            facts=_interruption_facts(
                                chat,
                                original_workflow,
                                agent_result,
                                authored_edits_saved=None,
                            ),
                            user_message=chat_request.message,
                            user_row_already_persisted=turn_started,
                            sender=_turn_opener_sender(chat_request),
                            effective_mode=effective_mode,
                            code_available=current_code_available,
                            request_cancel_token=chat_request.cancel_token,
                            executed_block_fingerprints=_turn_receipts(agent_result, turn_ctx_sink),
                            running_browser=turn_ctx_sink[0].running_browser_record if turn_ctx_sink else None,
                        )
                    )
            raise
    except Exception as exc:
        await _recover_from_route_exception(
            exc,
            restore_log_context="generic-error handler",
            translated_log_message="Unexpected Ember error translated to recoverable reply",
            none_chat_log_message="Unexpected error in Ember",
            none_chat_user_message="An error occurred. Please try again.",
            failure_kind="server",
        )
    finally:
        try:
            # A cancelled handler reaches here while its shielded writes still run. A further cancel
            # must not cut the wait short, or the lock drops under a live write; it is re-raised below.
            cancelled_while_waiting = False
            for pending_write in (*ownership_claim, *post_agent_writes):
                while not pending_write.done():
                    try:
                        await asyncio.shield(pending_write)
                    except asyncio.CancelledError:
                        cancelled_while_waiting = cancelled_while_waiting or not pending_write.done()
                    except Exception:
                        break
            try:
                await finalisation_fence.aclose()
            except Exception:
                with contained_effect("ember turn finalisation lock release failure", turn_id=turn_id):
                    LOG.warning("Could not release the ember turn finalisation lock", turn_id=turn_id, exc_info=True)
            if cancel_watcher is not None and not cancel_watcher.done():
                cancel_watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await cancel_watcher
            await _ensure_terminal_frame(
                stream,
                terminal_frame_emitted,
                turn_id=turn_id,
                organization_id=organization.organization_id,
                workflow_permanent_id=chat_request.workflow_permanent_id,
                workflow_copilot_chat_id=(
                    chat.workflow_copilot_chat_id if chat is not None else chat_request.workflow_copilot_chat_id
                ),
            )
            if eval_mode == EmberEvalMode.BROWSER_ABLATION and agent_result is not None:
                metadata = agent_result.browser_ablation_metadata
                browser_session_id = metadata.get("browser_session_id") if isinstance(metadata, dict) else None
                if isinstance(browser_session_id, str) and browser_session_id:
                    await close_browser_session_quietly(
                        organization.organization_id,
                        browser_session_id,
                        reason=BrowserSessionCloseReason.user_requested,
                    )
            if cancelled_while_waiting:
                raise asyncio.CancelledError
        finally:
            with contained_effect("ember turn outcome log"):
                LOG.info(
                    "Ember turn outcome",
                    organization_id=organization.organization_id,
                    workflow_permanent_id=chat_request.workflow_permanent_id,
                    workflow_copilot_chat_id=(
                        chat.workflow_copilot_chat_id if chat is not None else chat_request.workflow_copilot_chat_id
                    ),
                    turn_id=turn_id_for_log,
                    route_exit=route_exit,
                    product_action=chat_request.product_action,
                    terminal_reason=(
                        turn_outcome_for_log.terminal_reason if turn_outcome_for_log is not None else None
                    ),
                    response_kind=(turn_outcome_for_log.response_kind if turn_outcome_for_log is not None else None),
                    failure_kind=failure_kind_for_log,
                    proposal_disposition=(
                        _proposal_disposition(agent_result)
                        if route_exit == "completed" and agent_result is not None
                        else None
                    ),
                    duration_seconds=time.monotonic() - request_started_at,
                    first_event_seconds=stream.first_event_seconds,
                )


async def _new_ember_chat_post(
    request: Request,
    chat_request: EmberChatRequest,
    organization: Organization,
    *,
    eval_mode: EmberEvalMode | None = None,
    eval_entrypoint_url: str | None = None,
    eval_llm_overrides: EvalLLMOverrides | None = None,
    eval_cost_enabled: bool = False,
) -> EventSourceResponse:
    """Run the OpenAI Agents SDK copilot and
    streams responses in the same SSE shape the frontend consumes. On
    mid-stream failure (HTTPException, LLMProviderError, asyncio.CancelledError,
    or unexpected exception), rolls the workflow definition back to
    ``original_workflow`` via ``_restore_workflow_definition`` to avoid leaving
    a half-persisted draft.
    """
    request_started_at = time.monotonic()
    eval_case_header = request.headers.get("x-ember-eval-case") or request.headers.get("x-copilot-eval-case")

    async def scoped_stream_handler(raw_stream: EventSourceStream) -> None:
        cost_scope = ember_cost_scope() if eval_cost_enabled else contextlib.nullcontext()
        with eval_llm_override_scope(eval_llm_overrides, chat_request.workflow_permanent_id), cost_scope:
            await run_ember_turn(
                chat_request,
                organization,
                raw_stream,
                resolve_api_key=lambda: _resolve_ember_api_key(request, organization.organization_id),
                request_started_at=request_started_at,
                eval_case_header=eval_case_header,
                eval_mode=eval_mode,
                eval_entrypoint_url=eval_entrypoint_url,
                eval_llm_overrides=eval_llm_overrides,
                eval_cost_enabled=eval_cost_enabled,
            )

    return FastAPIEventSourceStream.create(request, scoped_stream_handler)


async def _get_or_create_ember_chat(
    *,
    organization_id: str,
    workflow_permanent_id: str,
    workflow_copilot_chat_id: str | None,
) -> EmberChat:
    if workflow_copilot_chat_id:
        chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
            organization_id=organization_id,
            workflow_copilot_chat_id=workflow_copilot_chat_id,
        )
        if not chat:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")
        if workflow_permanent_id != chat.workflow_permanent_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Wrong workflow permanent ID")
        return chat

    return await app.DATABASE.workflow_params.create_ember_chat(
        organization_id=organization_id,
        workflow_permanent_id=workflow_permanent_id,
    )


def _normalized_attachment_ids(file_ids: list[str]) -> list[str]:
    # An id is a machine-generated format, so anything that is not one never reaches the row or
    # the prompt: an id carrying newlines would otherwise render as extra prompt lines that every
    # later turn of the chat replays.
    return list(dict.fromkeys(file_id.strip() for file_id in file_ids if file_id and is_uploaded_file_id(file_id)))


async def _resolve_ember_attached_files(
    *,
    file_ids: list[str],
    organization_id: str,
    known_filenames: dict[str, str] | None = None,
    known_video_safety_statuses: dict[str, str] | None = None,
    known_video_processing_statuses: dict[str, str] | None = None,
    known_video_evidence: dict[str, EmberVideoEvidenceArtifact] | None = None,
) -> list[EmberAttachedFile]:
    """Resolve attachment ids against this organization's own upload rows.

    A caller names a file only by id; the display name comes from the row, or — for a file whose
    row is already gone — from the name this chat recorded when it was still live, so the reply
    can say which file needs reattaching. An id that no longer resolves is returned as
    unavailable rather than dropped: the turn still runs, and the model reports the real state.
    """
    requested = _normalized_attachment_ids(file_ids)
    if not requested:
        return []
    # Chunked so a long chat's id history stays under the driver's bind-parameter ceiling.
    by_id = {}
    for start in range(0, len(requested), 500):
        for row in await app.DATABASE.uploaded_files.get_uploaded_files_by_ids(
            file_ids=requested[start : start + 500], organization_id=organization_id
        ):
            by_id[row.file_id] = row
    now = datetime.now(UTC)
    resolved: list[EmberAttachedFile] = []
    for file_id in requested:
        uploaded_file = by_id.get(file_id)
        # An expired row still resolves until the hourly purge retires it, and a workflow built on a
        # file about to disappear would break on its next run, so it is not offered as usable.
        live = uploaded_file is not None and (
            uploaded_file.expires_at is None or _as_utc(uploaded_file.expires_at) > now
        )
        if uploaded_file is not None and live:
            resolved.append(
                EmberAttachedFile(
                    file_id=uploaded_file.file_id,
                    filename=uploaded_file.filename,
                    size_bytes=uploaded_file.size_bytes,
                    available=True,
                    video_safety_status=(known_video_safety_statuses or {}).get(file_id),
                    video_processing_status=(known_video_processing_statuses or {}).get(file_id),
                    video_evidence=(known_video_evidence or {}).get(file_id),
                )
            )
            continue
        resolved.append(
            EmberAttachedFile(
                file_id=file_id,
                filename=uploaded_file.filename
                if uploaded_file is not None
                else (known_filenames or {}).get(file_id, ""),
                available=False,
                video_safety_status=(known_video_safety_statuses or {}).get(file_id),
                video_processing_status=(known_video_processing_statuses or {}).get(file_id),
                video_evidence=None,
            )
        )
    return resolved


def _attachment_filenames_from_history(messages: list[EmberChatMessage]) -> dict[str, str]:
    return {
        attached.file_id: attached.filename
        for message in messages
        for attached in message.attached_files
        if attached.filename
    }


def _attachment_video_safety_statuses_from_history(
    messages: list[EmberChatMessage],
) -> dict[str, str]:
    return {
        attached.file_id: attached.video_safety_status
        for message in messages
        for attached in message.attached_files
        if attached.video_safety_status is not None
    }


def _attachment_video_processing_statuses_from_history(
    messages: list[EmberChatMessage],
) -> dict[str, str]:
    return {
        attached.file_id: attached.video_processing_status
        for message in messages
        for attached in message.attached_files
        if attached.video_processing_status is not None
    }


def _attachment_video_evidence_from_history(
    messages: list[EmberChatMessage],
) -> dict[str, EmberVideoEvidenceArtifact]:
    return {
        attached.file_id: attached.video_evidence
        for message in messages
        for attached in message.attached_files
        if attached.video_evidence is not None
    }


def _turn_attachment_ids(chat_request: EmberChatRequest, messages: list[EmberChatMessage]) -> list[str]:
    """Every file this chat has attached, most recently attached first.

    A follow-up turn carries no ids of its own, so without the prior rows the file the user
    attached one message ago would silently leave the conversation.
    """
    ids = list(chat_request.attached_file_ids)
    for message in reversed(messages):
        ids.extend(attached.file_id for attached in message.attached_files)
    return ids


async def _validate_ember_audio_artifact_id(
    *,
    audio_artifact_id: str | None,
    organization_id: str,
    workflow_copilot_chat_id: str,
) -> str | None:
    if not audio_artifact_id:
        return None

    artifact = await app.DATABASE.artifacts.get_artifact_by_id(
        audio_artifact_id,
        organization_id=organization_id,
    )
    if not artifact:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Audio artifact not found")
    if artifact.artifact_type != ArtifactType.AUDIO:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid audio artifact type")

    # Audio artifacts are written through create_log_artifact for this chat, so
    # the log URI carries the chat id. Keep this in sync with artifact storage
    # path construction if that layout changes.
    log_marker = f"/logs/{LogEntityType.EMBER_CHAT}/{workflow_copilot_chat_id}/"
    if log_marker not in (artifact.uri or ""):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Audio artifact is not linked to this chat",
        )
    return audio_artifact_id


# Every route that writes a person's words into a chat takes its organization from here.
async def _ember_organization(organization: Organization = Depends(org_auth_service.get_current_org)) -> Organization:
    if not app.AGENT_FUNCTION.may_record_runs(organization.organization_id):
        # The app and the MCP tools know this refusal by its code.
        raise SkyvernHTTPException(EMBER_SWITCHED_OFF, status_code=status.HTTP_403_FORBIDDEN, error_code="ember_off")
    return organization


@base_router.post("/ember/chat-audio", include_in_schema=False)
@base_router.post("/workflow/copilot/chat-audio", include_in_schema=False)
async def ember_chat_audio(
    workflow_permanent_id: str = Form(...),
    workflow_copilot_chat_id: str | None = Form(None),
    ember_chat_id: Annotated[str | None, Form()] = None,
    file: UploadFile = File(...),
    organization: Organization = Depends(_ember_organization),
) -> EmberAudioUploadResponse:
    content_type = (file.content_type or "").split(";", 1)[0].strip().lower()
    if content_type not in ALLOWED_EMBER_AUDIO_CONTENT_TYPES:
        await file.close()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported audio format")

    max_upload_bytes = settings.MAX_UPLOAD_FILE_SIZE
    try:
        audio_bytes = await file.read(max_upload_bytes + 1)
    except Exception as exc:
        LOG.exception("Failed to read ember dictation audio upload")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to read audio file"
        ) from exc
    finally:
        await file.close()

    if not audio_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Audio file is empty")

    if len(audio_bytes) > max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Audio file exceeds the maximum allowed size ({max_upload_bytes / 1024 / 1024:.0f} MB)",
        )

    # The declared content type is client-controlled, so the bytes must open as a container browsers record into.
    if not uploaded_file_service.has_audio_container_signature(audio_bytes):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="File content is not a supported audio format"
        )
    await asyncio.to_thread(
        uploaded_file_service.validate_upload_type,
        UploadFile(file=io.BytesIO(audio_bytes), filename=file.filename),
        purpose="copilot_dictation",
        organization_id=organization.organization_id,
        allowed=uploaded_file_service.VOICE_NOTE_UPLOAD_EXTENSIONS,
        any_audio_container=True,
    )

    chat = await _get_or_create_ember_chat(
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        workflow_copilot_chat_id=ember_chat_id or workflow_copilot_chat_id,
    )

    LOG.info(
        "Ember dictation audio upload",
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization.organization_id,
        audio_bytes=len(audio_bytes),
    )

    audio_artifact_id = await app.ARTIFACT_MANAGER.create_log_artifact(
        log_entity_type=LogEntityType.EMBER_CHAT,
        log_entity_id=chat.workflow_copilot_chat_id,
        artifact_type=ArtifactType.AUDIO,
        organization_id=organization.organization_id,
        data=audio_bytes,
    )
    await app.ARTIFACT_MANAGER.wait_for_upload_aiotasks([chat.workflow_copilot_chat_id])

    return EmberAudioUploadResponse(
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        audio_artifact_id=audio_artifact_id,
    )


def _validated_eval_entrypoint_url(
    request: Request, chat_request: EmberChatRequest, organization: Organization
) -> str | None:
    """A silently dropped seed produces a benchmark run that looks seeded and never was, so every
    rejected condition raises instead of falling back to the default resolution path."""
    if chat_request.eval_entrypoint_url is None:
        return None
    eval_entrypoint_url = chat_request.eval_entrypoint_url
    if (
        not settings.EMBER_ODYSSEYS_EVAL_INPUTS_ENABLED
        or organization.organization_id not in settings.EMBER_ODYSSEYS_EVAL_ORGANIZATION_IDS
        or (request.headers.get("x-ember-eval") or request.headers.get("x-copilot-eval")) != "odysseys"
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="eval_entrypoint_url is not accepted on this deployment",
        )
    try:
        parsed = urlparse(eval_entrypoint_url)
        accepted = (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and not any(char.isspace() for char in eval_entrypoint_url)
            and (parsed.port is None or 0 < parsed.port < 65536)
            # Same host policy every other URL-accepting entry point applies, so a metadata or
            # RFC1918 host is refused here rather than only at the navigation guard. A local
            # fixture lane passes by listing its own host in ALLOWED_HOSTS, as it already must.
            and not is_blocked_host(parsed.hostname or "")
        )
    except ValueError:
        accepted = False
    if not accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="eval_entrypoint_url must be an http(s) URL",
        )
    return eval_entrypoint_url


@base_router.post("/ember/chat-post", include_in_schema=False)
@base_router.post("/workflow/copilot/chat-post", include_in_schema=False)
async def ember_chat_post(
    request: Request,
    chat_request: EmberChatRequest,
    organization: Organization = Depends(_ember_organization),
    current_user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
) -> EventSourceResponse:
    # The client can opt out, but only the server can enable note-aware Copilot behavior.
    server_doc_editor_enabled = await app.AGENT_FUNCTION.workflow_doc_editor_enabled(
        organization.organization_id, current_user_id
    )
    chat_request.doc_editor_enabled = chat_request.doc_editor_enabled and server_doc_editor_enabled
    eval_llm_overrides = admit_eval_llm_overrides(
        request.headers.get(EMBER_EVAL_LLM_OVERRIDES_HEADER) or request.headers.get(EVAL_LLM_OVERRIDES_HEADER),
        organization.organization_id,
    )
    eval_cost_enabled = _ember_eval_cost_enabled(organization.organization_id)
    eval_entrypoint_url = _validated_eval_entrypoint_url(request, chat_request, organization)
    if (
        chat_request.product_action == "check_back"
        or chat_request.check_back_workflow_run_group_id is not None
        or chat_request.check_back_arm_id is not None
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="check_back is opened only by the server")
    await _require_picked_skill(chat_request, organization.organization_id)
    if demonstration_cache() is None:
        # Copilot must not offer a demonstration this backend cannot start.
        chat_request.supports_demonstration_offer = False
    if chat_request.product_action == "demonstrate":
        cache = await _demonstration_cache(organization.organization_id)
        if not chat_request.demonstration_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="demonstration_id is required for an Ember demonstration",
            )
        try:
            demonstration = await validate_demonstration_for_replay(
                cache,
                organization_id=organization.organization_id,
                workflow_permanent_id=chat_request.workflow_permanent_id,
                demonstration_id=chat_request.demonstration_id,
            )
        except DemonstrationRejection as rejection:
            raise HTTPException(status_code=rejection.status_code, detail=rejection.detail) from rejection
        await _require_demonstration_control(organization.organization_id, demonstration, "steer")
        # A reloaded card no longer holds the files it attached; the recorded upload events still do.
        demonstrated_file_ids = await demonstration_file_ids(
            cache, organization.organization_id, chat_request.demonstration_id, demonstration.event_count
        )
        chat_request.attached_file_ids = list(dict.fromkeys([*chat_request.attached_file_ids, *demonstrated_file_ids]))[
            :MAX_ATTACHED_FILES_PER_MESSAGE
        ]
    raw_eval_mode = request.headers.get("x-ember-eval-mode") or request.headers.get("x-copilot-eval-mode")
    if raw_eval_mode is not None:
        try:
            eval_mode = EmberEvalMode(raw_eval_mode)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unsupported Ember eval mode",
            ) from exc
        if (
            not settings.EMBER_BROWSER_ABLATION_ENABLED
            or organization.organization_id not in settings.EMBER_BROWSER_ABLATION_ORGANIZATION_IDS
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ember eval mode is disabled")
        return await _new_ember_chat_post(
            request,
            chat_request,
            organization,
            eval_mode=eval_mode,
            eval_entrypoint_url=eval_entrypoint_url,
            eval_llm_overrides=eval_llm_overrides,
            eval_cost_enabled=eval_cost_enabled,
        )

    return await _new_ember_chat_post(
        request,
        chat_request,
        organization,
        eval_entrypoint_url=eval_entrypoint_url,
        eval_llm_overrides=eval_llm_overrides,
        eval_cost_enabled=eval_cost_enabled,
    )


@base_router.get("/ember/chats", include_in_schema=False)
@base_router.get("/workflow/copilot/chats", include_in_schema=False)
async def list_ember_chats(
    workflow_permanent_id: str | None = None,
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> list[EmberChatSummary]:
    return await app.DATABASE.workflow_params.get_ember_chats(
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        page=page,
        page_size=page_size,
        search=search,
    )


async def _restore_canonical_after_interrupted_turn(
    chat: EmberChat,
    organization_id: str,
    entry: EmberPendingTurn,
) -> bool:
    """Undo an interrupted turn's canonical write, stashing the displaced draft as the proposal.

    Only fires while canonical still carries the fingerprint this turn recorded when it wrote.
    Anyone writing after it — another chat, a manual edit, a later turn — forfeits the rollback.
    Returns whether the rollback fired.
    """
    if entry.pre_turn_workflow is None or entry.canonical_write_fingerprint is None:
        return False
    current = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=chat.workflow_permanent_id,
        organization_id=organization_id,
    )
    if current is None:
        return False
    if workflow_content_fingerprint(current.model_dump(mode="json")) != entry.canonical_write_fingerprint:
        return False

    current_chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=organization_id,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
    )
    durable_proposal = current_chat.proposed_workflow if current_chat is not None else None
    if ember_proposal_metadata(durable_proposal) is not None:
        chat.proposed_workflow = durable_proposal
    elif not (entry.keep_pending_proposal and entry.pre_turn_proposed_workflow is not None):
        stashed_draft = current.model_dump(mode="json")
        await app.DATABASE.workflow_params.update_ember_chat(
            organization_id=organization_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            proposed_workflow=stashed_draft,
        )
        chat.proposed_workflow = stashed_draft

    pre_turn_workflow = Workflow.model_validate(entry.pre_turn_workflow)
    pre_turn_workflow.requested_by = entry.pre_turn_requested_by
    # The snapshot was taken with model_dump, which masks both header maps, so restoring it
    # verbatim would overwrite the live credentials with the mask string.
    pre_turn_workflow.cdp_connect_headers = merge_masked_headers(
        pre_turn_workflow.cdp_connect_headers, current.cdp_connect_headers
    )
    pre_turn_workflow.extra_http_headers = merge_masked_headers(
        pre_turn_workflow.extra_http_headers, current.extra_http_headers
    )
    await _restore_workflow_definition(pre_turn_workflow, organization_id)
    return True


async def _recover_interrupted_ember_turn(
    chat: EmberChat,
    organization_id: str,
    entry: EmberPendingTurn,
) -> None:
    if await _assistant_row_exists_for_turn(chat, entry.turn_id):
        await _clear_pending_turn(chat, entry.turn_id)
        return

    try:
        canonical_rolled_back = await _restore_canonical_after_interrupted_turn(chat, organization_id, entry)
    except Exception:
        # Answering the turn here would strand canonical on the half-written draft
        # while history claims it was recovered; leave the marker for a later read.
        LOG.warning(
            "Canonical restore failed while recovering an interrupted ember turn",
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            turn_id=entry.turn_id,
            exc_info=True,
        )
        return

    pre_turn_version = (entry.pre_turn_workflow or {}).get("version")
    await _persist_interrupted_turn(
        chat,
        entry.turn_id,
        facts=InterruptedTurnFacts(
            recorded_at=datetime.now(UTC).isoformat(),
            workflow_permanent_id=chat.workflow_permanent_id,
            workflow_version=pre_turn_version if isinstance(pre_turn_version, int) else None,
            authored_edits_saved=False if canonical_rolled_back else None,
        ),
        idempotency_digest=entry.idempotency_digest,
        effective_mode=entry.copilot_effective_mode,
        code_available=entry.copilot_code_available,
        request_cancel_token=entry.cancel_token,
        # No context survives to read, so fail closed: every block reads untested until rerun.
        executed_block_fingerprints={},
    )
    LOG.info(
        "Recovered an interrupted ember turn on read",
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        turn_id=entry.turn_id,
    )


async def _reconcile_interrupted_ember_turns(chat: EmberChat, organization_id: str) -> None:
    if not chat.pending_turns:
        return
    abandoned_before = datetime.now(UTC) - timedelta(seconds=RECONCILE_ABANDON_AFTER_SECONDS)
    for entry in sorted(chat.pending_turns.values(), key=lambda item: _as_utc(item.started_at)):
        pending_questions = [item for item in entry.question_interactions if item.status == "pending"]
        if pending_questions:
            if question_wait_is_live(entry.question_heartbeat_at, datetime.now(UTC)):
                continue
            for item in pending_questions:
                recorded = await app.DATABASE.workflow_params.interrupt_ember_question(
                    organization_id, chat.workflow_copilot_chat_id, item.interaction_id, stale_only=True
                )
                if recorded is not None:
                    entry.question_interactions = [
                        recorded if prior.interaction_id == item.interaction_id else prior
                        for prior in entry.question_interactions
                    ]
        last_activity = max(
            [
                _as_utc(entry.started_at),
                *[item.last_activity_at for item in entry.question_interactions if item.last_activity_at is not None],
            ]
        )
        if last_activity > abandoned_before:
            continue
        credential_pause_active = await credential_pause_is_active(
            organization_id,
            chat.workflow_copilot_chat_id,
            entry.turn_id,
        )
        if credential_pause_active is True:
            continue
        has_recovery_handoff = any(
            item.status == "resolved" and item.response is not None and not item.response.skipped
            for item in entry.question_interactions
        )
        if (
            credential_pause_active is None
            and has_recovery_handoff
            and last_activity > abandoned_before - timedelta(seconds=settings.EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS)
        ):
            # A transient Redis failure must not reclaim a possible second
            # credential wait, while an unrelated stale turn must eventually
            # reconcile even if the auxiliary cache remains unavailable.
            continue
        claim = await app.DATABASE.workflow_params.claim_pending_ember_turn(
            organization_id=organization_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            turn_id=entry.turn_id,
            claim_before=abandoned_before,
        )
        if claim == "refused":
            continue
        entry.recovering_at = datetime.now(UTC)
        if claim == "recovering":
            continue
        try:
            await _recover_interrupted_ember_turn(chat, organization_id, entry)
        except Exception:
            LOG.warning(
                "Failed to recover an interrupted ember turn",
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                turn_id=entry.turn_id,
                exc_info=True,
            )


MAX_PROPOSAL_OUTPUT_VALUE_CHARS = 2000
MAX_PROPOSAL_OUTPUT_SERIALIZED_CHARS = 8000


def _bounded_leaf_strings(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_PROPOSAL_OUTPUT_VALUE_CHARS:
        return f"{value[:MAX_PROPOSAL_OUTPUT_VALUE_CHARS]}… truncated from {len(value)} characters"
    if isinstance(value, dict):
        return {key: _bounded_leaf_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_bounded_leaf_strings(item) for item in value]
    return value


def _bounded_output_value(value: Any) -> Any:
    """Leaf strings are cut so the card keeps an object's shape; a value still too wide after that collapses to one string."""
    bounded = _bounded_leaf_strings(value)
    try:
        serialized = json.dumps(bounded, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return bounded
    if len(serialized) <= MAX_PROPOSAL_OUTPUT_SERIALIZED_CHARS:
        return bounded
    return f"{serialized[:MAX_PROPOSAL_OUTPUT_VALUE_CHARS]}… truncated from {len(serialized)} characters"


async def _proposal_run_facts(
    metadata: EmberProposalMetadata, workflow_permanent_id: str, organization_id: str
) -> EmberProposalRunFacts | None:
    if metadata.workflow_run_id is None:
        return None
    run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=metadata.workflow_run_id,
        organization_id=organization_id,
    )
    available = run is not None and run.workflow_permanent_id == workflow_permanent_id
    output_rows = (
        await app.DATABASE.workflow_runs.get_workflow_run_output_parameters(metadata.workflow_run_id)
        if available
        else []
    )
    return EmberProposalRunFacts(
        workflow_run_id=metadata.workflow_run_id,
        status=str(run.status) if available else None,
        available=available,
        failure_reason=run.failure_reason if available else None,
        outputs=[
            {"output_parameter_id": row.output_parameter_id, "value": _bounded_output_value(row.value)}
            for row in output_rows
        ],
    )


TERMINAL_RUN_FACTS_TIMEOUT_SECONDS = 1.5


async def _terminal_proposal_run_facts(
    chat: EmberChat, metadata: EmberProposalMetadata | None, organization_id: str
) -> EmberProposalRunFacts | None:
    """The terminal frame carries the same facts a reload computes; a slow or failed read costs the frame nothing but the facts."""
    if metadata is None or metadata.workflow_run_id is None:
        return None
    try:
        return await asyncio.wait_for(
            _proposal_run_facts(metadata, chat.workflow_permanent_id, organization_id),
            timeout=TERMINAL_RUN_FACTS_TIMEOUT_SECONDS,
        )
    except Exception:
        LOG.warning(
            "Proposal run facts unavailable for the terminal frame",
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            workflow_run_id=metadata.workflow_run_id,
            exc_info=True,
        )
        return None


async def _history_proposal_state(
    chat: EmberChat | None, organization_id: str
) -> tuple[dict[str, Any] | None, EmberProposalMetadata | None, EmberProposalRunFacts | None, float | None]:
    """Returns the proposal to display, its metadata, its run facts, and the workflow's remaining claim lease.

    The claim is reported SEPARATELY from the proposal on purpose: whether a write is in flight is
    a fact about the workflow, while the proposal is only displayable when canonical still matches
    it. Deriving one from the other hides a live claim behind a hidden proposal.
    """
    if chat is None:
        return None, None, None, None
    claim_expires_in = await app.DATABASE.workflow_params.get_ember_claim_expires_in(
        organization_id, chat.workflow_permanent_id
    )
    if not isinstance(chat.proposed_workflow, dict):
        return None, None, None, claim_expires_in
    metadata = ember_proposal_metadata(chat.proposed_workflow)
    if not await proposal_is_displayable(chat.proposed_workflow, chat.workflow_permanent_id, organization_id):
        # Canonical moved, so the proposal is no longer displayable - but a concurrent Accept may
        # still be writing under this claim, and that is exactly when a client must not save over
        # it. Hiding the proposal here MUST NOT hide the claim; reporting no claim while one is
        # live is not ambiguity, it is a client-trusted lie.
        return None, None, None, claim_expires_in
    if metadata is None:
        # Safe to show unfingerprinted: Accept gives a tokenless proposal a token before it writes.
        return chat.proposed_workflow, None, None, claim_expires_in
    run_facts = await _proposal_run_facts(metadata, chat.workflow_permanent_id, organization_id)
    return chat.proposed_workflow, metadata, run_facts, claim_expires_in


@base_router.get("/ember/chat-history", include_in_schema=False)
@base_router.get("/workflow/copilot/chat-history", include_in_schema=False)
async def ember_chat_history(
    credential_recovery_token: str | None = Header(None, alias="X-Copilot-Credential-Recovery-Token"),
    workflow_permanent_id: str | None = None,
    workflow_copilot_chat_id: str | None = None,
    request_cancel_token: str | None = None,
    include_live_narrative: bool = False,
    message_limit: Annotated[int | None, Query(ge=1)] = None,
    organization: Organization = Depends(org_auth_service.get_current_org),
    ember_credential_recovery_token: Annotated[str | None, Header(alias="X-Ember-Credential-Recovery-Token")] = None,
    ember_chat_id: str | None = None,
) -> EmberChatHistoryResponse:
    credential_recovery_token = ember_credential_recovery_token or credential_recovery_token
    workflow_copilot_chat_id = ember_chat_id or workflow_copilot_chat_id
    if workflow_copilot_chat_id:
        chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=workflow_copilot_chat_id,
        )
    elif workflow_permanent_id:
        chat = await app.DATABASE.workflow_params.get_latest_ember_chat(
            organization_id=organization.organization_id,
            workflow_permanent_id=workflow_permanent_id,
            request_cancel_token=request_cancel_token,
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="workflow_permanent_id or workflow_copilot_chat_id is required",
        )
    # Only the caller's answerable questions count as seen by a client. The refresh can return turns committed after
    # this read, so the response's redaction is recomputed from the refreshed turns below.
    turns_not_seen = await _ember_turns_without_control(organization.organization_id, chat, "answer")
    if chat:
        if any(
            item.status == "pending" for entry in chat.pending_turns.values() for item in entry.question_interactions
        ):
            chat.pending_turns = await app.DATABASE.workflow_params.refresh_ember_question_client(
                organization.organization_id,
                chat.workflow_copilot_chat_id,
                seen_turn_ids={
                    entry.turn_id for entry in chat.pending_turns.values() if entry.turn_id not in turns_not_seen
                },
            )
        await _reconcile_interrupted_ember_turns(chat, organization.organization_id)
        chat_messages = await app.DATABASE.workflow_params.get_ember_chat_messages(chat.workflow_copilot_chat_id)
    else:
        chat_messages = []
    request_turn_id = None
    if chat is not None and request_cancel_token is not None:
        request_turn_id = next(
            (turn_id for turn_id, entry in chat.pending_turns.items() if entry.cancel_token == request_cancel_token),
            None,
        )
        if request_turn_id is None:
            request_turn_id = next(
                (
                    message.turn_outcome.copilot_turn_id
                    for message in reversed(chat_messages)
                    if message.turn_outcome is not None
                    and message.turn_outcome.request_cancel_token == request_cancel_token
                ),
                None,
            )
    request_browser_allocations = None
    if chat is not None and request_turn_id is not None and request_cancel_token is not None:
        pending_entry = chat.pending_turns.get(request_turn_id)
        if pending_entry is not None:
            candidate = pending_entry.request_browser_allocations
        else:
            candidate = next(
                (
                    message.turn_outcome.request_browser_allocations
                    for message in reversed(chat_messages)
                    if message.turn_outcome is not None
                    and message.turn_outcome.copilot_turn_id == request_turn_id
                    and message.turn_outcome.request_cancel_token == request_cancel_token
                ),
                None,
            )
        if candidate is not None and (
            candidate.organization_id == organization.organization_id
            and candidate.workflow_permanent_id == chat.workflow_permanent_id
            and candidate.workflow_copilot_chat_id == chat.workflow_copilot_chat_id
            and candidate.turn_id == request_turn_id
            and candidate.request_cancel_token == request_cancel_token
        ):
            request_browser_allocations = candidate
    pending_credentials = (
        await pending_credential_requests(
            organization.organization_id,
            chat.workflow_copilot_chat_id,
            list(chat.pending_turns),
            credential_recovery_token,
        )
        if chat
        else []
    )
    resolved_chat_history = await _history_with_resolved_attachments(
        chat_messages,
        organization.organization_id,
        chat.pending_turns if chat else None,
    )
    proposed_workflow = None
    proposed_workflow_metadata = None
    proposed_workflow_run = None
    proposed_claim_expires_in_seconds = None
    accepted_turn_ids: list[str] = []
    auto_accept = chat.auto_accept if chat else None
    if chat is not None:
        proposal_chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        )
        if proposal_chat is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Copilot history changed while loading"
            )
        # ponytail: three retries bound a low-traffic consistency read; use a DB snapshot if this becomes hot.
        for _ in range(3):
            (
                proposed_workflow,
                proposed_workflow_metadata,
                proposed_workflow_run,
                proposed_claim_expires_in_seconds,
            ) = await _history_proposal_state(proposal_chat, organization.organization_id)
            if proposed_workflow is not None and EMBER_PROPOSAL_YAML_KEY in proposed_workflow:
                stored = await app.DATABASE.workflows.get_workflow_by_permanent_id(
                    workflow_permanent_id=proposal_chat.workflow_permanent_id,
                    organization_id=organization.organization_id,
                )
                proposed_workflow = _client_visible_proposal(proposed_workflow, stored)
            verified_chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
            )
            if verified_chat is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Copilot history changed while loading"
                )
            if verified_chat.proposed_workflow == proposal_chat.proposed_workflow:
                accepted_turn_ids = verified_chat.accepted_turn_ids
                auto_accept = verified_chat.auto_accept
                break
            proposal_chat = verified_chat
        else:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Copilot history changed while loading"
            )
    question_interactions = list(
        {
            item.interaction_id: item
            for item in (
                [
                    QuestionInteraction.model_validate(raw)
                    for message in chat_messages
                    if message.narrative_payload is not None
                    for raw in message.narrative_payload.get("questionInteractions", [])
                ]
                + [
                    item
                    for entry in (chat.pending_turns.values() if chat else [])
                    for item in entry.question_interactions
                ]
            )
        }.values()
    )
    if chat is not None and any(
        question_claim_lease_expired(item, datetime.now(UTC)) for item in question_interactions
    ):
        question_interactions = await app.DATABASE.workflow_params.expire_ember_question_claims(
            organization.organization_id, chat.workflow_copilot_chat_id, question_interactions
        )
    if chat is not None:
        await recover_account_group_links(
            organization.organization_id, chat.workflow_copilot_chat_id, question_interactions
        )
    pending_ids = {item.interaction_id for item in question_interactions if item.status == "pending"}
    answered_turn_ids = {
        message.turn_outcome.copilot_turn_id for message in chat_messages if message.turn_outcome is not None
    }
    live_entry = max(
        (
            entry
            for entry in (chat.pending_turns.values() if chat else [])
            if entry.turn_id not in answered_turn_ids and entry.recovering_at is None
        ),
        key=lambda entry: _as_utc(entry.started_at),
        default=None,
    )
    live_narrative = (
        await read_live_turn_narrative(organization.organization_id, chat.workflow_copilot_chat_id, live_entry.turn_id)
        if include_live_narrative and chat is not None and live_entry is not None
        else None
    )
    turns_without_answer = await _ember_turns_without_control(organization.organization_id, chat, "answer")
    # A pending skill card holds the proposed SKILL.md, which only its approver may see.
    turns_without_approve = await _ember_turns_without_control(organization.organization_id, chat, "approve")
    turns_without_cancel = await _ember_turns_without_control(organization.organization_id, chat, "cancel")
    visible_questions = [
        item
        for item in question_interactions
        if not (
            item.status == "pending"
            and item.turn_id in (turns_without_approve if item.skill_write_review else turns_without_answer)
        )
    ]
    # The stream drops a card sent while its pane was closed, so this read can be the first to deliver its text.
    if any(item.skill_write_review and item.skill_write_review.from_runs for item in visible_questions):
        try:
            may_read_runs = await app.AGENT_FUNCTION.role_allows(get_request_principal(), "workflow_run.read")
        except Exception:
            LOG.warning("Ember run read check failed", organization_id=organization.organization_id, exc_info=True)
            may_read_runs = False
        if not may_read_runs:
            visible_questions = [
                item.model_copy(
                    update={"skill_write_review": item.skill_write_review.model_copy(update={"skill_md": None})}
                )
                if item.skill_write_review and item.skill_write_review.from_runs
                else item
                for item in visible_questions
            ]
    return EmberChatHistoryResponse(
        pending_credential_requests=pending_credentials,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id if chat else None,
        request_turn_id=request_turn_id,
        request_browser_allocations=request_browser_allocations,
        in_flight_turn=(
            EmberInFlightTurn(
                turn_id=live_entry.turn_id,
                cancel_token=live_entry.cancel_token if live_entry.turn_id not in turns_without_cancel else None,
                latest_draft=live_entry.latest_draft,
                latest_draft_at=live_entry.latest_draft_at,
                steer_messages=[item for item in live_entry.steer_messages if item.delivered_at is not None],
                narrative=live_narrative,
                question_open_until=min(
                    (
                        live_entry.question_client_deadline(item)
                        for item in live_entry.question_interactions
                        if item.awaiting_answer
                    ),
                    default=None,
                )
                if live_entry.turn_id not in turns_without_answer
                else None,
            )
            if live_entry is not None
            else None
        ),
        question_interactions=visible_questions,
        pending_question_cancel_token=next(
            (
                entry.cancel_token
                for entry in (chat.pending_turns.values() if chat else [])
                if entry.turn_id not in turns_without_cancel
                and any(item.interaction_id in pending_ids for item in entry.question_interactions)
            ),
            None,
        ),
        chat_history=resolved_chat_history[-message_limit:] if message_limit else resolved_chat_history,
        workflow_permanent_id=chat.workflow_permanent_id if chat else None,
        app_url=settings.SKYVERN_APP_URL.rstrip("/"),
        accepted_turn_ids=accepted_turn_ids,
        proposed_workflow=proposed_workflow,
        proposed_workflow_metadata=proposed_workflow_metadata,
        proposed_claim_expires_in_seconds=proposed_claim_expires_in_seconds,
        proposed_workflow_run=proposed_workflow_run,
        auto_accept=auto_accept,
        work_plan=chat.work_plan if chat else [],
    )


@base_router.get("/ember/runs/{workflow_run_id}/evidence", include_in_schema=False)
async def ember_run_evidence(
    workflow_run_id: str,
    request: Request,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> Response:
    started = asyncio.get_running_loop().time()
    async with evidence_deadline(started):
        # First, so a run the caller may not see gets the run endpoint's own refusal.
        run, captured = await _read_workflow_and_run(workflow_run_id, organization, False)
        principal = await enforce_principal_role(get_request_principal(), "artifact.read")
        if not run.ember_session_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Evidence is only available for a run that Ember started.")
        if not run.status.is_final() or run.retry_pending:
            raise HTTPException(status.HTTP_409_CONFLICT, "Evidence is available once the run has finished.")
    return await build_run_evidence(
        run,
        captured,
        partial(_flatten_workflow_run_timeline, organization.organization_id, workflow_run_id),
        organization_id=organization.organization_id,
        principal=principal,
        started=started,
        is_disconnected=request.is_disconnected,
    )


@base_router.post("/ember/question-response", include_in_schema=False)
@base_router.post("/workflow/copilot/question-response", include_in_schema=False)
async def ember_question_response(
    request: Request,
    http_response: Response,
    question_response: EmberQuestionResponseRequest,
    organization: Organization = Depends(_ember_organization),
) -> QuestionInteraction:
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization.organization_id, question_response.workflow_copilot_chat_id
    )
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    turn = _pending_turn_with_question(chat, question_response.interaction_id)
    interaction = next(
        (
            item
            for item in (turn.question_interactions if turn else [])
            if item.interaction_id == question_response.interaction_id
        ),
        None,
    )
    review = interaction.skill_write_review if interaction is not None else None
    approval = review is not None or (interaction is not None and interaction.account_group_resume is not None)
    await _require_ember_turn_control(organization.organization_id, turn, "approve" if approval else "answer")
    decision = question_response.account_group_decision
    if review is not None and decision is not None and decision.approved:
        # The approval authorizes the write, so it is checked against the approver's role, folders and run access now.
        await app.AGENT_FUNCTION.authorize_skill_card_approval(
            get_request_principal(), organization.organization_id, review.action, review.from_runs
        )
    if interaction is not None and interaction.account_group_resume is not None and decision and decision.approved:
        # The waiting turn's role checks reuse the role it started with, so only this request sees a revoked run grant.
        await enforce_principal_role(get_request_principal(), "workflow.run")
    eval_llm_overrides = admit_eval_llm_overrides(
        request.headers.get(EMBER_EVAL_LLM_OVERRIDES_HEADER) or request.headers.get(EVAL_LLM_OVERRIDES_HEADER),
        organization.organization_id,
    )
    response = QuestionResponse(
        answers=question_response.answers,
        text=question_response.text,
        skipped=question_response.skipped,
        from_starter=turn is not None
        and human_user_id(get_request_principal(), organization.organization_id) == turn.starter_user_id,
    )

    async def resolve(*, preflight_only: bool = False) -> QuestionInteraction:
        try:
            return await app.DATABASE.workflow_params.resolve_ember_question(
                organization.organization_id,
                chat.workflow_copilot_chat_id,
                question_response.interaction_id,
                response,
                account_group_decision=question_response.account_group_decision,
                preflight_only=preflight_only,
            )
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail="Unknown Copilot question") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    recorded = await resolve(preflight_only=True)
    if recorded.status == "resolved":
        return recorded
    if response.text is not None or any(answer.text is not None for answer in response.answers):
        cost_scope = (
            ember_cost_scope() if _ember_eval_cost_enabled(organization.organization_id) else contextlib.nullcontext()
        )
        with eval_llm_override_scope(eval_llm_overrides, chat.workflow_permanent_id), cost_scope as ledger:
            handler = await resolve_raw_secret_safety_handler(chat.workflow_permanent_id, organization.organization_id)

            async def screen_text(text: str) -> str:
                safety = await screen_raw_secret_safety(text, handler, organization_id=organization.organization_id)
                LOG.info("raw-secret safety screen", **raw_secret_safety_log_fields(safety, "question_response"))
                if safety.status == "blocked":
                    raise HTTPException(
                        status_code=503,
                        detail="Your answer was not sent because the check for pasted passwords did not finish. Please try again.",
                        headers=_ember_eval_cost_headers(ledger),
                    )
                if safety.status == "detected":
                    response.raw_secret_detected = True
                return safety.canonical_user_message

            if response.text is not None:
                response.text = await screen_text(response.text)
            for answer in response.answers:
                if answer.text is not None:
                    answer.text = await screen_text(answer.text)
        http_response.headers.update(_ember_eval_cost_headers(ledger))
    return await resolve()


_DETACHED_CLAIMED_TASKS: set[asyncio.Task[object]] = set()


def _detach_claimed_task(step: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
    task = asyncio.create_task(step)
    _DETACHED_CLAIMED_TASKS.add(task)
    task.add_done_callback(_DETACHED_CLAIMED_TASKS.discard)
    return task


def _settled_credential_delete(credential_id: str, deletion: asyncio.Task[None]) -> CredentialDeleteOutcome:
    error = asyncio.CancelledError() if deletion.cancelled() else deletion.exception()
    if error is None:
        return CredentialDeleteOutcome(credential_id=credential_id, outcome="deleted")
    if isinstance(error, HTTPException) and error.status_code == status.HTTP_404_NOT_FOUND:
        return CredentialDeleteOutcome(credential_id=credential_id, outcome="not_found")
    status_code = error.status_code if isinstance(error, HTTPException) else None
    LOG.warning(
        "ember_credential_deletion_failed",
        credential_id=credential_id,
        error_type=type(error).__name__,
        status_code=status_code,
    )
    return CredentialDeleteOutcome(credential_id=credential_id, outcome="failed")


def _log_late_credential_delete(credential_id: str, deletion: asyncio.Task[None]) -> None:
    outcome = _settled_credential_delete(credential_id, deletion).outcome
    LOG.warning("ember_credential_deletion_late_outcome", credential_id=credential_id, outcome=outcome)


async def _run_post_delete_hooks(hooks: BackgroundTasks) -> None:
    try:
        await hooks()
    except Exception:
        with contained_effect("credential deletion post-delete hook failure"):
            LOG.warning("ember_credential_deletion_post_delete_hooks_failed", exc_info=True)


async def _delete_one_credential(organization_id: str, credential_id: str) -> CredentialDeleteOutcome:
    # A timeout stops the wait but never cancels the delete, so a late vault delete still gets its audit, profile
    # reap, TOTP clear and item cleanup.
    hooks = BackgroundTasks()

    async def delete() -> None:
        await enforce_credential_delete_access(credential_id)
        await delete_organization_credential(organization_id, credential_id, hooks)

    deletion = _detach_claimed_task(delete())
    deletion.add_done_callback(lambda _: _detach_claimed_task(_run_post_delete_hooks(hooks)))
    try:
        await asyncio.wait_for(asyncio.shield(deletion), CREDENTIAL_DELETE_TIMEOUT.total_seconds())
    except Exception as exc:
        if not deletion.done():
            LOG.warning(
                "ember_credential_deletion_timed_out", credential_id=credential_id, error_type=type(exc).__name__
            )
            deletion.add_done_callback(lambda finished: _log_late_credential_delete(credential_id, finished))
            return CredentialDeleteOutcome(credential_id=credential_id, outcome="failed")
    return _settled_credential_delete(credential_id, deletion)


async def _run_claimed_credential_deletion(
    organization_id: str, chat_id: str, interaction_id: str, credential_ids: list[str]
) -> QuestionInteraction:
    gate = asyncio.Semaphore(CREDENTIAL_DELETE_CONCURRENCY)

    async def delete(credential_id: str) -> CredentialDeleteOutcome:
        async with gate:
            return await _delete_one_credential(organization_id, credential_id)

    outcomes = list(await asyncio.gather(*(delete(credential_id) for credential_id in credential_ids)))
    LOG.info(
        "ember_credential_deletion_finished",
        interaction_id=interaction_id,
        outcomes={item.credential_id: item.outcome for item in outcomes},
    )
    return await _record_credential_deletion(organization_id, chat_id, interaction_id, outcomes)


async def _record_claimed_outcome(
    interaction_id: str, record: Callable[[], Awaitable[QuestionInteraction]]
) -> QuestionInteraction:
    for _ in range(CREDENTIAL_DELETE_RECORD_ATTEMPTS - 1):
        try:
            return await record()
        except Exception:
            LOG.warning("ember_claimed_outcome_record_retry", interaction_id=interaction_id, exc_info=True)
            await asyncio.sleep(CREDENTIAL_DELETE_RECORD_RETRY_DELAY.total_seconds())
    return await record()


async def _record_credential_deletion(
    organization_id: str, chat_id: str, interaction_id: str, outcomes: list[CredentialDeleteOutcome]
) -> QuestionInteraction:
    repo = app.DATABASE.workflow_params
    try:
        return await _record_claimed_outcome(
            interaction_id,
            lambda: repo.record_ember_credential_deletion(organization_id, chat_id, interaction_id, outcomes),
        )
    except Exception:
        LOG.warning("ember_credential_deletion_record_failed", interaction_id=interaction_id, exc_info=True)
    # If the database itself is down this raises too, and the claim's lease resolves it later.
    return await repo.fail_ember_credential_deletion(organization_id, chat_id, interaction_id)


@base_router.post("/ember/credential-deletion", include_in_schema=False)
@base_router.post("/workflow/copilot/credential-deletion", include_in_schema=False)
async def ember_credential_deletion(
    deletion_request: EmberCredentialDeletionRequest,
    organization: Organization = Depends(org_auth_service.get_current_org_for_credential_routes),
    current_user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    _request_authorization: None = Depends(require_request_actions(frozenset({"credential.delete"}))),
) -> QuestionInteraction:
    """Confirm a deletion card: claim it once, delete the chosen credentials, and record each outcome on it."""
    if not credential_delete_enabled():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Credential deletion from Ember is off")
    organization_id = organization.organization_id
    # Credential routes sit outside the folder guard, but this one acts on a chat that belongs to a workflow.
    await app.AGENT_FUNCTION.enforce_folder_access(
        get_request_principal(),
        EMBER_UPDATE_ACTION,
        {"workflow_copilot_chat_id": deletion_request.workflow_copilot_chat_id},
    )
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id, deletion_request.workflow_copilot_chat_id
    )
    if chat is not None:
        await _require_ember_turn_control(
            organization_id, _pending_turn_with_question(chat, deletion_request.interaction_id), "answer"
        )
    try:
        claimed = await app.DATABASE.workflow_params.claim_ember_credential_deletion(
            organization_id,
            deletion_request.workflow_copilot_chat_id,
            deletion_request.interaction_id,
            deletion_request.credential_ids,
            current_user_id,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown Copilot question") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    # A claim cannot be undone, so the deletes and their receipt finish even if this request is cancelled.
    task = _detach_claimed_task(
        _run_claimed_credential_deletion(
            organization_id,
            deletion_request.workflow_copilot_chat_id,
            deletion_request.interaction_id,
            claimed.claimed_credential_ids,
        )
    )
    return await asyncio.shield(task)


async def _save_claimed_workflow_copy(
    chat_id: str,
    interaction_id: str,
    yaml_definition: str,
    organization: Organization,
    user_id: str | None,
    x_user_agent: str | None,
) -> QuestionInteraction:
    copy_id: str | None = None
    failure: str | None = None
    try:
        saved = await create_workflow(
            data=WorkflowRequest(yaml_definition=yaml_definition),
            folder_id=None,
            current_org=organization,
            user_id=user_id,
            x_user_agent=x_user_agent,
        )
        copy_id = saved.workflow_permanent_id
        LOG.info("ember_workflow_copy_saved", interaction_id=interaction_id, copy_workflow_permanent_id=copy_id)
    except Exception as exc:
        failure = copy_refusal(exc)
        # No traceback: a validation error's text quotes the rejected definition.
        LOG.warning(
            "ember_workflow_copy_failed",
            interaction_id=interaction_id,
            refused=failure is not None,
            **exception_log_fields(exc),
        )

    async def record() -> QuestionInteraction:
        return await app.DATABASE.workflow_params.record_ember_workflow_copy(
            organization.organization_id, chat_id, interaction_id, copy_workflow_permanent_id=copy_id, failure=failure
        )

    return await _record_claimed_outcome(interaction_id, record)


@base_router.post("/ember/workflow-copy", include_in_schema=False)
async def ember_workflow_copy(
    copy_request: EmberWorkflowCopyRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
    current_user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> QuestionInteraction:
    """Approve a copy card: claim it once, save the copy the user's app prepared, and record the result on it."""
    organization_id = organization.organization_id
    chat_id = copy_request.workflow_copilot_chat_id
    interaction_id = copy_request.interaction_id
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(organization_id, chat_id)
    turn = _pending_turn_with_question(chat, interaction_id) if chat is not None else None
    review = next(
        (
            item.workflow_copy_review
            for item in (turn.question_interactions if turn else [])
            if item.interaction_id == interaction_id
        ),
        None,
    )
    if turn is None or review is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This card is no longer active.")
    await _require_ember_turn_control(organization_id, turn, "approve")
    await recheck_workflow_copy(get_request_principal(), organization_id, review)
    try:
        await app.DATABASE.workflow_params.claim_ember_workflow_copy(
            organization_id,
            chat_id,
            interaction_id,
            from_starter=human_user_id(get_request_principal(), organization_id) == turn.starter_user_id,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This card is no longer active.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    # A claim cannot be undone, so the save and its receipt finish even if this request is cancelled.
    task = _detach_claimed_task(
        _save_claimed_workflow_copy(
            chat_id, interaction_id, copy_request.yaml_definition, organization, current_user_id, x_user_agent
        )
    )
    return await asyncio.shield(task)


@base_router.post("/ember/steer", include_in_schema=False, response_model=EmberSteerMessage)
@base_router.post("/workflow/copilot/steer", include_in_schema=False, response_model=EmberSteerMessage)
async def ember_steer(
    request: Request,
    http_response: Response,
    steer_request: EmberSteerRequest,
    organization: Organization = Depends(_ember_organization),
) -> EmberSteerMessage:
    """Send a message into a running turn; its loop hands the message to the model at the next model call."""
    # Stamped before screening: screens run concurrently, so their finish order is not the send order.
    received_at = datetime.now(UTC)
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization.organization_id, steer_request.workflow_copilot_chat_id
    )
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")

    async def record(
        steer: EmberSteerMessage | None = None, *, authorized_turn: tuple[str, str | None] | None = None
    ) -> tuple[EmberPendingTurn, EmberSteerMessage | None]:
        try:
            return await app.DATABASE.workflow_params.record_ember_steer_message(
                organization.organization_id,
                chat.workflow_copilot_chat_id,
                steer_request.cancel_token,
                steer_request.steer_id,
                steer,
                authorized_turn=authorized_turn,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    turn, recorded = await record()
    await _require_ember_turn_control(organization.organization_id, turn, "steer")
    eval_llm_overrides = admit_eval_llm_overrides(
        request.headers.get(EMBER_EVAL_LLM_OVERRIDES_HEADER) or request.headers.get(EVAL_LLM_OVERRIDES_HEADER),
        organization.organization_id,
    )

    if recorded is None:
        if len(turn.steer_messages) >= MAX_STEER_MESSAGES_PER_TURN:
            raise HTTPException(status_code=409, detail="This Copilot turn cannot take more messages")
        cost_scope = (
            ember_cost_scope() if _ember_eval_cost_enabled(organization.organization_id) else contextlib.nullcontext()
        )
        with eval_llm_override_scope(eval_llm_overrides, chat.workflow_permanent_id), cost_scope as ledger:
            handler = await resolve_raw_secret_safety_handler(chat.workflow_permanent_id, organization.organization_id)
            safety = await screen_raw_secret_safety(
                steer_request.message, handler, organization_id=organization.organization_id
            )
            LOG.info("raw-secret safety screen", **raw_secret_safety_log_fields(safety, "steer"))
        cost_headers = _ember_eval_cost_headers(ledger)
        http_response.headers.update(cost_headers)
        if safety.status == "blocked":
            raise HTTPException(
                status_code=503,
                detail="Your message was not sent because the check for pasted passwords did not finish. Please try again.",
                headers=cost_headers,
            )
        screened = EmberSteerMessage(
            steer_id=steer_request.steer_id,
            text=safety.canonical_user_message,
            raw_secret_detected=safety.status == "detected",
            from_starter=human_user_id(get_request_principal(), organization.organization_id) == turn.starter_user_id,
            created_at=received_at,
        )
        turn, recorded = await record(screened, authorized_turn=(turn.turn_id, turn.starter_user_id))
        assert recorded is not None  # A write returns its committed message or the existing duplicate.
    # Without the doorbell the turn never reads the message; the client then sends it as the next turn.
    with contained_effect("ember steer doorbell", workflow_copilot_chat_id=chat.workflow_copilot_chat_id):
        cache = app.AGENT_FUNCTION.ember_steer_signal_cache(turn.turn_id)
        if cache is not None:
            await cache.set(
                ember_steer_key(organization.organization_id, steer_request.cancel_token),
                recorded.steer_id,
                ex=STEER_DOORBELL_TTL,
            )
    return recorded


@base_router.post("/ember/message-feedback", include_in_schema=False)
@base_router.post("/workflow/copilot/message-feedback", include_in_schema=False)
async def ember_message_feedback(
    feedback_request: EmberMessageFeedbackRequest,
    organization: Organization = Depends(_ember_organization),
) -> EmberMessageFeedbackResponse:
    """Record whether an assistant turn did what the user asked. A null rating clears it."""
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=organization.organization_id,
        workflow_copilot_chat_id=feedback_request.workflow_copilot_chat_id,
    )
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")
    message_id = feedback_request.workflow_copilot_chat_message_id
    if message_id is None and feedback_request.turn_id is not None:
        row = await _assistant_row_for_turn(chat, feedback_request.turn_id)
        message_id = row.workflow_copilot_chat_message_id if row else None
    if message_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown Copilot message")
    message = await app.DATABASE.workflow_params.set_ember_chat_message_feedback(
        organization_id=organization.organization_id,
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        workflow_copilot_chat_message_id=message_id,
        rating=feedback_request.rating,
        reason=feedback_request.reason,
    )
    if message is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown Copilot message")
    outcome = message.turn_outcome
    turn_facts = message.narrative_payload.get("turnFacts") if message.narrative_payload else None
    try:
        app.AGENT_FUNCTION.capture_ember_message_feedback(
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=message.workflow_copilot_chat_id,
            workflow_copilot_chat_message_id=message.workflow_copilot_chat_message_id,
            workflow_permanent_id=chat.workflow_permanent_id,
            turn_id=outcome.copilot_turn_id if outcome else None,
            run_id=turn_facts.get("runId") if turn_facts else None,
            rating=feedback_request.rating,
            has_reason=bool(feedback_request.reason),
        )
    except Exception:
        LOG.warning(
            "Failed to capture ember message feedback event",
            workflow_copilot_chat_id=message.workflow_copilot_chat_id,
            organization_id=organization.organization_id,
            exc_info=True,
        )
    return EmberMessageFeedbackResponse(
        workflow_copilot_chat_message_id=message.workflow_copilot_chat_message_id,
        feedback=message.feedback,
    )


@base_router.post("/ember/cancel", include_in_schema=False, status_code=status.HTTP_204_NO_CONTENT)
@base_router.post("/workflow/copilot/cancel", include_in_schema=False, status_code=status.HTTP_204_NO_CONTENT)
async def ember_cancel(
    cancel_request: EmberCancelRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> None:
    """Hard-cancel an in-progress workflow copilot turn.

    Sets a per-token Redis flag the SSE handler's cancel-watcher polls; the
    watcher cancels the handler task, propagating ``CancelledError`` into
    whichever ``await`` is currently parked (LLM chunk, browser action, DB
    write). Returns 503 when ``app.CACHE`` is absent — the FE Stop button
    still aborts client-side, but the backend can't signal the running handler.
    """
    cancelled_questions = False
    if cancel_request.workflow_copilot_chat_id:
        chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
            organization.organization_id, cancel_request.workflow_copilot_chat_id
        )
        if chat is None:
            raise HTTPException(status_code=404, detail="Chat not found")
        await _require_ember_turn_control(
            organization.organization_id, _pending_turn_with_cancel_token(chat, cancel_request.cancel_token), "cancel"
        )
        try:
            cancelled_questions = await app.DATABASE.workflow_params.cancel_ember_questions(
                organization.organization_id, cancel_request.workflow_copilot_chat_id, cancel_request.cancel_token
            )
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail="Chat not found") from exc
    cache = app.AGENT_FUNCTION.ember_cancel_signals()
    if cache is None:
        if cancelled_questions:
            return
        LOG.warning(
            "Ember cancel attempted without cache",
            organization_id=organization.organization_id,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Cancel not supported in this environment",
        )
    await cache.set(
        _ember_cancel_key(organization.organization_id, cancel_request.cancel_token),
        # A client too old to name its gesture still has to set a truthy flag.
        cancel_request.source or "1",
        ex=EMBER_CANCEL_TTL,
    )


async def _resolve_manual_sign_in(
    cache: BaseCache, organization_id: str, response_request: EmberCredentialResponseRequest
) -> EmberCredentialResponseResult:
    pause_ids = {
        "organization_id": organization_id,
        "workflow_copilot_chat_id": response_request.workflow_copilot_chat_id,
        "turn_id": response_request.turn_id,
    }
    claim = await claim_manual_sign_in(cache, resume_token=response_request.resume_token, **pause_ids)
    site = sign_in_site(claim.sign_in.login_urls)
    signed_in: SignedInProfile | None = None
    save_failed = False
    try:
        profile, cookie_count = await asyncio.wait_for(
            create_profile_from_running_session(
                organization_id=organization_id,
                browser_session_id=claim.sign_in.browser_session_id,
                login_urls=claim.sign_in.login_urls,
                name=claim.sign_in.profile_name,
                description="Saved when you signed in yourself from the Ember credential card.",
            ),
            MANUAL_SIGN_IN_SAVE_TIMEOUT_SECONDS,
        )
        if profile is not None:
            signed_in = SignedInProfile(
                browser_profile_id=profile.browser_profile_id,
                profile_name=profile.name,
                site=site,
                cookie_count=cookie_count,
            )
    except Exception:
        save_failed = True
        LOG.warning("ember_credential_pause_sign_in_save_failed", exc_info=True)
    if not await finish_manual_sign_in(cache, claim=claim, signed_in=signed_in, **pause_ids):
        if signed_in is not None:
            await _hard_delete_created_profile_after_store_failure(
                organization_id=organization_id, browser_profile_id=signed_in.browser_profile_id
            )
            try:
                await app.STORAGE.delete_browser_profile(
                    organization_id=organization_id, profile_id=signed_in.browser_profile_id, hard_delete=True
                )
            except Exception:
                LOG.warning("Failed to delete an unclaimed sign-in profile's stored cookies", exc_info=True)
        raise CredentialPauseRejection(status_code=status.HTTP_409_CONFLICT, detail="Credential pause already resolved")
    if signed_in is None:
        return EmberCredentialResponseResult(result="save_failed" if save_failed else "no_sign_in_found", host=site)
    return EmberCredentialResponseResult(result="signed_in", host=site, browser_profile_id=signed_in.browser_profile_id)


_ONE_TIME_CODE_LENGTH = range(4, 33)
# The code is entered before the claim's deadline with room left to settle the claim under it.
_ONE_TIME_CODE_CLAIM_MARGIN_SECONDS = 10
_ONE_TIME_CODE_CONNECT_TIMEOUT_SECONDS = 30
_ONE_TIME_CODE_RELEASE_TIMEOUT_SECONDS = 10
_ONE_TIME_CODE_FAILURE_RESULTS: dict[
    OneTimeCodeFailure, Literal["code_not_accepted", "code_unavailable", "code_expired", "code_unknown"]
] = {
    "not_accepted": "code_not_accepted",
    "not_submitted": "code_not_accepted",
    "not_entered": "code_unavailable",
    "expired": "code_expired",
    "unknown": "code_unknown",
}


async def _one_time_code_for_turn_starter(
    organization_id: str, response_request: EmberCredentialResponseRequest
) -> str:
    code = response_request.one_time_code.get_secret_value() if response_request.one_time_code else ""
    # The page's own fields are compared with the code ignoring separators, so those do not count toward its length.
    if (
        len(code) not in _ONE_TIME_CODE_LENGTH
        or any(map(str.isspace, code))
        or sum(map(str.isalnum, code)) < _ONE_TIME_CODE_LENGTH.start
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter the one-time code as 4 to 32 characters without spaces, with at least 4 letters or digits",
        )
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=organization_id, workflow_copilot_chat_id=response_request.workflow_copilot_chat_id
    )
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")
    turn = chat.pending_turns.get(response_request.turn_id)
    if turn is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This Copilot turn is no longer running")
    await _require_ember_turn_control(organization_id, turn, "answer")
    return code


async def _resolve_one_time_code(
    cache: BaseCache, organization_id: str, response_request: EmberCredentialResponseRequest, code: str
) -> EmberCredentialResponseResult:
    pause_ids = {
        "organization_id": organization_id,
        "workflow_copilot_chat_id": response_request.workflow_copilot_chat_id,
        "turn_id": response_request.turn_id,
    }
    challenge = await one_time_code_challenge(cache, resume_token=response_request.resume_token, **pause_ids)
    session_id = challenge.browser_session_id
    browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(session_id, organization_id)
    if browser_session is None or browser_session.completed_at is not None:
        return EmberCredentialResponseResult(result="code_unavailable")
    browser_state: BrowserState | None = None
    context: BrowserContext | None = None
    try:
        # Reached before the claim, so a browser that does not answer leaves the card's one entry unspent.
        try:
            # The turn's connection may be in another process; this one arms no second interceptor.
            browser_state = await asyncio.wait_for(
                app.PERSISTENT_SESSIONS_MANAGER.get_observer_browser_state(session_id, organization_id),
                _ONE_TIME_CODE_CONNECT_TIMEOUT_SECONDS,
            )
            context = browser_state.browser_context if browser_state is not None else None
            if context is not None:
                await mark_user_ever_controlled(organization_id, session_id)
        except Exception as exc:
            LOG.warning("ember_one_time_code_browser_unreachable", error_type=type(exc).__name__)
            context = None
        if context is None:
            raise CredentialPauseRejection(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Could not use this browser. Try again.",
            )
        claim = await claim_one_time_code(cache, resume_token=response_request.resume_token, **pause_ids)
        outcome = await _enter_claimed_one_time_code(cache, claim, context, code, **pause_ids)
    finally:
        if browser_state is not None:
            with contained_effect("one-time code browser release"):
                await asyncio.wait_for(
                    app.PERSISTENT_SESSIONS_MANAGER.release_observer_browser_state(session_id, browser_state),
                    _ONE_TIME_CODE_RELEASE_TIMEOUT_SECONDS,
                )
    if isinstance(outcome, OneTimeCodeSubmitted):
        LOG.info("ember_one_time_code_entered", result="submitted", submit_dispatched=outcome.submit_dispatched)
        return EmberCredentialResponseResult(result="code_submitted")
    LOG.info("ember_one_time_code_entered", result=outcome)
    return EmberCredentialResponseResult(result=_ONE_TIME_CODE_FAILURE_RESULTS[outcome])


async def _enter_claimed_one_time_code(
    cache: BaseCache,
    claim: OneTimeCodeClaim,
    context: BrowserContext,
    code: str,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
) -> OneTimeCodeSubmitted | OneTimeCodeFailure:
    pause_ids = {
        "organization_id": organization_id,
        "workflow_copilot_chat_id": workflow_copilot_chat_id,
        "turn_id": turn_id,
    }

    async def claim_live() -> bool:
        return await one_time_code_claim_live(cache, claim=claim, **pause_ids)

    async def enter() -> OneTimeCodeSubmitted | OneTimeCodeFailure:
        # Handed over before it is typed, so the turn can hide it from every read of the page that follows.
        if not await publish_ember_secret_values(
            organization_id=organization_id,
            workflow_run_id=one_time_code_handoff_id(turn_id),
            values=one_time_code_spellings(code),
            ttl=longest_credential_pause_seconds(),
        ):
            return "not_entered"
        return await enter_one_time_code(context, claim.challenge, code, claim_live)

    # An error or a timeout can land after the code was typed, so it never reads as a code that was not used.
    outcome: OneTimeCodeSubmitted | OneTimeCodeFailure = "unknown"
    budget = (claim.deadline - datetime.now(UTC)).total_seconds() - _ONE_TIME_CODE_CLAIM_MARGIN_SECONDS
    try:
        outcome = await asyncio.wait_for(enter(), budget)
    except Exception as exc:
        # Browser errors can quote the typed value, so only the type is kept.
        LOG.warning("ember_one_time_code_entry_failed", error_type=type(exc).__name__)
    finally:
        finished = await finish_one_time_code(cache, claim=claim, outcome=outcome, **pause_ids)
    if not finished:
        raise CredentialPauseRejection(status_code=status.HTTP_409_CONFLICT, detail="Credential pause already resolved")
    return outcome


@base_router.post(
    "/ember/credential-response",
    include_in_schema=False,
    response_model=EmberCredentialResponseResult,
)
@base_router.post(
    "/workflow/copilot/credential-response",
    include_in_schema=False,
    response_model=EmberCredentialResponseResult,
)
async def ember_credential_response(
    response_request: EmberCredentialResponseRequest,
    # A site answer writes the login, so this route accepts only the tokens the credential routes do.
    organization: Organization = Depends(org_auth_service.get_current_org_for_credential_routes),
) -> EmberCredentialResponseResult:
    """Resume a turn paused on ``credential_required`` with the user's card response.

    The resume path is not authorized by org auth + ``turn_id`` alone: the caller
    must echo back the one-time ``resume_token`` and ``workflow_copilot_chat_id``
    from the frame, which ``resolve_credential_pause`` checks against a still-pending
    active-pause record before it writes the flag the paused loop polls. Returns
    503 when ``app.CACHE`` is absent, 422 when ``action="connected"`` omits a
    ``credential_id``, 404 when that ID doesn't resolve in this organization or no
    active pause matches, 403 on a bad token, and 409 once the pause is consumed.
    ``signing_in`` restarts the countdown once; ``signed_in`` saves the live browser's sign-in as a
    profile and answers ``no_sign_in_found`` (no cookies for the site) or ``save_failed`` without resuming.
    ``one_time_code`` enters the code into the field the card bound and resumes only once that field leaves the page.
    ``check_email_setup`` reads the setup of the login an email-setup card names; it ignores ``credential_id``.
    """
    cache = app.AGENT_FUNCTION.ember_credential_pause_cache(response_request.turn_id)
    if cache is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Credential response not supported in this environment",
        )
    # Validate the resume token BEFORE the credential-id lookup below: org auth
    # alone doesn't authorize this turn, and checking token validity first avoids
    # using an unauthorized-for-this-turn caller's credential_id as a small
    # authenticated existence oracle (a bogus token still gets a real 404/not-found).
    try:
        await check_credential_pause_resumable(
            cache,
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=response_request.workflow_copilot_chat_id,
            turn_id=response_request.turn_id,
            resume_token=response_request.resume_token,
        )
    except CredentialPauseRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail)

    try:
        if response_request.action == "signing_in":
            expires_at = await start_manual_sign_in(
                cache,
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=response_request.workflow_copilot_chat_id,
                turn_id=response_request.turn_id,
                resume_token=response_request.resume_token,
            )
            return EmberCredentialResponseResult(result="accepted", expires_at=expires_at)
        if response_request.action == "signed_in":
            return await _resolve_manual_sign_in(cache, organization.organization_id, response_request)
        if response_request.action == "one_time_code":
            code = await _one_time_code_for_turn_starter(organization.organization_id, response_request)
            return await _resolve_one_time_code(cache, organization.organization_id, response_request, code)
        if response_request.action == "check_email_setup":
            card_credential_id = await email_setup_card_credential_id(
                cache,
                organization_id=organization.organization_id,
                workflow_copilot_chat_id=response_request.workflow_copilot_chat_id,
                turn_id=response_request.turn_id,
                resume_token=response_request.resume_token,
            )
            email_setup, _ = await read_managed_address_setup(organization.organization_id, card_credential_id)
            return EmberCredentialResponseResult(result="email_setup", email_setup=email_setup)
    except CredentialPauseRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail)

    credential_id = response_request.credential_id
    if response_request.action == "connected":
        if not credential_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="credential_id is required when action is 'connected'",
            )
        existing = await load_credentials(
            organization_id=organization.organization_id,
            credential_ids=[credential_id],
        )
        if not existing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Credential {credential_id} not found")
        if response_request.asks_site and response_request.site_answer == "add":
            return await _change_credential_site(cache, organization.organization_id, response_request, existing[0])
        if response_request.asks_site and response_request.site_answer is None:
            question = await _credential_site_question(
                cache, organization.organization_id, response_request, existing[0]
            )
            if question is not None:
                return question

    try:
        await resolve_credential_pause(
            cache,
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=response_request.workflow_copilot_chat_id,
            turn_id=response_request.turn_id,
            resume_token=response_request.resume_token,
            action=response_request.action,
            credential_id=credential_id,
            declined_site=response_request.asks_site and response_request.site_answer == "no",
        )
    except CredentialPauseRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail)
    return EmberCredentialResponseResult(result="accepted")


async def _credential_site_question(
    cache: BaseCache,
    organization_id: str,
    response_request: EmberCredentialResponseRequest,
    credential: Credential,
) -> EmberCredentialResponseResult | None:
    pause_ids = {
        "organization_id": organization_id,
        "workflow_copilot_chat_id": response_request.workflow_copilot_chat_id,
        "turn_id": response_request.turn_id,
        "resume_token": response_request.resume_token,
    }
    try:
        if await credential_pause_site_url(cache, **pause_ids) is None:
            return None
    except CredentialPauseRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail)
    try:
        await app.AGENT_FUNCTION.enforce_credential_use(
            organization_id, credential.credential_id, principal=get_request_principal()
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can't use this login") from exc
    try:
        vault_sites = await vault_login_sites(credential)
    except Exception:
        # An unreadable vault entry asks nothing; the pause then admits or refuses the pick by its own checks.
        LOG.info("ember_credential_site_question_unavailable", credential_id=credential.credential_id, exc_info=True)
        return None
    try:
        question = await ask_credential_site(cache, credential=credential, vault_sites=vault_sites, **pause_ids)
    except CredentialPauseRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail)
    if question is None:
        return None
    LOG.info(
        "ember_credential_site_question",
        credential_id=credential.credential_id,
        site=question.site,
        saved_sites=question.saved_sites,
        vault_sourced=question.vault_sourced,
    )
    return EmberCredentialResponseResult(result="site_question", site_question=question)


async def _write_credential_site(
    organization_id: str, credential: Credential, claim: SiteChangeClaim
) -> Literal["written", "refused", "unknown"]:
    """Save the claimed site to the login; any failure before the write is attempted reports 'refused'.
    Raises ValueError, before writing anything, when the site cannot be saved on this login."""
    outcome: Literal["written", "refused", "unknown"] = "refused"
    extra_site_urls = normalize_extra_site_urls(credential.tested_url, [*credential.extra_site_urls, claim.site_url])
    try:
        requires_write_lock = await app.AGENT_FUNCTION.should_lock_credential_write(
            credential=None, existing_credential=credential
        )
        write_guard: contextlib.AbstractAsyncContextManager[None] = (
            app.AGENT_FUNCTION.credential_write_lock(
                organization_id=organization_id, credential_id=credential.credential_id
            )
            if requires_write_lock
            else contextlib.nullcontext()
        )
        async with write_guard:
            outcome = "unknown"
            try:
                await app.DATABASE.credentials.update_credential(
                    credential.credential_id,
                    organization_id,
                    expected_site_urls=list(claim.question.saved_site_urls),
                    extra_site_urls=extra_site_urls,
                )
            except (CredentialSitesChangedError, NotFoundError):
                outcome = "refused"
            else:
                outcome = "written"
    except Exception:
        LOG.warning("ember_credential_site_change_write_failed", outcome=outcome, exc_info=True)
    if outcome != "refused":
        await record_request_audit_event(
            organization_id,
            "credential.update",
            "credential",
            credential.credential_id,
            changed_fields=("extra_site_urls",),
            metadata={
                "confirmed": "true" if outcome == "written" else "false",
                "action": claim.answer.action,
                "site": loggable_origin(claim.site_url),
            },
        )
    return outcome


async def _change_credential_site(
    cache: BaseCache,
    organization_id: str,
    response_request: EmberCredentialResponseRequest,
    credential: Credential,
) -> EmberCredentialResponseResult:
    """Save the site this card signs in on to the login, as the user's Allow answer, then connect it."""
    principal = await enforce_principal_role(get_request_principal(), "credential.update")
    await app.AGENT_FUNCTION.enforce_credential_folder_access_for_ids(
        principal, "credential.update", {("credential_id", credential.credential_id)}
    )
    pause_ids = {
        "organization_id": organization_id,
        "workflow_copilot_chat_id": response_request.workflow_copilot_chat_id,
        "turn_id": response_request.turn_id,
    }
    try:
        claim = await claim_credential_site_change(
            cache,
            resume_token=response_request.resume_token,
            credential_id=credential.credential_id,
            **pause_ids,
        )
    except CredentialPauseRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail)
    try:
        outcome = await _write_credential_site(organization_id, credential, claim)
    except ValueError as exc:
        await finish_credential_site_change(cache, claim=claim, written=False, **pause_ids)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    try:
        connected = await finish_credential_site_change(cache, claim=claim, written=outcome != "refused", **pause_ids)
    except Exception:
        if outcome == "refused":
            raise
        LOG.warning("ember_credential_site_change_finish_failed", credential_id=credential.credential_id, exc_info=True)
        connected = False
    if outcome == "refused":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This login's sites changed since the card asked. Pick it again.",
        )
    LOG.info(
        "ember_credential_site_changed",
        credential_id=credential.credential_id,
        action=claim.answer.action,
        site_a=claim.answer.site_a or None,
        saved_sites=list(claim.answer.saved_sites),
        site_b=loggable_origin(claim.site_url),
        confirmed=outcome == "written",
        connected=connected,
    )
    if outcome == "unknown":
        return EmberCredentialResponseResult(result="site_change_unknown")
    return EmberCredentialResponseResult(result="accepted" if connected else "site_changed_not_connected")


async def _demonstration_cache(organization_id: str, *, discarding: bool = False) -> BaseCache:
    # A discard only removes data, so a recording that was open when recordings went off can still be thrown away.
    if not discarding and not app.AGENT_FUNCTION.may_record_runs(organization_id):
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=DEMONSTRATIONS_SWITCHED_OFF)
    cache = demonstration_cache()
    if cache is None:
        # 501, not 403: the server's setup refuses this, not the caller's credentials.
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Run this server as one process to record demonstrations.",
        )
    return cache


@base_router.post("/ember/demonstration/record", include_in_schema=False)
@base_router.post("/workflow/copilot/demonstration/record", include_in_schema=False)
async def ember_demonstration_record(
    request: Request,
    record_request: EmberDemonstrationRecordRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> EventSourceResponse:
    cache = await _demonstration_cache(organization.organization_id)
    api_key = await _resolve_ember_api_key(request, organization.organization_id)
    ember_config = await app.AGENT_FUNCTION.get_ember_config_for_request(
        organization.organization_id,
        code_block_mode=None,
    )
    ember_config = ember_config or EmberConfig()
    browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
        record_request.browser_session_id, organization.organization_id
    )
    workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=record_request.workflow_permanent_id,
        organization_id=organization.organization_id,
    )
    if browser_session is None or workflow is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown workflow or browser session")
    if record_request.demonstration_id is not None:
        await _require_demonstration_control(
            organization.organization_id,
            await load_demonstration_record(cache, organization.organization_id, record_request.demonstration_id),
            "steer",
        )

    async def authorize_replace(replaced: DemonstrationRecord) -> None:
        # A new recording cancels the browser's current demonstration, so it needs the right to stop that one.
        await _require_demonstration_control(organization.organization_id, replaced, "cancel")

    try:
        claim = await claim_demonstration_recording(
            cache,
            organization_id=organization.organization_id,
            workflow_permanent_id=record_request.workflow_permanent_id,
            browser_session_id=record_request.browser_session_id,
            demonstration_id=record_request.demonstration_id,
            insertion=record_request.insertion.model_dump() if record_request.insertion is not None else None,
            human_user_id=human_user_id(get_request_principal(), organization.organization_id),
            computer=record_request.computer and ember_config.authoring_capability.desktop_machines,
            authorize_replace=authorize_replace,
        )
    except DemonstrationRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail) from rejection

    async def handler(stream: EventSourceStream) -> None:
        recorder = DemonstrationRecorder(
            cache=cache,
            organization_id=organization.organization_id,
            workflow_permanent_id=record_request.workflow_permanent_id,
            browser_session_id=record_request.browser_session_id,
            claim=claim,
            stream=stream,
            api_key=api_key,
            authoring_capability=ember_config.authoring_capability,
        )
        await recorder.run()

    return FastAPIEventSourceStream.create(request, handler)


@base_router.post(
    "/ember/demonstration/control",
    include_in_schema=False,
    response_model=EmberDemonstrationControlResult,
)
@base_router.post(
    "/workflow/copilot/demonstration/control",
    include_in_schema=False,
    response_model=EmberDemonstrationControlResult,
)
async def ember_demonstration_control(
    control_request: EmberDemonstrationControlRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> EmberDemonstrationControlResult:
    cache = await _demonstration_cache(organization.organization_id, discarding=control_request.action == "cancel")
    if control_request.action == "navigate":
        try:
            parsed = urlparse(control_request.url or "")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="url must be http(s)") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="url must be http(s)")
    if control_request.action == "note" and not (control_request.text or "").strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="text is required when action is 'note'"
        )
    if control_request.action == "fill_credential" and not (
        control_request.credential_id and control_request.selector and control_request.field
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="credential_id, selector, and field are required when action is 'fill_credential'",
        )
    if control_request.action == "desktop":
        if not control_request.steps:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="steps are required when action is 'desktop'"
            )
        ember_config = await app.AGENT_FUNCTION.get_ember_config_for_request(
            organization.organization_id,
            code_block_mode=None,
        )
        if not (ember_config or EmberConfig()).authoring_capability.desktop_machines:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Recording the computer is not enabled")
    demonstration = await load_demonstration_record(
        cache, organization.organization_id, control_request.demonstration_id
    )
    if demonstration is not None:
        # The control targets the demonstration's workflow, so it needs the same folder access as editing it.
        await app.AGENT_FUNCTION.enforce_folder_access(
            get_request_principal(),
            EMBER_MANAGE_ACTION,
            {"workflow_permanent_id": demonstration.workflow_permanent_id},
        )
    await _require_demonstration_control(
        organization.organization_id,
        demonstration,
        "cancel" if control_request.action in {"stop", "cancel"} else "steer",
    )
    if control_request.action == "fill_credential" and control_request.credential_id:
        # The recorder fills under the starter's request context, so the sender's own credential use is checked here.
        try:
            await app.AGENT_FUNCTION.enforce_credential_use(
                organization.organization_id, control_request.credential_id, principal=get_request_principal()
            )
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can't use this login") from exc
    try:
        if (
            control_request.action == "fill_credential"
            and control_request.credential_id
            and control_request.restart_browser
            and demonstration is not None
        ):
            # Shielded, because the old browser closes before the recording moves to the new one.
            restart = await finish_shielded(
                restart_demonstration_for_login(
                    cache,
                    organization.organization_id,
                    control_request.demonstration_id,
                    demonstration,
                    control_request.credential_id,
                    agreed=control_request.restart_browser == "yes",
                )
            )
            if restart is not None:
                return restart
        seq = await append_demonstration_control(
            cache,
            organization_id=organization.organization_id,
            request=control_request,
            requester_user_id=human_user_id(get_request_principal(), organization.organization_id),
        )
    except DemonstrationRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail) from rejection
    if control_request.action == "stop":
        record = await wait_for_demonstration_stop(
            cache, organization.organization_id, control_request.demonstration_id
        )
        if record is not None:
            return EmberDemonstrationControlResult(seq=seq, action_count=record.event_count)
    return EmberDemonstrationControlResult(seq=seq)


@base_router.post(
    "/ember/demonstration/upload",
    include_in_schema=False,
    response_model=EmberDemonstrationControlResult,
)
@base_router.post(
    "/workflow/copilot/demonstration/upload",
    include_in_schema=False,
    response_model=EmberDemonstrationControlResult,
)
async def ember_demonstration_upload(
    demonstration_id: str = Form(..., max_length=64),
    file: UploadFile = File(...),
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> EmberDemonstrationControlResult:
    cache = await _demonstration_cache(organization.organization_id)
    demonstration = await load_demonstration_record(cache, organization.organization_id, demonstration_id)
    if demonstration is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown demonstration")
    await app.AGENT_FUNCTION.enforce_folder_access(
        get_request_principal(),
        EMBER_MANAGE_ACTION,
        {"workflow_permanent_id": demonstration.workflow_permanent_id},
    )
    await _require_demonstration_control(organization.organization_id, demonstration, "steer")
    if demonstration.status != "recording":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Demonstration is not recording")
    attached_file_ids = await demonstration_file_ids(
        cache, organization.organization_id, demonstration_id, demonstration.event_count
    )
    # Done carries every attached file, so the message limit bounds them; failed attempts are not counted.
    if len(attached_file_ids) >= MAX_ATTACHED_FILES_PER_MESSAGE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A demonstration can attach at most {MAX_ATTACHED_FILES_PER_MESSAGE} files",
        )
    try:
        await uploaded_file_service.validate_upload(
            file,
            purpose="copilot_demonstration",
            organization_id=organization.organization_id,
            max_size_bytes=app.SETTINGS_MANAGER.MAX_UPLOAD_FILE_SIZE,
        )
    except HTTPException as refused:
        if refused.status_code != status.HTTP_415_UNSUPPORTED_MEDIA_TYPE:
            raise
        raise HTTPException(
            status_code=refused.status_code,
            detail=f"{refused.detail}. Choose another file type, or skip the file: the upload step is still recorded.",
        ) from refused
    try:
        uploaded, _ = await uploaded_file_service.save_uploaded_file(
            file=file, organization_id=organization.organization_id
        )
    except uploaded_file_service.UploadStorageError as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc
    # The recorder attaches only files stored here for this demonstration, never an id the client names.
    try:
        seq = await append_demonstration_control(
            cache,
            organization_id=organization.organization_id,
            request=EmberDemonstrationControlRequest(demonstration_id=demonstration_id, action="upload_file"),
            requester_user_id=human_user_id(get_request_principal(), organization.organization_id),
            file_id=uploaded.file_id,
        )
    except DemonstrationRejection as rejection:
        await uploaded_file_service.delete_uploaded_file(
            file_id=uploaded.file_id, organization_id=organization.organization_id
        )
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail) from rejection
    return EmberDemonstrationControlResult(seq=seq, file_id=uploaded.file_id)


@base_router.get("/ember/demonstration/active", include_in_schema=False)
@base_router.get("/workflow/copilot/demonstration/active", include_in_schema=False)
async def ember_demonstration_active(
    workflow_permanent_id: str,
    browser_session_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> EmberDemonstrationActiveResult | None:
    cache = await _demonstration_cache(organization.organization_id)
    active = await active_demonstration(
        cache,
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        browser_session_id=browser_session_id,
    ) or await unfinished_computer_demonstration(
        cache,
        organization_id=organization.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        human_user_id=human_user_id(get_request_principal(), organization.organization_id),
    )
    if active is None:
        return None
    demonstration_id, record = active
    # The id is the handle /control stop and cancel take, so a caller who may stop the demonstration receives it;
    # the controls they may not use still answer 403.
    if not await _ember_control_allowed(organization.organization_id, record.human_user_id, "cancel"):
        return None
    ember_config = await app.AGENT_FUNCTION.get_ember_config_for_request(
        organization.organization_id,
        code_block_mode=None,
    )
    ember_config = ember_config or EmberConfig()
    return EmberDemonstrationActiveResult(
        demonstration_id=demonstration_id,
        status=record.status,
        action_count=record.event_count,
        action_labels=await demonstration_action_labels(
            cache, organization.organization_id, demonstration_id, record.event_count
        ),
        can_fill_credentials=ember_config.authoring_capability.code_blocks,
        can_resume=not demonstration_limit_reached(record) and not demonstration_time_limit_reached(record),
        insertion=(
            EmberDemonstrationInsertion.model_validate(record.insertion) if record.insertion is not None else None
        ),
        computer=record.computer,
    )


_READBACK_PAGE_SIZE = 100


async def _find_generated_credential(
    organization_id: str,
    data: CreateCredentialRequest,
    created_by: str | None,
    created_since: datetime,
    credential_service: CredentialVaultService,
) -> str | None:
    """Return the one credential this card saved, or None when no single row holds the password it generated."""
    credentials = await app.DATABASE.credentials.get_credentials(
        organization_id, page_size=_READBACK_PAGE_SIZE, credential_type=CredentialType.PASSWORD, search=data.name
    )

    def created_in_window(credential: Credential) -> bool:
        return credential.created_at.replace(tzinfo=credential.created_at.tzinfo or UTC) >= created_since

    # Rows come newest first, so a full page whose oldest row is still in the window may hide more matches.
    if len(credentials) >= _READBACK_PAGE_SIZE and created_in_window(credentials[-1]):
        return None
    matches = [
        credential
        for credential in credentials
        if credential.name == data.name
        and credential.username == data.credential.username
        and credential.created_by == created_by
        and created_in_window(credential)
    ]
    if len(matches) != 1:
        return None
    stored = (await credential_service.get_credential_item(matches[0])).credential
    # Matching metadata alone could name another create of the same account, so only the generated password counts.
    if isinstance(stored, PasswordCredential) and hmac.compare_digest(
        stored.password.encode(), data.credential.password.encode()
    ):
        return matches[0].credential_id
    return None


def _log_late_create(stored: asyncio.Future[Credential]) -> None:
    if not stored.cancelled() and stored.exception() is None:
        LOG.warning("ember_credential_generation_late_create", credential_id=stored.result().credential_id)


_DETACHED_CREDENTIAL_CREATES: set[asyncio.Task[None]] = set()


async def _create_generated_credential(
    organization_id: str,
    data: CreateCredentialRequest,
    created_by: str | None,
    credential_service: CredentialVaultService,
    stored: asyncio.Future[Credential],
) -> None:
    # The request's own BackgroundTasks never run once it has answered, so a late save brings its own.
    hooks = BackgroundTasks()
    try:
        credential = await store_new_credential(organization_id, data, created_by, credential_service, hooks)
    except Exception as exc:
        stored.set_exception(exc)
        return
    except asyncio.CancelledError:
        stored.cancel()
        raise
    stored.set_result(credential)
    # Nothing awaits this task, so a failing post-save hook would otherwise vanish as an unretrieved exception.
    try:
        await hooks()
    except Exception:
        LOG.warning("ember_credential_generation_post_save_hooks_failed", exc_info=True)


# Every wait leaves the claim the same margin to finish in that the manual sign-in save does.
_CLAIM_FINISH_MARGIN_SECONDS = MANUAL_SIGN_IN_CLAIM_SECONDS - MANUAL_SIGN_IN_SAVE_TIMEOUT_SECONDS
_READBACK_RESERVE_SECONDS = 15


def _claim_seconds_left(deadline: datetime) -> float:
    return max(0.0, (deadline - datetime.now(UTC)).total_seconds() - _CLAIM_FINISH_MARGIN_SECONDS)


@base_router.post(
    "/ember/credential-generate",
    include_in_schema=False,
    response_model=EmberCredentialGenerateResult,
)
@base_router.post(
    "/workflow/copilot/credential-generate",
    include_in_schema=False,
    response_model=EmberCredentialGenerateResult,
)
async def ember_credential_generate(
    generate_request: EmberCredentialGenerateRequest,
    organization: Organization = Depends(org_auth_service.get_current_org_for_credential_routes),
    current_user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
) -> EmberCredentialGenerateResult:
    """Answer a registration card by generating its password here and saving it as a credential, once per card.

    The password goes straight to the vault create: it is never returned, logged, or kept on the pause.
    """
    cache = app.AGENT_FUNCTION.ember_credential_pause_cache(generate_request.turn_id)
    if cache is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Credential response not supported in this environment",
        )
    organization_id = organization.organization_id
    pause_ids = {
        "organization_id": organization_id,
        "workflow_copilot_chat_id": generate_request.workflow_copilot_chat_id,
        "turn_id": generate_request.turn_id,
    }
    try:
        claim = await claim_credential_generation(cache, resume_token=generate_request.resume_token, **pause_ids)
    except CredentialPauseRejection as rejection:
        raise HTTPException(status_code=rejection.status_code, detail=rejection.detail)
    spec = claim.registration
    claimed_at = datetime.now(UTC)
    credential_id: str | None = None
    outcome: Literal["rejected", "unknown"] = "unknown"
    try:
        password = generate_registration_password(spec.password_length, spec.charset)
        # Registered before anything can raise or log with it, so the log chain scrubs it from tracebacks too.
        skyvern_context.ensure_context().register_secret_value(password)
        data = CreateCredentialRequest(
            name=spec.credential_name,
            credential_type=CredentialType.PASSWORD,
            credential=NonEmptyPasswordCredential(username=spec.username, password=password),
            pin_saved_session_ip=True,
        )
        credential_service = await asyncio.wait_for(
            prepare_credential_create(organization_id, data), _claim_seconds_left(claim.deadline)
        )
    except Exception as exc:
        outcome = "rejected"
        LOG.warning("ember_credential_generation_rejected", error_type=type(exc).__name__)
    else:
        # A vault create cancelled midway can skip its own cleanup, so a timeout stops waiting but lets it finish.
        stored: asyncio.Future[Credential] = asyncio.get_running_loop().create_future()
        stored.add_done_callback(lambda future: future.cancelled() or future.exception())
        create = asyncio.create_task(
            _create_generated_credential(organization_id, data, current_user_id, credential_service, stored)
        )
        _DETACHED_CREDENTIAL_CREATES.add(create)
        create.add_done_callback(_DETACHED_CREDENTIAL_CREATES.discard)
        create_wait = max(0.0, _claim_seconds_left(claim.deadline) - _READBACK_RESERVE_SECONDS)
        try:
            credential_id = (await asyncio.wait_for(asyncio.shield(stored), create_wait)).credential_id
        except Exception as exc:
            vault_error = exc.__cause__ if isinstance(exc, HTTPException) else None
            if isinstance(vault_error, VaultHttpException) and 400 <= vault_error.status_code < 500:
                outcome = "rejected"
                LOG.warning("ember_credential_generation_rejected", vault_status=vault_error.status_code)
            else:
                LOG.warning("ember_credential_generation_unconfirmed", error_type=type(exc).__name__)
        if credential_id is None and outcome == "unknown":
            stored.add_done_callback(_log_late_create)
            try:
                credential_id = await asyncio.wait_for(
                    _find_generated_credential(organization_id, data, current_user_id, claimed_at, credential_service),
                    _claim_seconds_left(claim.deadline),
                )
            except Exception:
                LOG.warning("ember_credential_generation_readback_failed", exc_info=True)
            LOG.info("ember_credential_generation_readback", credential_id=credential_id)
    try:
        deadline = await finish_credential_generation(
            cache, claim=claim, credential_id=credential_id, outcome=outcome, **pause_ids
        )
    except Exception:
        if credential_id is None:
            raise
        LOG.warning("ember_credential_generation_finish_failed", credential_id=credential_id, exc_info=True)
        deadline = None
    if credential_id is not None:
        LOG.info("ember_credential_generation_created", credential_id=credential_id, connected=bool(deadline))
        return EmberCredentialGenerateResult(
            result="connected" if deadline else "created_not_connected",
            credential_id=credential_id,
            name=spec.credential_name,
            username=spec.username,
        )
    if deadline is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Credential pause already resolved")
    return EmberCredentialGenerateResult(
        result=outcome, name=spec.credential_name, username=spec.username, expires_at=deadline
    )


@base_router.post("/ember/clear-proposed-workflow", include_in_schema=False, status_code=status.HTTP_204_NO_CONTENT)
@base_router.post(
    "/workflow/copilot/clear-proposed-workflow", include_in_schema=False, status_code=status.HTTP_204_NO_CONTENT
)
async def ember_clear_proposed_workflow(
    clear_request: EmberClearProposedWorkflowRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> None:
    expected_owner_turn_id = clear_request.owner_turn_id
    expected_revision = clear_request.revision
    if _client_sent_no_proposal_token(expected_owner_turn_id, expected_revision):
        chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=clear_request.workflow_copilot_chat_id,
        )
        stored = ember_proposal_metadata(chat.proposed_workflow) if chat is not None else None
        if stored is not None:
            expected_owner_turn_id = stored.owner_turn_id
            expected_revision = stored.revision
    try:
        cleared_chat = await app.DATABASE.workflow_params.clear_ember_candidate(
            organization_id=organization.organization_id,
            workflow_copilot_chat_id=clear_request.workflow_copilot_chat_id,
            expected_owner_turn_id=expected_owner_turn_id,
            expected_revision=expected_revision,
            auto_accept=clear_request.auto_accept,
        )
    except NotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")
    except EmberProposalConflictError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Ember proposal changed; reload required")
    LOG.info(
        "Ember proposal rejected",
        organization_id=organization.organization_id,
        workflow_permanent_id=cleared_chat.workflow_permanent_id,
        workflow_copilot_chat_id=clear_request.workflow_copilot_chat_id,
    )


@base_router.post("/ember/disable-auto-accept", include_in_schema=False, status_code=status.HTTP_204_NO_CONTENT)
@base_router.post(
    "/workflow/copilot/disable-auto-accept", include_in_schema=False, status_code=status.HTTP_204_NO_CONTENT
)
async def ember_disable_auto_accept(
    disable_request: EmberDisableAutoAcceptRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> None:
    # Settings-only write: the clear route would also discard a pending review the user has not answered.
    chat = await app.DATABASE.workflow_params.update_ember_chat(
        organization_id=organization.organization_id,
        workflow_copilot_chat_id=disable_request.workflow_copilot_chat_id,
        auto_accept=False,
    )
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")


@base_router.post("/ember/apply-proposed-workflow", include_in_schema=False)
@base_router.post("/workflow/copilot/apply-proposed-workflow", include_in_schema=False)
async def ember_apply_proposed_workflow(
    apply_request: EmberApplyProposedWorkflowRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> Workflow:
    """Accept a copilot proposal: stamp v1, write a new copilot-attributed version, clear the proposal."""
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=organization.organization_id,
        workflow_copilot_chat_id=apply_request.workflow_copilot_chat_id,
    )
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")
    new_workflow, changed_fields = await accept_ember_proposal(
        organization,
        chat,
        owner_turn_id=apply_request.owner_turn_id,
        revision=apply_request.revision,
        auto_accept=apply_request.auto_accept,
    )
    if changed_fields:
        await app.AGENT_FUNCTION.record_audit_event(
            get_request_principal(),
            AuditEvent(
                organization_id=organization.organization_id,
                action="workflow.update",
                resource_type="workflow",
                resource_id=chat.workflow_permanent_id,
                changed_fields=changed_fields,
            ),
        )
    return mask_workflow_for_api(new_workflow)


async def _history_with_resolved_attachments(
    messages: list[EmberChatMessage],
    organization_id: str,
    pending_turns: dict[str, EmberPendingTurn] | None = None,
) -> list[EmberChatHistoryMessage]:
    """Re-resolve every attachment this chat carries before serving it.

    The row records identity, never availability: a file that expired since it was attached must
    render as missing on reload rather than as a reference the user can still act on.
    """
    history = convert_to_history_messages(messages, pending_turns)
    resolved = {
        attached.file_id: attached
        for attached in await _resolve_ember_attached_files(
            file_ids=[attached.file_id for message in messages for attached in message.attached_files],
            organization_id=organization_id,
            known_filenames=_attachment_filenames_from_history(messages),
            known_video_safety_statuses=_attachment_video_safety_statuses_from_history(messages),
            known_video_processing_statuses=_attachment_video_processing_statuses_from_history(messages),
            known_video_evidence=_attachment_video_evidence_from_history(messages),
        )
    }
    for message in history:
        message.attached_files = [
            resolved[attached.file_id]
            if attached.file_id in resolved
            # An id the resolver would not accept, so nothing confirmed it. Serving the stored
            # entry would claim the file is still usable; say we could not confirm it instead.
            else attached.model_copy(update={"available": False})
            for attached in message.attached_files
        ]
    return history


def convert_to_history_messages(
    messages: list[EmberChatMessage],
    pending_turns: dict[str, EmberPendingTurn] | None = None,
) -> list[EmberChatHistoryMessage]:
    opener_turn_ids = {
        outcome.user_message_id: outcome.copilot_turn_id
        for message in messages
        if (outcome := message.turn_outcome) is not None
        and outcome.user_message_id is not None
        and outcome.copilot_turn_id is not None
    }
    opener_turn_ids.update(
        {
            pending.user_message_id: turn_id
            for turn_id, pending in (pending_turns or {}).items()
            if pending.user_message_id is not None
        }
    )

    def resolve_turn_id(message: EmberChatMessage) -> str | None:
        if message.turn_outcome is not None:
            return message.turn_outcome.copilot_turn_id
        message_id = getattr(message, "workflow_copilot_chat_message_id", None)
        return opener_turn_ids.get(message_id) if isinstance(message_id, str) else None

    return [
        EmberChatHistoryMessage(
            workflow_copilot_chat_message_id=getattr(message, "workflow_copilot_chat_message_id", None),
            sender=message.sender,
            content=message.content,
            turn_id=resolve_turn_id(message),
            feedback=getattr(message, "feedback", None),
            audio_artifact_id=message.audio_artifact_id,
            attached_files=message.attached_files,
            turn_outcome=_served_turn_outcome(message.turn_outcome),
            created_at=message.created_at,
            modified_at=getattr(message, "modified_at", message.created_at),
            narrative_payload=message.narrative_payload,
        )
        for message in messages
    ]


def _served_turn_outcome(outcome: TurnOutcome | None) -> TurnOutcome | None:
    if outcome is None:
        return None
    # The canvas fingerprint covers raw private settings and no client reads it.
    update: dict[str, object] = {"test_proposal_canvas_fingerprint": None, "check_back_arm_id": None}
    # Nothing in this backend replaces a stored assistant row, so an interrupted row written before
    # the flag existed is final too; serving it unflagged would hold the chat's save lock forever.
    if outcome.terminal_reason == INTERRUPTED_TERMINAL_REASON and not outcome.interrupted_row_final:
        update["interrupted_row_final"] = True
    return outcome.model_copy(update=update)


@base_router.post("/workflow/suggest-goal", include_in_schema=False)
@base_router.post("/workflow/copilot/suggest-goal", include_in_schema=False)
async def ember_suggest_goal(
    suggestion_request: EmberGoalSuggestionRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> EmberGoalSuggestionResponse:
    """Write a Goal from a hand-edited code block's code. Nothing is saved; the editor offers it for acceptance."""
    try:
        goal = await suggest_goal_from_code(
            organization.organization_id,
            label=suggestion_request.label,
            code=suggestion_request.code,
            current_goal=suggestion_request.current_goal,
            parameter_keys=suggestion_request.parameter_keys,
        )
    except TimeoutError:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="Goal suggestion timed out")
    except Exception as exc:
        # A provider traceback can quote the prompt, which carries the block's code.
        LOG.warning(
            "ember_goal_suggestion_failed",
            organization_id=organization.organization_id,
            exception_type=type(exc).__name__,
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Goal suggestion failed")
    return EmberGoalSuggestionResponse(goal=goal)


@base_router.post("/workflow/convert-yaml-to-blocks", include_in_schema=False)
@base_router.post("/workflow/copilot/convert-yaml-to-blocks", include_in_schema=False)
async def ember_convert_yaml_to_blocks(
    request: WorkflowYAMLConversionRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
) -> WorkflowYAMLConversionResponse:
    """
    Convert workflow definition YAML to blocks format for comparison view.
    This endpoint is used by the frontend to convert YAML to the proper blocks structure
    that the comparison panel expects.
    """
    try:
        parsed_yaml = safe_load_no_dates(request.workflow_definition_yaml)
        workflow_definition_yaml = WorkflowDefinitionYAML.model_validate(parsed_yaml)

        _repair_next_block_label_chain(
            workflow_definition_yaml.blocks,
            list_ordered=runs_in_list_order(parsed_yaml),
            finally_block_label=workflow_definition_yaml.finally_block_label,
        )

        # The editor stores this result as its canvas, so an input the YAML lists without a sensitivity
        # must come back at the saved level, not as an explicit permissive the next save would keep.
        previous = (
            await app.DATABASE.workflows.get_workflow(
                workflow_id=request.workflow_id, organization_id=organization.organization_id
            )
            if omits_input_sensitivity(workflow_definition_yaml)
            else None
        )
        workflow_definition = convert_workflow_definition(
            workflow_definition_yaml=workflow_definition_yaml,
            workflow_id=request.workflow_id,
            previous_definition=previous.workflow_definition if previous is not None else None,
        )

        return WorkflowYAMLConversionResponse(workflow_definition=workflow_definition.model_dump(mode="json"))
    except (yaml.YAMLError, ValidationError, BaseWorkflowHTTPException) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to convert workflow YAML: {e!s}",
        )
